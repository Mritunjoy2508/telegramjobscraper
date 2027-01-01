"""Pipeline orchestrator: collect leads -> dedupe -> draft -> queue for Telegram approval."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .career_ops_bridge import (
    find_tailored_pdf,
    load_career_ops_scan_leads,
    read_career_ops_contacts,
)
from .config import Settings
from .db import STATUS_INFO_ONLY, STATUS_PENDING, Database
from .drafter import draft_email
from .radar import rate_lead, ranked
from .search_sources import collect_search_leads
from .sources import (
    fetch_arbeitnow_leads,
    fetch_himalayas_leads,
    fetch_hn_whoishiring_leads,
    fetch_imap_leads,
    fetch_indian_ats_leads,
    fetch_jobicy_leads,
    fetch_remotive_leads,
    load_csv_leads,
    parse_text_or_url_lead,
)


@dataclass
class IngestSummary:
    seen: int = 0
    created_email_leads: int = 0
    created_url_leads: int = 0
    duplicates: int = 0
    filtered: int = 0
    lead_ids: list[int] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def ingest_leads(
    settings: Settings,
    db: Database,
    raw_leads: list[dict[str, Any]],
    prefer_ai_draft: bool = True,
) -> IngestSummary:
    summary = IngestSummary(seen=len(raw_leads))
    for item in raw_leads:
        email_addr = (item.get("recipient_email") or "").strip().lower()
        company = (item.get("company") or "").strip()
        role = (item.get("role") or "").strip()
        apply_url = (item.get("apply_url") or "").strip()
        snippet = (item.get("snippet") or "").strip()
        source = (item.get("source") or "manual").strip()
        location = (item.get("location") or "").strip()

        if db.existing_lead(recipient_email=email_addr, company=company, role=role, apply_url=apply_url, snippet=snippet) is not None:
            summary.duplicates += 1
            continue
        fit = rate_lead(settings, item)
        draft_subject = ""
        draft_body = ""
        draft_provider = "template"
        attachment_path = ""
        status = STATUS_PENDING if email_addr else STATUS_INFO_ONLY

        if email_addr:
            draft_subject, draft_body, draft_provider = draft_email(
                settings, item, prefer_ai=prefer_ai_draft
            )
            pdf = find_tailored_pdf(settings, company=company, role=role, snippet=snippet)
            if pdf:
                attachment_path = str(pdf)

        lead_id, created = db.upsert_lead(
            source=source,
            company=company,
            role=role,
            location=location,
            recipient_email=email_addr,
            apply_url=apply_url,
            snippet=snippet,
            draft_subject=draft_subject,
            draft_body=draft_body,
            attachment_path=attachment_path,
            draft_provider=draft_provider,
            status=status,
            **fit,
        )
        if not created or lead_id is None:
            summary.duplicates += 1
            continue
        summary.lead_ids.append(lead_id)
        if email_addr:
            summary.created_email_leads += 1
        else:
            summary.created_url_leads += 1
    return summary


def run_all_sources(
    settings: Settings,
    db: Database,
    *,
    include_imap: bool = True,
    include_public_apis: bool = True,
    include_career_ops: bool = True,
    prefer_ai_draft: bool = True,
) -> IngestSummary:
    combined: list[dict[str, Any]] = []
    notes: list[str] = []

    if include_imap:
        imap_leads, err = fetch_imap_leads(settings, db)
        combined.extend(imap_leads)
        if err and settings.imap_enabled:
            notes.append(err)

    if include_public_apis:
        combined.extend(fetch_indian_ats_leads(settings, limit_total=25, per_board_limit=4, notes=notes))
        found, search_notes = collect_search_leads(settings, db)
        combined.extend(found)
        notes.extend(search_notes)
        combined.extend(fetch_hn_whoishiring_leads(settings, limit=12))
        combined.extend(fetch_jobicy_leads(settings, limit=10))
        combined.extend(fetch_himalayas_leads(settings, limit=10))
        combined.extend(fetch_remotive_leads(settings, limit=8))
        combined.extend(fetch_arbeitnow_leads(settings, limit=8))

    if include_career_ops:
        combined.extend(read_career_ops_contacts(settings, limit=30))
        combined.extend(load_career_ops_scan_leads(settings, limit=20))

    seen = len(combined)
    if settings.targeting.get("minimum_fit_score") is not None:
        cutoff = int(settings.targeting["minimum_fit_score"])
        combined = [lead for lead in combined if rate_lead(settings, lead)["fit_score"] >= cutoff]
    combined = ranked(settings,combined)
    summary = ingest_leads(settings, db, combined, prefer_ai_draft=prefer_ai_draft)
    summary.filtered = seen - len(combined)
    summary.seen = seen
    summary.notes.extend(notes)
    return summary


def ingest_pasted_text(
    settings: Settings,
    db: Database,
    raw_text: str,
    source: str = "telegram",
    prefer_ai_draft: bool = True,
) -> IngestSummary:
    raw_leads, notice = parse_text_or_url_lead(raw_text, settings, source=source)
    summary = ingest_leads(settings, db, raw_leads, prefer_ai_draft=prefer_ai_draft)
    if notice:
        summary.notes.append(notice)
    return summary


def ingest_csv_file(
    settings: Settings,
    db: Database,
    csv_path: Path,
    prefer_ai_draft: bool = True,
) -> IngestSummary:
    raw_leads = load_csv_leads(csv_path, settings)
    return ingest_leads(settings, db, raw_leads, prefer_ai_draft=prefer_ai_draft)
