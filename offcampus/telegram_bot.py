"""Telegram approval bot using pure stdlib urllib (long-polling + inline Accept/Reject buttons)."""

from __future__ import annotations

import html
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .career_ops_bridge import append_to_pipeline, find_tailored_pdf, record_contact, select_cv_track
from .config import Settings
from .db import (
    STATUS_APPROVED,
    STATUS_DRY_RUN,
    STATUS_FAILED,
    STATUS_INFO_ONLY,
    STATUS_NOTIFIED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_SENT,
    Database,
)
from .drafter import draft_email, draft_quick_pitch
from .mailer import send_approved_lead, send_self_test_email
from .pipeline import ingest_pasted_text, run_all_sources


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=False)


class TelegramClient:
    def __init__(self, token: str) -> None:
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}"

    def call(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 35) -> dict[str, Any]:
        url = f"{self.base}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            return {"ok": False, "error_code": exc.code, "description": body[:400]}
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            return {"ok": False, "description": str(exc)}

    def send_message(
        self,
        chat_id: str | int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": disable_web_page_preview,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def edit_message(
        self,
        chat_id: str | int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4000],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload)

    def answer_callback(self, callback_query_id: str, text: str = "", show_alert: bool = False) -> dict[str, Any]:
        return self.call(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text[:190], "show_alert": show_alert},
        )


def format_lead_card(lead: dict[str, Any], settings: Settings, status_banner: str = "") -> str:
    lid = lead["id"]
    email_addr = lead.get("recipient_email") or ""
    company = lead.get("company") or "Unknown Company"
    role = lead.get("role") or "Open Role"
    location = lead.get("location") or ""
    source = lead.get("source") or "manual"
    apply_url = lead.get("apply_url") or ""

    mode_tag = "DRY RUN" if settings.dry_run else "LIVE SMTP"
    lines: list[str] = []
    if status_banner:
        lines.append(f"<b>{status_banner}</b>")
        lines.append("")

    if email_addr:
        lines.append(f"<b>Job Request Lead #{lid}</b>  <code>[{_esc(mode_tag)}]</code>")
    else:
        lines.append(f"<b>Job Alert #{lid}</b>  <code>[No Email Found]</code>")

    lines.append(f"<b>Role:</b> {_esc(role)}")
    lines.append(f"<b>Company:</b> {_esc(company)}")
    if location:
        lines.append(f"<b>Location:</b> {_esc(location)}")
    lines.append(f"<b>Source:</b> {_esc(source)}")
    if lead.get("fit_score", -1) >= 0:
        lines.append(f"<b>Fit:</b> {lead['fit_score']}/100 — {_esc(lead.get('fit_label'))}")
        if lead.get("cv_track"):
            lines.append(f"<b>CV track:</b> {_esc(lead['cv_track'])}")
        if lead.get("fit_reasons"):
            lines.append(f"<i>{_esc(lead['fit_reasons'][:350])}</i>")
    if email_addr:
        lines.append(f"<b>To:</b> <code>{_esc(email_addr)}</code>")
    if apply_url:
        lines.append(f"<b>Link:</b> {_esc(apply_url[:220])}")

    if email_addr:
        attach_name = Path(lead["attachment_path"]).name if lead.get("attachment_path") else "None (set RESUME_PATH)"
        lines.append(f"<b>Attachment:</b> {_esc(attach_name)}")
        lines.append(f"<b>Drafted via:</b> <code>{_esc(lead.get('draft_provider') or 'template')}</code>")
        lines.append("")
        lines.append(f"<b>Subject:</b> {_esc(lead.get('draft_subject') or '')}")
        body_preview = (lead.get("draft_body") or "").strip()
        if len(body_preview) > 950:
            body_preview = body_preview[:950] + "…"
        lines.append(f"<pre>{_esc(body_preview)}</pre>")
    else:
        snippet_preview = (lead.get("snippet") or "").strip()[:500]
        if snippet_preview:
            lines.append("")
            lines.append(f"<pre>{_esc(snippet_preview)}</pre>")

    return "\n".join(lines)


def build_lead_keyboard(lead: dict[str, Any]) -> dict[str, Any]:
    lid = lead["id"]
    rows: list[list[dict[str, str]]] = []
    if lead.get("recipient_email") and lead.get("status") in {STATUS_PENDING, STATUS_NOTIFIED}:
        approve_label = "✅ Approve & Send"
        rows.append(
            [
                {"text": approve_label, "callback_data": f"approve:{lid}"},
                {"text": "❌ Reject", "callback_data": f"reject:{lid}"},
            ]
        )
        rows.append(
            [
                {"text": "🔄 Redraft", "callback_data": f"redraft:{lid}"},
                {"text": "📄 Full Mail", "callback_data": f"preview:{lid}"},
            ]
        )
    elif not lead.get("recipient_email") and lead.get("status") == STATUS_INFO_ONLY:
        rows.append(
            [
                {"text": "📋 Quick-Fill Kit", "callback_data": f"kit:{lid}"},
                {"text": "➕ Add to career-ops", "callback_data": f"pipeline:{lid}"},
            ]
        )
        rows.append([{"text": "❌ Dismiss", "callback_data": f"reject:{lid}"}])

    apply_url = (lead.get("apply_url") or "").strip()
    if apply_url.startswith(("http://", "https://")):
        rows.append([{"text": "🔗 Open Apply Link", "url": apply_url}])

    return {"inline_keyboard": rows}


def format_quick_fill_kit(
    lead: dict[str, Any],
    settings: Settings,
    pitch: str,
    pitch_provider: str = "template",
) -> str:
    """Format 1-tap copyable Telegram blocks for applying quickly on mobile."""
    c = settings.candidate or {}
    company = lead.get("company") or "Company"
    role = lead.get("role") or "Role"
    track_name, _ = select_cv_track(settings, role=role, snippet=lead.get("snippet") or "")
    pdf = find_tailored_pdf(settings, company=company, role=role, snippet=lead.get("snippet") or "")
    pdf_label = pdf.name if pdf else "Not found — check config.json"

    lines = [
        f"<b>📋 Quick-Fill Kit — Lead #{lead['id']}</b>",
        f"<i>{_esc(company)} — {_esc(role[:80])}</i>",
        f"<b>Recommended CV:</b> <code>{_esc(pdf_label)}</code>" + (f" ({_esc(track_name)})" if track_name else ""),
        "",
        "<i>Tap any shaded value below to copy on mobile:</i>",
    ]

    for label, val in [
        ("Full Name", c.get("full_name")),
        ("Email", settings.effective_from_email),
        ("Phone", c.get("phone")),
        ("LinkedIn", c.get("linkedin_url")),
        ("GitHub", c.get("github_url")),
        ("Portfolio", c.get("portfolio_url")),
    ]:
        if val and str(val).strip():
            lines.append(f"<b>{label}:</b> <code>{_esc(str(val).strip())}</code>")

    lines.extend(
        [
            "",
            f"<b>Why this role?</b>  <i>({_esc(pitch_provider)})</i>",
            f"<code>{_esc(pitch.strip()[:1200])}</code>",
        ]
    )
    return "\n".join(lines)


def notify_unnotified_leads(settings: Settings, db: Database, client: TelegramClient, limit: int = 15) -> int:
    sent = 0
    for lead in db.get_unnotified_leads(limit=limit):
        resp = client.send_message(
            settings.telegram_chat_id,
            format_lead_card(lead, settings),
            reply_markup=build_lead_keyboard(lead),
        )
        if resp.get("ok"):
            msg_id = int(resp["result"]["message_id"])
            db.mark_notified(int(lead["id"]), msg_id)
            sent += 1
        else:
            print(f"[telegram] Failed to notify lead #{lead['id']}: {resp.get('description')}")
        time.sleep(0.35)
    return sent


class OffCampusTelegramBot:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self.client = TelegramClient(settings.telegram_bot_token)
        self.allowed_chat_id = str(settings.telegram_chat_id).strip()
        self.offset = 0

    def _is_authorized(self, chat_id: int | str) -> bool:
        return bool(self.allowed_chat_id) and str(chat_id) == self.allowed_chat_id

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        msg_id = msg.get("message_id")
        data = str(cb.get("data") or "")

        if not self._is_authorized(chat_id):
            self.client.answer_callback(cb_id, "Unauthorized chat.", show_alert=True)
            return

        if ":" not in data:
            self.client.answer_callback(cb_id, "Unknown action.")
            return

        action, raw_id = data.split(":", 1)
        try:
            lead_id = int(raw_id)
        except ValueError:
            self.client.answer_callback(cb_id, "Invalid lead ID.")
            return

        lead = self.db.get_lead(lead_id)
        if not lead:
            self.client.answer_callback(cb_id, "Lead not found.")
            return

        if action == "approve":
            if lead["status"] in {STATUS_SENT, STATUS_DRY_RUN}:
                self.client.answer_callback(cb_id, f"Already processed ({lead['status']}).")
                return
            if not lead.get("recipient_email"):
                self.client.answer_callback(cb_id, "No recipient email on this lead.", show_alert=True)
                return
            if not self.db.approve_pending(lead_id):
                self.client.answer_callback(cb_id, "Stale approval or already processed. Check /top.", show_alert=True)
                return
            ok, result_msg = send_approved_lead(self.settings, self.db, lead_id)
            updated = self.db.get_lead(lead_id) or lead
            if ok:
                record_contact(
                    self.settings,
                    company=updated.get("company", ""),
                    email=updated.get("recipient_email", ""),
                    role=updated.get("role", ""),
                    source=updated.get("source", "offcampus-bot"),
                )
                banner = "🧪 APPROVED (DRY RUN — not actually sent)" if self.settings.dry_run else "✅ APPROVED & SENT"
                self.client.answer_callback(cb_id, result_msg[:180])
                self.client.edit_message(
                    chat_id,
                    int(msg_id),
                    format_lead_card(updated, self.settings, status_banner=f"{banner}\n{_esc(result_msg)}"),
                    reply_markup={"inline_keyboard": []},
                )
            else:
                self.client.answer_callback(cb_id, "Send failed — see card.", show_alert=True)
                self.client.edit_message(
                    chat_id,
                    int(msg_id),
                    format_lead_card(updated, self.settings, status_banner=f"⚠️ SEND FAILED: {_esc(result_msg)}"),
                    reply_markup=build_lead_keyboard(updated),
                )

        elif action == "reject":
            if not self.db.reject_pending(lead_id):
                self.client.answer_callback(cb_id, "Cannot reject a processed lead.", show_alert=True)
                return
            updated = self.db.get_lead(lead_id) or lead
            self.client.answer_callback(cb_id, f"Lead #{lead_id} rejected.")
            self.client.edit_message(
                chat_id,
                int(msg_id),
                format_lead_card(updated, self.settings, status_banner="❌ REJECTED — no email sent"),
                reply_markup={"inline_keyboard": []},
            )

        elif action == "redraft":
            if lead["status"] not in {STATUS_PENDING, STATUS_NOTIFIED} or not lead.get("recipient_email"):
                self.client.answer_callback(cb_id, "Only pending email drafts can be revised.")
                return
            subj, body, provider = draft_email(self.settings, lead, prefer_ai=True)
            self.db.update_draft(lead_id, subj, body, provider)
            updated = self.db.get_lead(lead_id) or lead
            self.client.answer_callback(cb_id, f"Redrafted via {provider}.")
            self.client.edit_message(
                chat_id,
                int(msg_id),
                format_lead_card(updated, self.settings, status_banner="🔄 Draft refreshed"),
                reply_markup=build_lead_keyboard(updated),
            )

        elif action == "preview":
            self.client.answer_callback(cb_id, "Sending full draft below.")
            full_text = (
                f"<b>Full Draft for Lead #{lead_id}</b>\n"
                f"<b>To:</b> <code>{_esc(lead.get('recipient_email'))}</code>\n"
                f"<b>Subject:</b> {_esc(lead.get('draft_subject'))}\n\n"
                f"{_esc(lead.get('draft_body'))}"
            )
            self.client.send_message(chat_id, full_text)

        elif action == "kit":
            self.client.answer_callback(cb_id, "Preparing mobile Quick-Fill Kit…")
            pitch, prov = draft_quick_pitch(self.settings, lead, prefer_ai=True)
            apply_url = (lead.get("apply_url") or "").strip()
            kb = (
                {"inline_keyboard": [[{"text": "🔗 Open Apply Link", "url": apply_url}]]}
                if apply_url.startswith(("http://", "https://"))
                else None
            )
            self.client.send_message(
                chat_id,
                format_quick_fill_kit(lead, self.settings, pitch, prov),
                reply_markup=kb,
            )

        elif action == "pipeline":
            added = append_to_pipeline(
                self.settings,
                lead.get("apply_url", ""),
                note=f"{lead.get('company', '')} — {lead.get('role', '')}".strip(" —"),
            )
            note = "Added to career-ops/data/pipeline.md!" if added else "Already in pipeline.md (or missing URL)."
            self.client.answer_callback(cb_id, note)
            self.client.edit_message(
                chat_id,
                int(msg_id),
                format_lead_card(lead, self.settings, status_banner=f"➕ {_esc(note)}"),
                reply_markup={"inline_keyboard": [[{"text": "🔗 Open Apply Link", "url": lead["apply_url"]}]]}
                if (lead.get("apply_url") or "").startswith(("http://", "https://"))
                else {"inline_keyboard": []},
            )
        else:
            self.client.answer_callback(cb_id, "Unsupported button.")

    def _handle_message(self, msg: dict[str, Any]) -> None:
        chat_id = (msg.get("chat") or {}).get("id")
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            return

        if not self._is_authorized(chat_id):
            print(f"[telegram] Ignored message from unauthorized chat_id={chat_id}")
            return

        cmd = text.split()[0].lower()
        if cmd in {"/start", "/help"}:
            mode = "DRY RUN (safe preview)" if self.settings.dry_run else "LIVE SMTP"
            self.client.send_message(
                chat_id,
                (
                    "<b>offcampus-bot is ready</b>\n"
                    f"Mode: <code>{mode}</code>\n"
                    f"Daily email cap: <code>{self.settings.max_emails_per_day}</code>\n\n"
                    "<b>Commands:</b>\n"
                    "/scan — Scan IMAP alerts, public job boards & career-ops\n"
                    "/pending — Resend unapproved lead cards\n"
                    "/top — Best current opportunities\n"
                    "/kit &lt;id&gt; — Mobile 1-tap copy kit for a job\n"
                    "/stats — View pipeline counts\n"
                    "/sendtest — Send a test email to yourself\n\n"
                    "<b>Quick add:</b> Just paste or forward ANY LinkedIn/WhatsApp hiring post "
                    "or job URL directly into this chat. I'll extract the email, draft your mail, "
                    "and ask you to Approve or Reject before sending anything."
                ),
            )
            return

        if cmd == "/kit":
            parts = text.split()
            if len(parts) < 2 or not parts[1].isdigit():
                self.client.send_message(chat_id, "Usage: <code>/kit 81</code> (use a lead # from /top).")
                return
            lead = self.db.get_lead(int(parts[1]))
            if not lead:
                self.client.send_message(chat_id, f"Lead #{parts[1]} not found.")
                return
            pitch, prov = draft_quick_pitch(self.settings, lead, prefer_ai=True)
            apply_url = (lead.get("apply_url") or "").strip()
            kb = (
                {"inline_keyboard": [[{"text": "🔗 Open Apply Link", "url": apply_url}]]}
                if apply_url.startswith(("http://", "https://"))
                else None
            )
            self.client.send_message(
                chat_id,
                format_quick_fill_kit(lead, self.settings, pitch, prov),
                reply_markup=kb,
            )
            return

        if cmd == "/stats":
            st = self.db.stats()
            lines = [
                "<b>Off-Campus Pipeline Stats</b>",
                f"Total leads: <b>{st.get('TOTAL', 0)}</b>",
                f"Pending / Notified: <b>{st.get(STATUS_PENDING, 0) + st.get(STATUS_NOTIFIED, 0)}</b>",
                f"Sent (SMTP): <b>{st.get(STATUS_SENT, 0)}</b>",
                f"Dry-run approved: <b>{st.get(STATUS_DRY_RUN, 0)}</b>",
                f"Rejected: <b>{st.get(STATUS_REJECTED, 0)}</b>",
                f"Failed: <b>{st.get(STATUS_FAILED, 0)}</b>",
                f"URL-only alerts: <b>{st.get(STATUS_INFO_ONLY, 0)}</b>",
                f"Sent today: <b>{st.get('SENT_TODAY', 0)}/{self.settings.max_emails_per_day}</b>",
            ]
            self.client.send_message(chat_id, "\n".join(lines))
            return

        if cmd == "/top":
            leads = self.db.top_leads(limit=8)
            if not leads:
                self.client.send_message(chat_id, "No open opportunities. Run /scan first.")
                return
            lines = ["<b>Top opportunities — heuristic match</b>"]
            for lead in leads:
                score = f"{lead['fit_score']}/100" if lead['fit_score'] >= 0 else "Unranked"
                lines.append(f"#{lead['id']} · {score} · {_esc(lead['company'] or 'Unverified company')} — {_esc(lead['role'][:100])}")
                if lead.get("apply_url"):
                    lines.append(_esc(lead["apply_url"][:200]))
            self.client.send_message(chat_id, "\n".join(lines))
            return

        if cmd == "/pending":
            pending = self.db.list_leads([STATUS_PENDING, STATUS_NOTIFIED], limit=10)
            if not pending:
                self.client.send_message(chat_id, "No pending email approvals right now.")
                return
            for lead in reversed(pending):
                self.client.send_message(
                    chat_id,
                    format_lead_card(lead, self.settings),
                    reply_markup=build_lead_keyboard(lead),
                )
            return

        if cmd == "/scan":
            self.client.send_message(chat_id, "Scanning configured career boards, public feeds, optional search APIs and IMAP…")
            summary = run_all_sources(self.settings, self.db)
            notified = notify_unnotified_leads(self.settings, self.db, self.client, limit=15)
            msg_lines = [
                "<b>Scan complete</b>",
                f"Scanned: {summary.seen} | New email leads: {summary.created_email_leads} | "
                f"URL alerts: {summary.created_url_leads} | Duplicates skipped: {summary.duplicates} | Low-fit filtered: {summary.filtered}",
                f"Telegram cards sent: {notified}",
            ]
            for note in summary.notes:
                msg_lines.append(f"<i>Note: {_esc(note)}</i>")
            self.client.send_message(chat_id, "\n".join(msg_lines))
            return

        if cmd == "/sendtest":
            ok, info = send_self_test_email(self.settings)
            icon = "✅" if ok else "⚠️"
            self.client.send_message(chat_id, f"{icon} {_esc(info)}")
            return

        # Any other plain text / pasted LinkedIn post / URL -> treat as a new lead!
        payload = text[4:].strip() if cmd == "/add" else text
        summary = ingest_pasted_text(self.settings, self.db, payload, source="telegram")
        for note in summary.notes:
            self.client.send_message(chat_id, f"ℹ️ {_esc(note)}")
        if not summary.lead_ids:
            self.client.send_message(
                chat_id,
                "Already seen (duplicate) or no new lead found. Use /pending to view queued approvals.",
            )
            return
        for lid in summary.lead_ids:
            lead = self.db.get_lead(lid)
            if not lead:
                continue
            resp = self.client.send_message(
                chat_id,
                format_lead_card(lead, self.settings),
                reply_markup=build_lead_keyboard(lead),
            )
            if resp.get("ok"):
                self.db.mark_notified(lid, int(resp["result"]["message_id"]))

    def run_forever(self, auto_scan_minutes: int = 0) -> None:
        if not self.settings.telegram_configured:
            raise RuntimeError("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in offcampus-bot/.env first.")

        print(f"[offcampus-bot] Listening on Telegram (DRY_RUN={self.settings.dry_run})… Press Ctrl+C to stop.")
        notify_unnotified_leads(self.settings, self.db, self.client, limit=15)

        last_scan = time.monotonic()
        while True:
            try:
                resp = self.client.call(
                    "getUpdates",
                    {
                        "offset": self.offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                    timeout=35,
                )
                if resp.get("ok"):
                    for upd in resp.get("result", []):
                        self.offset = max(self.offset, int(upd["update_id"]) + 1)
                        if "callback_query" in upd:
                            self._handle_callback(upd["callback_query"])
                        elif "message" in upd:
                            self._handle_message(upd["message"])
                else:
                    time.sleep(2)

                if auto_scan_minutes > 0 and (time.monotonic() - last_scan) >= auto_scan_minutes * 60:
                    last_scan = time.monotonic()
                    print("[offcampus-bot] Running scheduled scan…")
                    summary = run_all_sources(self.settings, self.db)
                    sent = notify_unnotified_leads(self.settings, self.db, self.client, limit=10)
                    print(
                        f"[offcampus-bot] Scheduled scan: +{summary.created_email_leads} email leads, "
                        f"+{summary.created_url_leads} URL alerts, {sent} notified."
                    )
            except KeyboardInterrupt:
                print("\n[offcampus-bot] Stopped cleanly.")
                break
            except Exception as exc:
                print(f"[offcampus-bot] Loop error: {exc}")
                time.sleep(3)
