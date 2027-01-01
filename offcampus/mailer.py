"""Gmail SMTP sender with PDF resume attachment, DRY_RUN guard, rate limit, and cooldown checks."""

from __future__ import annotations

import mimetypes
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import Any

from .config import Settings
from .db import (
    STATUS_APPROVED,
    STATUS_DRY_RUN,
    STATUS_FAILED,
    STATUS_SENT,
    Database,
)
from .email_extract import is_valid_recruiter_email


def _sanitize_header(value: str) -> str:
    return (value or "").replace("\r", " ").replace("\n", " ").strip()


def send_approved_lead(
    settings: Settings,
    db: Database,
    lead_id: int,
) -> tuple[bool, str]:
    """Send an explicitly APPROVED lead email via SMTP (or simulate if DRY_RUN=true).

    Safety gates:
      1. Lead must exist and be in STATUS_APPROVED.
      2. Recipient must pass recruiter email validation.
      3. Daily send limit & recipient cooldown are enforced for live SMTP sends.
      4. When DRY_RUN=true, logs simulation without opening an SMTP connection.
    """
    lead = db.get_lead(lead_id)
    if not lead:
        return False, f"Lead #{lead_id} not found."

    if lead["status"] != STATUS_APPROVED:
        return False, f"Refusing to send lead #{lead_id}: status is {lead['status']}, not {STATUS_APPROVED}."

    if not db.claim_send(lead_id):
        return False, f"Lead #{lead_id} is already being processed or no longer approved."

    recipient = (lead.get("recipient_email") or "").strip().lower()
    if not is_valid_recruiter_email(recipient):
        msg = f"Invalid or blocked recipient email: {recipient}"
        db.set_status(lead_id, STATUS_FAILED, msg)
        return False, msg

    subject = _sanitize_header(lead.get("draft_subject") or "")
    body = (lead.get("draft_body") or "").strip()
    if not subject or not body:
        msg = "Draft subject or body is empty."
        db.set_status(lead_id, STATUS_FAILED, msg)
        return False, msg

    if settings.dry_run:
        db.set_status(lead_id, STATUS_DRY_RUN, "")
        db.record_send(lead_id, recipient, mode="dry_run")
        attach_info = f" (would attach {Path(lead['attachment_path']).name})" if lead.get("attachment_path") else ""
        return True, f"DRY_RUN simulated email to {recipient}{attach_info}. Set DRY_RUN=false in .env to send for real."

    if not settings.smtp_configured:
        msg = "SMTP is not configured. Set SMTP_USER and SMTP_APP_PASSWORD in .env."
        db.set_status(lead_id, STATUS_FAILED, msg)
        return False, msg

    sent_today = db.count_sent_today(include_dry_run=False)
    if sent_today >= settings.max_emails_per_day:
        msg = f"Daily send cap reached ({sent_today}/{settings.max_emails_per_day}). Try again tomorrow."
        db.set_status(lead_id, STATUS_FAILED, msg)
        return False, msg

    if db.recently_sent_to(recipient, settings.recipient_cooldown_days):
        msg = f"Cooldown active: already emailed {recipient} within {settings.recipient_cooldown_days} days."
        db.set_status(lead_id, STATUS_FAILED, msg)
        return False, msg

    message = EmailMessage()
    from_email = _sanitize_header(settings.effective_from_email)
    from_name = _sanitize_header(settings.effective_from_name)
    message["From"] = formataddr((from_name, from_email)) if from_name else from_email
    message["To"] = recipient
    message["Subject"] = subject
    message["Reply-To"] = from_email
    message.set_content(body, subtype="plain", charset="utf-8")

    # Optional resume PDF attachment
    attach_raw = (lead.get("attachment_path") or "").strip()
    attached_name = ""
    if attach_raw:
        attach_path = Path(attach_raw)
        if attach_path.is_file() and attach_path.stat().st_size <= 10 * 1024 * 1024:
            ctype, _ = mimetypes.guess_type(attach_path.name)
            maintype, subtype = (ctype or "application/pdf").split("/", 1)
            message.add_attachment(
                attach_path.read_bytes(),
                maintype=maintype,
                subtype=subtype,
                filename=attach_path.name,
            )
            attached_name = attach_path.name
        else:
            msg = "Selected resume is missing or exceeds 10 MB; email not sent."
            db.set_status(lead_id, STATUS_FAILED, msg)
            return False, msg

    try:
        context = ssl.create_default_context()
        if settings.smtp_use_ssl:
            with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=25) as server:
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)
        else:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=25) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        err = f"SMTP send failed: {exc}"
        db.set_status(lead_id, STATUS_FAILED, err)
        return False, err

    db.set_status(lead_id, STATUS_SENT, "")
    db.record_send(lead_id, recipient, mode="smtp")
    note = f" (attached {attached_name})" if attached_name else ""
    return True, f"Sent to {recipient}{note}."


def send_self_test_email(settings: Settings) -> tuple[bool, str]:
    """Send a harmless test email to your own SMTP_USER address to verify Gmail App Password."""
    if not settings.smtp_configured:
        return False, "SMTP_USER / SMTP_APP_PASSWORD not set in .env."
    target = settings.effective_from_email
    msg = EmailMessage()
    msg["From"] = formataddr((settings.effective_from_name, target)) if settings.effective_from_name else target
    msg["To"] = target
    msg["Subject"] = "offcampus-bot SMTP test — working"
    msg.set_content(
        "Your Gmail SMTP configuration is working!\n\n"
        f"Mode: DRY_RUN={settings.dry_run}\n"
        f"Daily limit: {settings.max_emails_per_day}\n"
    )
    try:
        context = ssl.create_default_context()
        if settings.smtp_use_ssl:
            with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, context=context, timeout=20) as server:
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as server:
                server.starttls(context=context)
                server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(msg)
        return True, f"Test email delivered to {target}."
    except (smtplib.SMTPException, OSError, TimeoutError) as exc:
        return False, f"SMTP test failed: {exc}"
