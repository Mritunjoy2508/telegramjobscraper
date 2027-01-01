"""All four lead & hiring-email discovery sources (ToS-compliant, zero pip deps)."""

from __future__ import annotations

import csv
import email as email_pkg
import imaplib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database
from .email_extract import (
    extract_emails,
    extract_urls,
    guess_company_and_role,
    html_to_text,
    pick_best_apply_url,
)

USER_AGENT = "offcampus-bot/1.0 (+personal-job-search-assistant)"
MAX_FETCH_BYTES = 512_000

# Domains we never try to scrape directly (login walls / anti-bot / ToS)
NO_DIRECT_FETCH_DOMAINS = (
    "linkedin.com",
    "lnkd.in",
    "naukri.com",
    "glassdoor.com",
    "indeed.com",
    "instagram.com",
    "facebook.com",
    "twitter.com",
    "x.com",
)


def _decode_mime_header(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            try:
                parts.append(chunk.decode(charset or "utf-8", errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return " ".join(parts).strip()


def _extract_email_message_body(msg: Message) -> tuple[str, str]:
    """Returns (plain_text, raw_html)."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                decoded = payload.decode(charset, errors="replace")
            except LookupError:
                decoded = payload.decode("utf-8", errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(decoded)
            else:
                plain_parts.append(decoded)
    return "\n".join(plain_parts), "\n".join(html_parts)


def _is_no_fetch_url(url: str) -> bool:
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(host == d or host.endswith(f".{d}") for d in NO_DIRECT_FETCH_DOMAINS)


def fetch_public_page_text(url: str, timeout: int = 10) -> str:
    """Respectful HTTP fetch of public job/career/contact pages only."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or _is_no_fetch_url(url):
        return ""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if not any(t in ctype for t in ("text/", "html", "json", "xml")):
                return ""
            raw = resp.read(MAX_FETCH_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            text = raw.decode(charset, errors="replace")
            return html_to_text(text) if "html" in ctype or "<html" in text[:400].lower() else text
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return ""


def enrich_emails_from_url(url: str, own_email: str = "") -> list[str]:
    """Fetch a public job/career page (and its site /careers /contact links) to find public hiring emails."""
    if not url or _is_no_fetch_url(url):
        return []
    blocked_domains = set()
    if own_email and "@" in own_email:
        _, own_domain = own_email.lower().split("@", 1)
        if own_domain not in {"gmail.com", "yahoo.com", "outlook.com"}:
            blocked_domains.add(own_domain)

    page_text = fetch_public_page_text(url)
    emails = extract_emails(page_text, extra_blocked_domains=blocked_domains)
    if emails:
        return [e for e in emails if e != own_email.lower()]

    # Try common public contact/career paths on the same origin (skip big ATS aggregators)
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    if any(ats in host for ats in ("greenhouse.io", "lever.co", "ashbyhq.com", "workday", "remotive.com", "arbeitnow.com", "jobicy.com", "himalayas.app", "news.ycombinator.com")):
        return []
    origin = f"{parsed.scheme}://{parsed.netloc}"
    for path in ("/careers", "/jobs", "/contact"):
        cand_url = origin + path
        if cand_url.rstrip("/") == url.rstrip("/"):
            continue
        sub_text = fetch_public_page_text(cand_url, timeout=8)
        found = [e for e in extract_emails(sub_text, extra_blocked_domains=blocked_domains) if e != own_email.lower()]
        if found:
            return found
    return []


def hunter_domain_emails(domain: str, api_key: str, limit: int = 3) -> list[str]:
    """Optional Hunter.io domain-search enrichment for verified hiring/recruiter emails."""
    if not domain or not api_key:
        return []
    clean_domain = domain.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
    url = (
        f"https://api.hunter.io/v2/domain-search?"
        f"domain={urllib.parse.quote(clean_domain)}&limit=10&api_key={urllib.parse.quote(api_key)}"
    )
    data = _fetch_json(url, timeout=10)
    if not isinstance(data, dict):
        return []
    emails_raw = (data.get("data") or {}).get("emails") or []
    preferred_kw = ("talent", "recruit", "hiring", "career", "hr", "people", "campus", "founder", "cto", "ceo")
    scored: list[tuple[int, str]] = []
    for entry in emails_raw:
        addr = str(entry.get("value") or "").strip().lower()
        if not addr or "@" not in addr:
            continue
        pos = str(entry.get("position") or "").lower()
        dept = str(entry.get("department") or "").lower()
        blob = f"{addr.split('@')[0]} {pos} {dept}"
        score = 0 if any(k in blob for k in preferred_kw) else 1
        if entry.get("type") == "generic" and score == 0:
            score = -1
        scored.append((score, addr))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [addr for _, addr in scored[:limit]]


def _is_india_eligible_location(location_text: str) -> bool:
    """Return True if a remote location string is unrestricted or eligible from India."""
    loc = (location_text or "").strip().lower()
    if not loc:
        return True
    positive_hints = (
        "india",
        "worldwide",
        "anywhere",
        "global",
        "apac",
        "asia",
        "bengaluru",
        "bangalore",
        "hyderabad",
        "pune",
        "mumbai",
        "delhi",
        "gurgaon",
        "gurugram",
        "noida",
        "chennai",
        "kolkata",
        "ist",
    )
    return any(p in loc for p in positive_hints)


def matches_targeting(settings: Settings, title: str, text: str = "", location: str = "") -> bool:
    """Filter public board jobs against role keywords, exclusions, and location rules."""
    t = settings.targeting or {}
    include_kws = [str(k).strip().lower() for k in t.get("keywords", []) if str(k).strip()]
    exclude_kws = [str(k).strip().lower() for k in t.get("exclude_keywords", []) if str(k).strip()]
    exclude_locs = [str(k).strip().lower() for k in t.get("exclude_locations", []) if str(k).strip()]
    loc_kws = [str(k).strip().lower() for k in t.get("locations", []) if str(k).strip()]
    match_desc = bool(t.get("match_description", False))

    hay_title = (title or "").lower()
    hay_loc = (location or "").lower()
    hay_all = f"{title} {location} {text}".lower()

    if any(ex in hay_title for ex in exclude_kws):
        return False
    if exclude_locs and (
        any(el in hay_loc for el in exclude_locs)
        or any(el in hay_title for el in exclude_locs)
    ):
        return False
    target_hay = hay_all if match_desc else hay_title
    if include_kws and not any(kw in target_hay for kw in include_kws):
        return False
    if loc_kws and not any(lk in f"{hay_loc} {hay_title}" for lk in loc_kws):
        return False
    return True


# ── Source 1: Pasted text / forwarded LinkedIn or WhatsApp post / public URL ──
def parse_text_or_url_lead(
    raw_text: str,
    settings: Settings,
    source: str = "telegram",
) -> tuple[list[dict[str, Any]], str | None]:
    """Parse pasted hiring text or a public URL into lead dicts. Returns (leads, notice)."""
    text = (raw_text or "").strip()
    if not text:
        return [], "Please paste a hiring post, job description, email, or URL."

    urls = extract_urls(text)
    apply_url = pick_best_apply_url(urls)
    own_email = settings.effective_from_email.lower()
    emails = [e for e in extract_emails(text) if e != own_email]

    notice: str | None = None
    # If the user sent only a URL (no post body), try to fetch it if public
    if not emails and urls and len(text.split()) <= 3:
        target = urls[0]
        if _is_no_fetch_url(target):
            notice = (
                "That looks like a login-gated platform URL (e.g., LinkedIn/Naukri). "
                "I won't bypass platform restrictions — just copy & paste the post text or JD here "
                "and I'll extract the hiring email, draft your mail, and ask for Approve/Reject!"
            )
            company, role = guess_company_and_role("", url=target)
            return [
                {
                    "source": source,
                    "company": company,
                    "role": role,
                    "location": "",
                    "recipient_email": "",
                    "apply_url": target,
                    "snippet": f"Saved link (paste post text to extract recruiter email): {target}",
                }
            ], notice
        fetched = fetch_public_page_text(target)
        if fetched:
            text = f"{text}\n\n{fetched[:3500]}"
            emails = [e for e in extract_emails(fetched) if e != own_email]
            if not emails and settings.enrich_career_pages:
                emails = enrich_emails_from_url(target, own_email=own_email)

    if not emails and apply_url and settings.enrich_career_pages and not _is_no_fetch_url(apply_url):
        emails = enrich_emails_from_url(apply_url, own_email=own_email)

    company, role = guess_company_and_role(text, email=emails[0] if emails else "", url=apply_url)

    if emails:
        leads = [
            {
                "source": source,
                "company": company,
                "role": role,
                "location": "",
                "recipient_email": em,
                "apply_url": apply_url,
                "snippet": text[:2000],
            }
            for em in emails[:5]
        ]
        return leads, notice

    return [
        {
            "source": source,
            "company": company,
            "role": role,
            "location": "",
            "recipient_email": "",
            "apply_url": apply_url,
            "snippet": text[:2000],
        }
    ], notice


# ── Source 2: IMAP job-alert inbox (LinkedIn / Naukri / Internshala / Wellfound) ──
def fetch_imap_leads(settings: Settings, db: Database) -> tuple[list[dict[str, Any]], str | None]:
    """Read recent job-alert emails via IMAP and extract recruiter emails & apply links."""
    if not settings.imap_configured:
        return [], "IMAP not enabled or credentials missing."

    leads: list[dict[str, Any]] = []
    since_str = (datetime.now(timezone.utc) - timedelta(days=settings.imap_lookback_days)).strftime(
        "%d-%b-%Y"
    )
    own_email = settings.effective_from_email.lower()

    conn: imaplib.IMAP4_SSL | None = None
    try:
        conn = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
        conn.login(settings.imap_user, settings.imap_password)
        status, _ = conn.select(settings.imap_folder, readonly=True)
        if status != "OK":
            return [], f"Could not open IMAP folder '{settings.imap_folder}'."

        status, data = conn.uid("search", None, "SINCE", since_str)
        if status != "OK" or not data or not data[0]:
            return [], None

        uids = data[0].split()
        # Inspect newest first, capped by imap_max_messages
        for raw_uid in reversed(uids[-settings.imap_max_messages :]):
            uid = raw_uid.decode("ascii", errors="ignore")
            if db.is_imap_processed(uid):
                continue

            status, msg_data = conn.uid("fetch", raw_uid, "(RFC822)")
            if status != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                continue
            msg = email_pkg.message_from_bytes(msg_data[0][1])
            subject = _decode_mime_header(msg.get("Subject"))
            sender = _decode_mime_header(msg.get("From")).lower()

            # Check sender filter if configured
            subject_lower = subject.lower()
            sender_match = (
                not settings.imap_sender_filters
                or any(f in sender for f in settings.imap_sender_filters)
                or any(k in subject_lower for k in ("job alert", "hiring", "internship", "opening", "opportunity"))
            )
            if not sender_match:
                db.mark_imap_processed(uid, subject)
                continue

            plain, raw_html = _extract_email_message_body(msg)
            combined_text = f"{subject}\n{plain}\n{html_to_text(raw_html)}".strip()
            urls = extract_urls(f"{plain}\n{raw_html}")
            apply_url = pick_best_apply_url(urls)
            found_emails = [e for e in extract_emails(combined_text) if e != own_email]

            source_tag = "imap-alert"
            for plat in ("linkedin", "naukri", "internshala", "wellfound", "indeed", "unstop", "cutshort", "instahyre"):
                if plat in sender:
                    source_tag = f"imap-{plat}"
                    break

            company, role = guess_company_and_role(
                f"{subject}\n{combined_text[:1500]}",
                email=found_emails[0] if found_emails else "",
                url=apply_url,
            )

            if found_emails:
                for em in found_emails[:3]:
                    leads.append(
                        {
                            "source": source_tag,
                            "company": company,
                            "role": role or subject[:90],
                            "location": "",
                            "recipient_email": em,
                            "apply_url": apply_url,
                            "snippet": f"Subject: {subject}\n{combined_text[:1500]}",
                        }
                    )
            elif apply_url:
                leads.append(
                    {
                        "source": source_tag,
                        "company": company,
                        "role": role or subject[:90],
                        "location": "",
                        "recipient_email": "",
                        "apply_url": apply_url,
                        "snippet": f"Subject: {subject}\n{combined_text[:1000]}",
                    }
                )

            db.mark_imap_processed(uid, subject)
    except (imaplib.IMAP4.error, OSError, TimeoutError) as exc:
        return leads, f"IMAP error: {exc}"
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
    return leads, None


# ── Source 3: Public job APIs (Remotive, Arbeitnow) + career-page email enrichment ──
def _fetch_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, ValueError, TimeoutError, OSError):
        return None


def fetch_remotive_leads(settings: Settings, limit: int = 15) -> list[dict[str, Any]]:
    src_cfg = settings.sources or {}
    if src_cfg.get("remotive_enabled") is False:
        return []
    query = urllib.parse.quote(str((settings.targeting or {}).get("search_query", "software engineer")))
    data = _fetch_json(f"https://remotive.com/api/remote-jobs?search={query}&limit={max(limit * 2, 20)}")
    if not isinstance(data, dict):
        return []

    own_email = settings.effective_from_email.lower()
    leads: list[dict[str, Any]] = []
    for job in data.get("jobs", []):
        title = str(job.get("title") or "").strip()
        company = str(job.get("company_name") or "").strip()
        location = str(job.get("candidate_required_location") or "Remote").strip()
        url = str(job.get("url") or "").strip()
        desc_text = html_to_text(str(job.get("description") or ""))

        if not _is_india_eligible_location(location):
            continue
        if not matches_targeting(settings, title, desc_text[:800], location=location):
            continue

        emails = [e for e in extract_emails(desc_text) if e != own_email]
        if not emails and settings.enrich_career_pages and url:
            emails = enrich_emails_from_url(url, own_email=own_email)

        leads.append(
            {
                "source": "remotive",
                "company": company,
                "role": title,
                "location": location,
                "recipient_email": emails[0] if emails else "",
                "apply_url": url,
                "snippet": desc_text[:1800],
            }
        )
        if len(leads) >= limit:
            break
    return leads


def fetch_arbeitnow_leads(settings: Settings, limit: int = 15) -> list[dict[str, Any]]:
    src_cfg = settings.sources or {}
    if src_cfg.get("arbeitnow_enabled") is False:
        return []
    data = _fetch_json("https://www.arbeitnow.com/api/job-board-api")
    if not isinstance(data, dict):
        return []

    own_email = settings.effective_from_email.lower()
    leads: list[dict[str, Any]] = []
    for job in data.get("data", []):
        title = str(job.get("title") or "").strip()
        company = str(job.get("company_name") or "").strip()
        location = str(job.get("location") or "").strip()
        url = str(job.get("url") or "").strip()
        desc_text = html_to_text(str(job.get("description") or ""))

        if not matches_targeting(settings, title, desc_text[:800], location=location):
            continue

        emails = [e for e in extract_emails(desc_text) if e != own_email]
        leads.append(
            {
                "source": "arbeitnow",
                "company": company,
                "role": title,
                "location": location,
                "recipient_email": emails[0] if emails else "",
                "apply_url": url,
                "snippet": desc_text[:1800],
            }
        )
        if len(leads) >= limit:
            break
    return leads


def fetch_jobicy_leads(settings: Settings, limit: int = 15) -> list[dict[str, Any]]:
    """Fetch India-eligible remote jobs from Jobicy public API."""
    src_cfg = settings.sources or {}
    if src_cfg.get("jobicy_enabled") is False:
        return []
    geo = urllib.parse.quote(str(src_cfg.get("jobicy_geo", "india")).strip().lower() or "india")
    data = _fetch_json(f"https://jobicy.com/api/v2/remote-jobs?count=50&geo={geo}")
    if not isinstance(data, dict):
        return []

    own_email = settings.effective_from_email.lower()
    leads: list[dict[str, Any]] = []
    for job in data.get("jobs", []):
        title = html_to_text(str(job.get("jobTitle") or "")).strip()
        company = html_to_text(str(job.get("companyName") or "")).strip()
        location = str(job.get("jobGeo") or "India").strip()
        url = str(job.get("url") or "").strip()
        desc_text = html_to_text(str(job.get("jobDescription") or job.get("jobExcerpt") or ""))

        if not matches_targeting(settings, title, desc_text[:800], location=location):
            continue

        emails = [e for e in extract_emails(desc_text) if e != own_email]

        leads.append(
            {
                "source": "jobicy-india",
                "company": company,
                "role": title,
                "location": location,
                "recipient_email": emails[0] if emails else "",
                "apply_url": url,
                "snippet": desc_text[:1800],
            }
        )
        if len(leads) >= limit:
            break
    return leads


def fetch_himalayas_leads(settings: Settings, limit: int = 15) -> list[dict[str, Any]]:
    """Fetch worldwide or India-eligible remote jobs from Himalayas public API."""
    src_cfg = settings.sources or {}
    if src_cfg.get("himalayas_enabled") is False:
        return []
    data = _fetch_json("https://himalayas.app/jobs/api?limit=50")
    if not isinstance(data, dict):
        return []

    own_email = settings.effective_from_email.lower()
    leads: list[dict[str, Any]] = []
    for job in data.get("jobs", []):
        title = str(job.get("title") or "").strip()
        company = str(job.get("companyName") or "").strip()
        restrictions = job.get("locationRestrictions") or []
        if isinstance(restrictions, list) and restrictions:
            loc_str = ", ".join(str(x).strip() for x in restrictions if str(x).strip())
            if not _is_india_eligible_location(loc_str):
                continue
        else:
            loc_str = "Worldwide Remote"

        url = str(job.get("applicationLink") or job.get("guid") or "").strip()
        desc_text = html_to_text(str(job.get("description") or job.get("excerpt") or ""))

        if not matches_targeting(settings, title, desc_text[:800], location=loc_str):
            continue

        emails = [e for e in extract_emails(desc_text) if e != own_email]
        leads.append(
            {
                "source": "himalayas",
                "company": company,
                "role": title,
                "location": loc_str,
                "recipient_email": emails[0] if emails else "",
                "apply_url": url,
                "snippet": desc_text[:1800],
            }
        )
        if len(leads) >= limit:
            break
    return leads


def fetch_hn_whoishiring_leads(settings: Settings, limit: int = 15) -> list[dict[str, Any]]:
    """Fetch India-eligible startup posts (often with direct founder/recruiter emails) from HN Who is Hiring."""
    src_cfg = settings.sources or {}
    if src_cfg.get("hn_enabled") is False:
        return []
    search = _fetch_json(
        'https://hn.algolia.com/api/v1/search_by_date?query=%22Ask%20HN:%20Who%20is%20hiring%22&tags=story&hitsPerPage=5'
    )
    if not isinstance(search, dict):
        return []
    story_id = ""
    story_title = ""
    for hit in search.get("hits", []):
        title = str(hit.get("title") or "")
        if "who is hiring" in title.lower():
            story_id = str(hit.get("objectID") or "")
            story_title = title
            break
    if not story_id:
        return []

    comments_data = _fetch_json(
        f"https://hn.algolia.com/api/v1/search?tags=comment,story_{story_id}&hitsPerPage=200"
    )
    if not isinstance(comments_data, dict):
        return []

    own_email = settings.effective_from_email.lower()
    t = settings.targeting or {}
    include_kws = [str(k).strip().lower() for k in t.get("keywords", []) if str(k).strip()]
    exclude_kws = [str(k).strip().lower() for k in t.get("exclude_keywords", []) if str(k).strip()]
    exclude_locs = [str(k).strip().lower() for k in t.get("exclude_locations", []) if str(k).strip()]

    candidates: list[dict[str, Any]] = []
    india_markers = (
        "india", "bengaluru", "bangalore", "hyderabad", "pune", "mumbai",
        "delhi", "gurgaon", "gurugram", "noida", "chennai", "kolkata",
        "worldwide", "anywhere", "global", "apac", "remote (global)", "remote worldwide",
    )

    for hit in comments_data.get("hits", []):
        if str(hit.get("parent_id") or "") != story_id:
            continue
        raw_html = str(hit.get("comment_text") or "")
        text = html_to_text(raw_html)
        if not text:
            continue
        first_line = text.splitlines()[0].strip()
        first_lower = first_line.lower()

        if not any(m in text[:500].lower() for m in india_markers):
            continue
        if any(el in first_lower for el in exclude_locs) and "india" not in first_lower and "worldwide" not in first_lower:
            continue
        if any(ex in first_lower for ex in exclude_kws):
            continue
        if include_kws and not any(kw in text[:900].lower() for kw in include_kws):
            continue

        parts = [p.strip() for p in first_line.split("|") if p.strip()]
        company = parts[0][:80] if parts else ""
        role = ""
        location = ""
        for p in parts[1:]:
            pl = p.lower()
            if any(loc_h in pl for loc_h in ("remote", "india", "bengaluru", "bangalore", "mumbai", "hyderabad", "pune", "delhi", "onsite", "hybrid")):
                location = (location + " / " + p).strip(" /")
            elif not role:
                role = p[:100]
        if not role:
            role = (parts[1][:100] if len(parts) > 1 else "Software / AI Role")

        emails = [e for e in extract_emails(text) if e != own_email]
        urls = extract_urls(raw_html)
        apply_url = pick_best_apply_url(urls) or f"https://news.ycombinator.com/item?id={hit.get('objectID')}"

        candidates.append(
            {
                "source": "hn-hiring",
                "company": company,
                "role": role,
                "location": location or "Remote / India",
                "recipient_email": emails[0] if emails else "",
                "apply_url": apply_url,
                "snippet": f"{story_title}\n{text[:1800]}",
            }
        )

    candidates.sort(
        key=lambda x: (
            0 if x["recipient_email"] else 1,
            0 if "india" in (x["location"] + " " + x["snippet"][:300]).lower() else 1,
        )
    )
    return candidates[:limit]


def _is_strict_india_location(location_text: str) -> bool:
    """True when an ATS board location explicitly targets India or an Indian hub."""
    loc = (location_text or "").strip().lower()
    if not loc:
        return False
    india_hubs = (
        "india",
        "bengaluru",
        "bangalore",
        "hyderabad",
        "pune",
        "mumbai",
        "delhi",
        "gurgaon",
        "gurugram",
        "noida",
        "chennai",
        "kolkata",
        "ahmedabad",
        "jaipur",
        "indore",
        "kochi",
        "remote - india",
        "remote, india",
    )
    return any(h in loc for h in india_hubs)


def fetch_indian_ats_leads(settings: Settings, limit_total: int = 25, per_board_limit: int = 4) -> list[dict[str, Any]]:
    """Fetch India-only openings directly from curated Greenhouse, Lever, and Ashby public APIs."""
    src_cfg = settings.sources or {}
    boards = src_cfg.get("ats_boards") or []
    if not isinstance(boards, list) or not boards:
        return []

    own_email = settings.effective_from_email.lower()
    hunter_cache: dict[str, list[str]] = {}
    domain_email_cache: dict[str, list[str]] = {}
    leads: list[dict[str, Any]] = []

    def resolve_company_emails(domain: str, jd_text: str) -> list[str]:
        found = [e for e in extract_emails(jd_text) if e != own_email]
        if found:
            return found
        if not domain:
            return []
        if settings.hunter_api_key:
            if domain not in hunter_cache:
                hunter_cache[domain] = hunter_domain_emails(domain, settings.hunter_api_key)
            if hunter_cache[domain]:
                return hunter_cache[domain]
        if settings.enrich_career_pages:
            if domain not in domain_email_cache:
                domain_email_cache[domain] = enrich_emails_from_url(f"https://{domain}/careers", own_email=own_email)
            if domain_email_cache[domain]:
                return domain_email_cache[domain]
        return []

    for board in boards:
        if len(leads) >= limit_total:
            break
        if not isinstance(board, dict):
            continue
        provider = str(board.get("provider") or "").strip().lower()
        slug = str(board.get("slug") or "").strip()
        company_name = str(board.get("name") or slug.title()).strip()
        domain = str(board.get("domain") or "").strip().lower()
        if not provider or not slug:
            continue

        board_leads = 0
        if provider == "greenhouse":
            data = _fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs?content=true", timeout=12)
            for job in (data.get("jobs", []) if isinstance(data, dict) else []):
                title = str(job.get("title") or "").strip()
                location = str((job.get("location") or {}).get("name") or "").strip()
                if not _is_strict_india_location(location):
                    continue
                if not matches_targeting(settings, title, location=location):
                    continue
                url = str(job.get("absolute_url") or "").strip()
                desc_text = html_to_text(str(job.get("content") or ""))
                emails = resolve_company_emails(domain, desc_text)
                leads.append(
                    {
                        "source": f"ats-gh-{slug}",
                        "company": company_name,
                        "role": title,
                        "location": location,
                        "recipient_email": emails[0] if emails else "",
                        "apply_url": url,
                        "snippet": desc_text[:1800],
                    }
                )
                board_leads += 1
                if board_leads >= per_board_limit or len(leads) >= limit_total:
                    break

        elif provider == "lever":
            data = _fetch_json(f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json", timeout=12)
            for job in (data if isinstance(data, list) else []):
                title = str(job.get("text") or "").strip()
                location = str((job.get("categories") or {}).get("location") or "").strip()
                if not _is_strict_india_location(location):
                    continue
                if not matches_targeting(settings, title, location=location):
                    continue
                url = str(job.get("hostedUrl") or job.get("applyUrl") or "").strip()
                desc_text = html_to_text(str(job.get("descriptionPlain") or job.get("description") or ""))
                emails = resolve_company_emails(domain, desc_text)
                leads.append(
                    {
                        "source": f"ats-lever-{slug}",
                        "company": company_name,
                        "role": title,
                        "location": location,
                        "recipient_email": emails[0] if emails else "",
                        "apply_url": url,
                        "snippet": desc_text[:1800],
                    }
                )
                board_leads += 1
                if board_leads >= per_board_limit or len(leads) >= limit_total:
                    break

        elif provider == "ashby":
            data = _fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}", timeout=12)
            for job in (data.get("jobs", []) if isinstance(data, dict) else []):
                title = str(job.get("title") or "").strip()
                location = str(job.get("location") or "").strip()
                secondary = job.get("secondaryLocations") or []
                if isinstance(secondary, list) and secondary:
                    location = ", ".join([location] + [str(x.get("location") if isinstance(x, dict) else x) for x in secondary]).strip(", ")
                if not _is_strict_india_location(location):
                    continue
                if not matches_targeting(settings, title, location=location):
                    continue
                url = str(job.get("jobUrl") or "").strip()
                desc_text = html_to_text(str(job.get("descriptionHtml") or job.get("descriptionPlain") or ""))
                emails = resolve_company_emails(domain, desc_text)
                leads.append(
                    {
                        "source": f"ats-ashby-{slug}",
                        "company": company_name,
                        "role": title,
                        "location": location,
                        "recipient_email": emails[0] if emails else "",
                        "apply_url": url,
                        "snippet": desc_text[:1800],
                    }
                )
                board_leads += 1
                if board_leads >= per_board_limit or len(leads) >= limit_total:
                    break

    # Prioritize leads that resolved a direct email
    leads.sort(key=lambda x: (0 if x["recipient_email"] else 1, x["source"]))
    return leads


# ── Source 4: CSV batch import ────────────────────────────────────────────────
def load_csv_leads(csv_path: Path, settings: Settings) -> list[dict[str, Any]]:
    """Import leads from a CSV file with flexible header names."""
    if not csv_path.is_file():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    def pick(row: dict[str, str], *keys: str) -> str:
        lowered = {re.sub(r"[^a-z0-9]", "", k.lower()): (v or "").strip() for k, v in row.items() if k}
        for k in keys:
            val = lowered.get(re.sub(r"[^a-z0-9]", "", k.lower()), "")
            if val:
                return val
        return ""

    own_email = settings.effective_from_email.lower()
    leads: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            email_raw = pick(row, "email", "recipient_email", "recruiter_email", "hr_email", "contact_email")
            company = pick(row, "company", "organization", "company_name")
            role = pick(row, "role", "title", "position", "job_title")
            location = pick(row, "location", "city")
            apply_url = pick(row, "url", "apply_url", "link", "job_url", "career_url")
            snippet = pick(row, "notes", "snippet", "description", "jd", "post")
            source = pick(row, "source", "platform") or "csv"

            emails = [e for e in extract_emails(f"{email_raw} {snippet}") if e != own_email]
            if not emails and apply_url and settings.enrich_career_pages and not _is_no_fetch_url(apply_url):
                emails = enrich_emails_from_url(apply_url, own_email=own_email)

            if not (emails or apply_url or company):
                continue

            leads.append(
                {
                    "source": source,
                    "company": company,
                    "role": role,
                    "location": location,
                    "recipient_email": emails[0] if emails else "",
                    "apply_url": apply_url,
                    "snippet": snippet,
                }
            )
    return leads
