#!/usr/bin/env python3
"""CLI entrypoint for offcampus-bot (zero external dependencies, Python 3.10+)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from offcampus.career_ops_bridge import run_career_ops_scan
from offcampus.config import load_settings
from offcampus.db import (
    STATUS_APPROVED,
    STATUS_NOTIFIED,
    STATUS_PENDING,
    STATUS_REJECTED,
    Database,
)
from offcampus.mailer import send_approved_lead, send_self_test_email
from offcampus.pipeline import ingest_csv_file, ingest_pasted_text, run_all_sources
from offcampus.telegram_bot import OffCampusTelegramBot, TelegramClient, notify_unnotified_leads


def _print_summary(summary) -> None:
    print(
        f"Seen: {summary.seen} | New email leads: {summary.created_email_leads} | "
        f"URL-only alerts: {summary.created_url_leads} | Duplicates skipped: {summary.duplicates} | Low-fit filtered: {summary.filtered}"
    )
    for note in summary.notes:
        print(f"Note: {note}")


def cmd_serve(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        bot = OffCampusTelegramBot(settings, db)
        bot.run_forever(auto_scan_minutes=args.auto_scan_minutes)
    finally:
        db.close()
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        if args.run_career_ops:
            print("Running career-ops node scan.mjs…")
            ok, out = run_career_ops_scan(settings)
            print(("career-ops scan OK" if ok else "career-ops scan FAILED") + (f":\n{out}" if out else ""))

        summary = run_all_sources(
            settings,
            db,
            include_imap=not args.no_imap,
            include_public_apis=not args.no_apis,
            include_career_ops=not args.no_career_ops,
            prefer_ai_draft=not args.no_ai,
        )
        _print_summary(summary)

        if args.notify:
            if not settings.telegram_configured:
                print("Telegram not configured yet — leads saved locally in SQLite queue.")
            else:
                client = TelegramClient(settings.telegram_bot_token)
                sent = notify_unnotified_leads(settings, db, client, limit=args.notify_limit)
                print(f"Sent {sent} Telegram approval card(s).")
    finally:
        db.close()
    return 0


def cmd_import_csv(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        summary = ingest_csv_file(settings, db, Path(args.file), prefer_ai_draft=not args.no_ai)
        _print_summary(summary)
        if args.notify and settings.telegram_configured:
            client = TelegramClient(settings.telegram_bot_token)
            sent = notify_unnotified_leads(settings, db, client, limit=args.notify_limit)
            print(f"Sent {sent} Telegram approval card(s).")
    finally:
        db.close()
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        raw_text = args.text if args.text else sys.stdin.read()
        summary = ingest_pasted_text(settings, db, raw_text, source="cli", prefer_ai_draft=not args.no_ai)
        _print_summary(summary)
        for lid in summary.lead_ids:
            lead = db.get_lead(lid)
            if not lead:
                continue
            print(f"\n--- Lead #{lid} ---")
            print(f"Company: {lead['company']} | Role: {lead['role']}")
            print(f"Email:   {lead['recipient_email'] or '(none)'}")
            if lead["apply_url"]:
                print(f"URL:     {lead['apply_url']}")
            if lead["draft_subject"]:
                print(f"Subject: {lead['draft_subject']} [{lead['draft_provider']}]")
                print(lead["draft_body"])
        if args.notify and settings.telegram_configured:
            client = TelegramClient(settings.telegram_bot_token)
            sent = notify_unnotified_leads(settings, db, client, limit=10)
            print(f"\nSent {sent} Telegram approval card(s).")
    finally:
        db.close()
    return 0


def cmd_queue(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        statuses = [s.strip().upper() for s in args.status.split(",")] if args.status else None
        leads = db.list_leads(statuses=statuses, limit=args.limit)
        if not leads:
            print("No matching leads in queue.")
            return 0
        for lead in leads:
            print(
                f"#{lead['id']:>3} [{lead['status']:<9}] {lead['source']:<16} "
                f"{(lead['recipient_email'] or 'no-email'):<30} "
                f"{lead['company'][:22]:<22} — {lead['role'][:40]}"
            )
    finally:
        db.close()
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        lead = db.get_lead(args.lead_id)
        if not lead:
            print(f"Lead #{args.lead_id} not found.")
            return 1
        print(f"Approving Lead #{args.lead_id}: {lead['recipient_email']} ({lead['company']} — {lead['role']})")
        if not db.approve_pending(args.lead_id):
            print("Refusing stale, rejected, failed or already processed approval.")
            return 1
        ok, msg = send_approved_lead(settings, db, args.lead_id)
        print(("OK: " if ok else "FAILED: ") + msg)
        return 0 if ok else 1
    finally:
        db.close()


def cmd_reject(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        if not db.reject_pending(args.lead_id):
            print("Cannot reject a missing or processed lead.")
            return 1
        print(f"Lead #{args.lead_id} marked REJECTED.")
    finally:
        db.close()
    return 0


def cmd_stats(_: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        st = db.stats()
        print(f"DB: {settings.db_path}")
        print(f"Mode: DRY_RUN={settings.dry_run} | Daily cap: {settings.max_emails_per_day}")
        print(f"Telegram configured: {settings.telegram_configured}")
        print(f"Gmail SMTP configured: {settings.smtp_configured}")
        print(f"IMAP configured: {settings.imap_configured}")
        print(f"Gemini AI configured: {bool(settings.gemini_api_key)}")
        print(f"Resume PDF: {settings.resume_path if settings.resume_path and settings.resume_path.is_file() else '(not set / missing)'}")
        print("--- Counts ---")
        for k, v in sorted(st.items()):
            print(f"  {k}: {v}")
    finally:
        db.close()
    return 0


def cmd_top(args: argparse.Namespace) -> int:
    settings = load_settings()
    db = Database(settings.db_path)
    try:
        for lead in db.top_leads(args.limit):
            print(f"#{lead['id']} | {lead['fit_score']}/100 | {lead['company']} — {lead['role']} | {lead['fit_label']}")
            print(f"  {lead['apply_url']}")
    finally:
        db.close()
    return 0


def cmd_sendtest(_: argparse.Namespace) -> int:
    settings = load_settings()
    ok, msg = send_self_test_email(settings)
    print(("OK: " if ok else "FAILED: ") + msg)
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="bot.py",
        description="Off-campus job lead collector, email drafter, and Telegram Accept/Reject sender.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    s_serve = sub.add_parser("serve", help="Run the Telegram bot listener (Accept/Reject buttons + paste-to-add)")
    s_serve.add_argument("--auto-scan-minutes", type=int, default=0, help="Optional periodic scan interval in minutes (0 = manual /scan only)")
    s_serve.set_defaults(func=cmd_serve)

    s_scan = sub.add_parser("scan", help="Scan IMAP job alerts, public job boards, and career-ops")
    s_scan.add_argument("--run-career-ops", action="store_true", help="Run `node scan.mjs` in career-ops first")
    s_scan.add_argument("--no-imap", action="store_true", help="Skip IMAP email alerts")
    s_scan.add_argument("--no-apis", action="store_true", help="Skip Remotive/Arbeitnow APIs")
    s_scan.add_argument("--no-career-ops", action="store_true", help="Skip career-ops bridge")
    s_scan.add_argument("--no-ai", action="store_true", help="Use template drafts instead of Gemini API")
    s_scan.add_argument("--notify", action="store_true", help="Push newly queued leads to Telegram")
    s_scan.add_argument("--notify-limit", type=int, default=15)
    s_scan.set_defaults(func=cmd_scan)

    s_csv = sub.add_parser("import-csv", help="Import leads from a CSV file")
    s_csv.add_argument("file", help="Path to CSV file")
    s_csv.add_argument("--no-ai", action="store_true")
    s_csv.add_argument("--notify", action="store_true")
    s_csv.add_argument("--notify-limit", type=int, default=15)
    s_csv.set_defaults(func=cmd_import_csv)

    s_add = sub.add_parser("add", help="Extract & draft a lead from pasted text or URL")
    s_add.add_argument("text", nargs="?", help="Post text or URL (omit to read from stdin)")
    s_add.add_argument("--no-ai", action="store_true")
    s_add.add_argument("--notify", action="store_true")
    s_add.set_defaults(func=cmd_add)

    s_q = sub.add_parser("queue", help="List queued leads")
    s_q.add_argument("--status", default="", help=f"Filter comma-separated statuses (e.g. {STATUS_PENDING},{STATUS_NOTIFIED})")
    s_q.add_argument("--limit", type=int, default=30)
    s_q.set_defaults(func=cmd_queue)

    s_app = sub.add_parser("approve", help="Manually approve & send a queued lead from CLI")
    s_app.add_argument("lead_id", type=int)
    s_app.set_defaults(func=cmd_approve)

    s_rej = sub.add_parser("reject", help="Reject a queued lead from CLI")
    s_rej.add_argument("lead_id", type=int)
    s_rej.set_defaults(func=cmd_reject)

    s_st = sub.add_parser("stats", help="Show config status and pipeline counts")
    s_st.set_defaults(func=cmd_stats)

    s_top = sub.add_parser("top", help="List open leads ranked by CV fit")
    s_top.add_argument("--limit", type=int, default=15)
    s_top.set_defaults(func=cmd_top)

    s_test = sub.add_parser("sendtest", help="Send a test email to your own SMTP_USER address")
    s_test.set_defaults(func=cmd_sendtest)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
