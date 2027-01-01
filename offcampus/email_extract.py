"""Email, URL, company, and role extraction helpers (including obfuscated recruiter emails)."""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlparse

EMAIL_RE = re.compile(
    r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15}\b"
)
MAILTO_RE = re.compile(r"mailto:([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,15})", re.I)
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.I)

# Handles common hiring post obfuscation: "hr [at] acme [dot] com", "jobs(at)co(dot)in"
OBFUSCATED_EMAIL_RE = re.compile(
    r"\b([a-zA-Z0-9._%+\-]+)\s*(?:\[at\]|\(at\)|\s+at\s+)\s*([a-zA-Z0-9.\-]+)\s*(?:\[dot\]|\(dot\)|\s+dot\s+)\s*([a-zA-Z]{2,12})\b",
    re.I,
)

# Domains / prefixes we should never cold-email as a recruiter
BLOCKED_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "sentry.io",
    "sentry.wixpress.com",
    "wixpress.com",
    "w3.org",
    "schema.org",
    "github.com",
    "linkedin.com",
    "email.linkedin.com",
    "naukri.com",
    "internshala.com",
    "wellfound.com",
    "angellist.com",
    "indeed.com",
    "glassdoor.com",
    "foundit.in",
    "unstop.com",
    "jobicy.com",
    "himalayas.app",
    "remotive.com",
    "arbeitnow.com",
    "ycombinator.com",
    "workatastartup.com",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "medium.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "googleapis.com",
    "gstatic.com",
    "googleusercontent.com",
    "amazonaws.com",
    "cloudflare.com",
}

BLOCKED_LOCAL_PREFIXES = (
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "unsubscribe",
    "mailer-daemon",
    "postmaster",
    "bounce",
    "notification",
    "notifications",
    "alerts",
    "news",
    "newsletter",
    "privacy",
    "legal",
    "abuse",
    "dmca",
    "security",
    "billing",
    "invoices",
    "webmaster",
    "support",
    "help",
    "sales",
    "investor",
    "investorrelations",
    "press",
    "media",
    "marketing",
    "partnerships",
    "compliance",
    "ethics",
    "accommodations",
    "accessibility",
    "feedback",
    "customercare",
    "grievance",
    "nodal",
)

BAD_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ico",
    ".pdf",
    ".mp4",
)

# Higher score = more likely a hiring/recruiter email
PREFERRED_LOCAL_KEYWORDS = (
    "career",
    "careers",
    "job",
    "jobs",
    "hiring",
    "hire",
    "talent",
    "recruit",
    "recruiting",
    "recruiter",
    "people",
    "hr",
    "intern",
    "internship",
    "campus",
    "founder",
    "founders",
    "apply",
    "work",
)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip = True
        for name, val in attrs:
            if name == "href" and val and val.lower().startswith("mailto:"):
                self.chunks.append(f" {val} ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip = False
        if tag in {"p", "br", "div", "li", "tr", "h1", "h2", "h3"}:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.chunks.append(data)


def html_to_text(html_content: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html_content or "")
    except Exception:
        return unescape(re.sub(r"<[^>]+>", " ", html_content or ""))
    text = unescape(" ".join(parser.chunks))
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def is_valid_recruiter_email(email: str) -> bool:
    e = (email or "").strip().lower().rstrip(".,;:)")
    if not e or "@" not in e or e.count("@") != 1:
        return False
    if any(e.endswith(ext) for ext in BAD_EXTENSIONS):
        return False
    if not EMAIL_RE.fullmatch(e):
        return False

    local, domain = e.split("@", 1)
    if len(local) < 2 or len(domain) < 4 or "." not in domain:
        return False
    if domain in BLOCKED_DOMAINS or any(domain.endswith(f".{bd}") for bd in BLOCKED_DOMAINS):
        return False
    if any(local == p or local.startswith(f"{p}+") or local.startswith(f"{p}.") or local.startswith(f"{p}-") for p in BLOCKED_LOCAL_PREFIXES):
        return False
    # Filter obvious hex/uuid tracking addresses like 829ab13f...@...
    if len(local) >= 24 and re.fullmatch(r"[0-9a-f\-_]+", local):
        return False
    return True


def _email_priority(email: str) -> tuple[int, str]:
    local = email.split("@", 1)[0].lower()
    score = 0
    for kw in PREFERRED_LOCAL_KEYWORDS:
        if kw in local:
            score -= 10
            break
    if local in {"info", "contact", "hello", "team"}:
        score -= 2
    return (score, email)


def extract_emails(text: str, extra_blocked_domains: set[str] | None = None) -> list[str]:
    """Extract, normalize, filter, and rank hiring-relevant email addresses."""
    if not text:
        return []
    found: set[str] = set()

    for m in MAILTO_RE.findall(text):
        found.add(m.strip().lower())
    for m in EMAIL_RE.findall(text):
        found.add(m.strip().lower())
    for local, host, tld in OBFUSCATED_EMAIL_RE.findall(text):
        candidate = f"{local.strip()}@{host.strip()}.{tld.strip()}".lower()
        found.add(candidate)

    blocked = extra_blocked_domains or set()
    valid: list[str] = []
    for e in found:
        if not is_valid_recruiter_email(e):
            continue
        domain = e.split("@", 1)[1]
        if domain in blocked or any(domain.endswith(f".{bd}") for bd in blocked):
            continue
        valid.append(e)

    return sorted(valid, key=_email_priority)


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for raw in URL_RE.findall(text):
        clean = raw.rstrip(".,;:)!?]")
        if clean.lower() in seen:
            continue
        parsed = urlparse(clean)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            seen.add(clean.lower())
            urls.append(clean)
    return urls


def pick_best_apply_url(urls: list[str]) -> str:
    """Prefer ATS / career links over generic social or tracking URLs."""
    if not urls:
        return ""
    ats_hints = (
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "workday",
        "smartrecruiters.com",
        "wellfound.com/jobs",
        "internshala.com/internship",
        "naukri.com/job-listings",
        "jobs.",
        "/jobs",
        "/careers",
        "/apply",
        "forms.gle",
        "docs.google.com/forms",
    )
    skip_hints = (
        "unsubscribe",
        "fonts.googleapis",
        "w3.org",
        "schema.org",
        "privacy",
        "terms",
        "facebook.com",
        "instagram.com",
        "youtube.com",
    )
    filtered = [u for u in urls if not any(s in u.lower() for s in skip_hints)]
    pool = filtered or urls
    for u in pool:
        if any(h in u.lower() for h in ats_hints):
            return u
    return pool[0]


def guess_company_and_role(text: str, email: str = "", url: str = "") -> tuple[str, str]:
    """Best-effort heuristic to extract company and job title from a hiring post or alert."""
    company = ""
    role = ""

    # Explicit "Company: X" / "Role: Y" patterns
    m_role = re.search(
        r"(?:role|position|title|opening|hiring for|looking for)\s*[:\-]\s*([^\n|•]{3,70})",
        text,
        re.I,
    )
    if m_role:
        role = m_role.group(1).strip(" .,-*")

    m_co = re.search(
        r"(?:company|organization|organisation|startup|at)\s*[:\-]\s*([^\n|•]{2,60})",
        text,
        re.I,
    )
    if m_co:
        company = m_co.group(1).strip(" .,-*")

    # "We are hiring a Software Engineer Intern at Acme"
    if not role:
        m = re.search(
            r"hiring\s+(?:a|an|for)?\s*([A-Z][A-Za-z0-9/+\- ]{3,55}?)(?:\s+at\s+|\s+in\s+|\s*\(|\n|\.|,|!)",
            text,
        )
        if m:
            role = m.group(1).strip()

    if not company:
        m = re.search(r"\bat\s+([A-Z][A-Za-z0-9&.\- ]{1,40}?)(?:\s*[(\n.,!|]|$)", text)
        if m:
            cand = m.group(1).strip()
            if cand.lower() not in {"the", "our", "this", "remote", "india"}:
                company = cand

    # Fallback company from email domain
    if not company and email and "@" in email:
        domain = email.split("@", 1)[1]
        base = domain.split(".")[0]
        if base and base not in {"gmail", "yahoo", "outlook", "hotmail", "protonmail", "icloud"}:
            company = base.replace("-", " ").title()

    # Fallback company from URL
    if not company and url:
        host = urlparse(url).netloc.lower()
        parts = [p for p in host.split(".") if p not in {"www", "jobs", "careers", "apply", "boards", "com", "io", "in", "co", "org", "ai"}]
        if parts:
            company = parts[0].replace("-", " ").title()

    return company[:80], role[:100]
