"""Explainable early-career fit ranking, URL identity and default watchlist."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from .career_ops_bridge import select_cv_track

DEFAULT_BOARDS = [
    {"provider": provider, "slug": slug, "name": name}
    for provider, slug, name in [
        ("greenhouse", "razorpaysoftwareprivatelimited", "Razorpay"),
        ("greenhouse", "inmobi", "InMobi"),
        ("lever", "paytm", "Paytm"),
        ("lever", "fampay", "Fam"),
        ("ashby", "bureau", "Bureau"),
        ("ashby", "bolna", "Bolna AI"),
        ("ashby", "Meraki-Labs", "Meraki Labs"),
        ("ashby", "sycamore", "Sycamore"),
        ("ashby", "sensor-tower", "Sensor Tower"),
        ("ashby", "valerie-group", "Valerie Group"),
        ("ashby", "parker", "Parker"),
    ]
]
TRACKING = {"gh_src", "lever-source", "trackingid", "refid", "trk", "source", "ref", "gclid", "fbclid"}
INDIA = re.compile(r"\b(india|bangalore|bengaluru|hyderabad|pune|mumbai|delhi|gurugram|gurgaon|noida|chennai|kolkata|ahmedabad|jaipur|indore|kochi|bhubaneswar)\b", re.I)
FRESH = re.compile(r"\b(freshers?|fresh graduates?|recent graduates?|new graduates?|entry.level|graduate trainee|2027 batch|batch of 2027|0\s*(?:[-–—]|to)\s*[12]\s*(?:years?|yrs?))\b", re.I)
SENIOR = re.compile(r"\b(senior|sr\.?|principal|director|vice president|head of|staff|lead|manager ii|engineer ii|engineer iii|analyst ii)\b", re.I)
INTERN = re.compile(r"\b(intern|internship|summer trainee)\b", re.I)
YEARS = re.compile(r"(?<![\d.])(\d{1,2})\s*(?:\+|(?:[-–—]|to)\s*\d{1,2})?\s*(?:years?|yrs?)\s*(?:of\s+|in\s+|as\s+)?(?:[\w/-]+\s+){0,6}(?:experience|exp\b|analyst|engineering|consulting|development|analytics|data science|machine learning|product management|security)\b", re.I)
YEARS_ALT = re.compile(r"\b(?:experience|exp)\s*(?:of|:|-)?\s*(\d{1,2})\s*(?:\+|(?:[-–—]|to)\s*\d{1,2})?\s*(?:years?|yrs?)\b", re.I)

def canonical_url(raw: str) -> str:
    """Keep requisition IDs and case-sensitive paths; remove only common tracking params."""
    try:
        p = urlsplit(raw.strip())
        if p.scheme not in {"http", "https"} or not p.hostname or p.username or p.password:
            return ""
        q = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                   if k.lower() not in TRACKING and not k.lower().startswith("utm_"))
        host = p.netloc.lower()
        return urlunsplit((p.scheme.lower(), host, p.path.rstrip("/"), urlencode(q), ""))
    except ValueError:
        return ""

def keyword_in(kw: str, text: str) -> bool:
    return bool(kw and re.search(r"(?<!\w)" + re.escape(kw.lower()) + r"(?!\w)", text.lower()))

def rate_lead(settings, lead: dict) -> dict:
    """A fit heuristic, never a hiring probability or guarantee of eligibility."""
    role = str(lead.get("role") or "")
    jd = str(lead.get("snippet") or "")
    location = str(lead.get("location") or "")
    combined = role + " " + jd
    track, track_config = select_cv_track(settings, role=role, snippet=jd)
    targets = settings.targeting or {}
    title_hits = [str(k) for k in targets.get("keywords", []) if keyword_in(str(k), role)]
    skills_base = track_config.get("skills") or settings.candidate.get("skills") or []
    skills = [str(s) for s in skills_base if keyword_in(str(s), combined)]
    india = bool(INDIA.search(location + " " + role))
    remote = bool(re.search(r"\b(worldwide|anywhere|global remote|remote worldwide|apac)\b", location, re.I))
    fresh = bool(FRESH.search(combined))
    years = [int(m.group(1)) for pat in (YEARS, YEARS_ALT) for m in pat.finditer(combined)]
    gap = max(years, default=-1) > int(targets.get("experience_years", 0)) or bool(SENIOR.search(role))
    if gap:
        label = "Experience gap — inspect wording"
    elif fresh:
        label = "Entry-level signal — verify"
    else:
        label = "Eligibility unconfirmed"
    score = min(100, (40 if title_hits else 18) + min(25, 5*len(skills)) +
                (15 if india else 10 if remote else 0) + (15 if fresh else 0))
    reasons = ["Title: " + (", ".join(title_hits[:3]) if title_hits else "no explicit target phrase"),
               "Skills: " + (", ".join(skills[:6]) if skills else "no exact keyword match")]
    if india: reasons.append("India location signal")
    elif remote: reasons.append("Remote eligibility needs confirmation")
    else: reasons.append("Location needs confirmation")
    if years: reasons.append(f"Up to {max(years)}+ years mentioned; check requirement vs preference")
    if targets.get("keywords") and not title_hits:
        snippet_match = any(keyword_in(str(k), jd) for k in targets["keywords"])
        score = min(score, 55 if str(lead.get("source", "")).startswith("search-") and snippet_match else 35)
    if gap: score = min(score, 35)
    if INTERN.search(role) and targets.get("include_internships") is False:
        score = min(score, 30)
        reasons.append("Internship excluded by preference")
    if not india and not remote and location and location.lower() not in {"remote", "unknown", "unspecified"}:
        score = min(score, 30)
    if str(lead.get("source", "")).startswith("search-"):
        if title_hits or any(keyword_in(str(k), jd) for k in targets.get("keywords", [])):
            if not gap: score = max(50, score)
        label = "Indexed lead — verify original post"
        score = min(score, 60)
    return {"fit_score": score, "fit_label": label, "fit_reasons": " | ".join(reasons), "cv_track": track}

def ranked(settings, items):
    return sorted(items, key=lambda lead: rate_lead(settings, lead)["fit_score"], reverse=True)
