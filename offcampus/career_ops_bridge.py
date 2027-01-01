"""Bridge to reuse data, CV PDFs, and tracker files from the sibling career-ops checkout."""

from __future__ import annotations

import csv
import re
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Settings


def _safe_read_tsv(path: Path) -> list[list[str]]:
    if not path.is_file():
        return []
    rows: list[list[str]] = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        rows.append(line.split("\t"))
    return rows


def load_career_ops_scan_leads(settings: Settings, limit: int = 50) -> list[dict[str, Any]]:
    """Read discovered job postings from career-ops/data/scan-history.tsv."""
    tsv = settings.career_ops_dir / "data" / "scan-history.tsv"
    rows = _safe_read_tsv(tsv)
    if not rows:
        return []

    leads: list[dict[str, Any]] = []
    # Skip header if detected
    start = 0
    if rows and any(h in rows[0][0].lower() for h in ("url", "date", "company")):
        start = 1

    for cols in reversed(rows[start:]):
        if len(cols) < 2:
            continue
        # career-ops scan-history.tsv stores url + metadata columns; match URL flexibly
        url = next((c.strip() for c in cols if c.strip().startswith(("http://", "https://"))), "")
        if not url:
            continue
        non_url = [c.strip() for c in cols if c.strip() != url]
        status_lower = " ".join(non_url).lower()
        if "skipped_expired" in status_lower or "rejected" in status_lower:
            continue
        company = non_url[1] if len(non_url) >= 2 else ""
        role = non_url[2] if len(non_url) >= 3 else ""
        # Avoid dates or status flags as company/role
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", company):
            company = non_url[2] if len(non_url) >= 3 else ""
            role = non_url[3] if len(non_url) >= 4 else ""
        leads.append(
            {
                "source": "career-ops-scan",
                "company": company[:80],
                "role": role[:100],
                "location": "",
                "recipient_email": "",
                "apply_url": url,
                "snippet": " | ".join(non_url[:5]),
            }
        )
        if len(leads) >= limit:
            break
    return leads


def select_cv_track(
    settings: Settings,
    role: str = "",
    snippet: str = "",
) -> tuple[str, dict[str, Any]]:
    """Choose the best CV track from config.json `cv_tracks` using title-first keyword scoring."""
    tracks = settings.cv_tracks or {}
    if not tracks:
        return "", {}

    role_l = (role or "").lower()
    snippet_l = (snippet or "").lower()[:1200]
    best_name = ""
    best_score = (-1, -1)

    for name, cfg in tracks.items():
        if not isinstance(cfg, dict):
            continue
        kws = [str(k).strip().lower() for k in cfg.get("match_keywords", []) if str(k).strip()]
        def matches(kw: str, text: str) -> bool:
            return bool(re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", text))
        score = (sum(matches(kw, role_l) for kw in kws),
                 sum(matches(kw, snippet_l) for kw in kws))
        if score > best_score:
            best_score = score
            best_name = name

    if best_score <= (0, 0):
        # Fallback to first configured track marked default, or first entry
        for name, cfg in tracks.items():
            if isinstance(cfg, dict) and cfg.get("default"):
                return name, cfg
        first = next(iter(tracks))
        return first, tracks[first] if isinstance(tracks[first], dict) else {}

    return best_name, tracks[best_name]


def find_tailored_pdf(
    settings: Settings,
    company: str = "",
    role: str = "",
    snippet: str = "",
) -> Path | None:
    """Resolve tailored PDF from career-ops/data/pdf-index.tsv -> matching cv_track PDF -> RESUME_PATH."""
    pdf_index = settings.career_ops_dir / "data" / "pdf-index.tsv"
    if company and pdf_index.is_file():
        co_key = re.sub(r"[^a-z0-9]+", "", company.lower())
        if co_key:
            for cols in reversed(_safe_read_tsv(pdf_index)):
                joined = " ".join(cols).lower()
                if co_key in re.sub(r"[^a-z0-9]+", "", joined):
                    for col in cols:
                        if col.lower().endswith(".pdf"):
                            cand = (settings.career_ops_dir / col.strip()).resolve()
                            if cand.is_file():
                                return cand

    _, track_cfg = select_cv_track(settings, role=role, snippet=snippet)
    track_resume = str(track_cfg.get("resume_path") or "").strip() if track_cfg else ""
    if track_resume:
        p = Path(track_resume).expanduser()
        resolved = p if p.is_absolute() else (settings.bot_root / p).resolve()
        if resolved.is_file():
            return resolved

    if settings.resume_path and settings.resume_path.is_file():
        return settings.resume_path
    return None


def append_to_pipeline(settings: Settings, url: str, note: str = "") -> bool:
    """Append a job URL to career-ops/data/pipeline.md so you can evaluate it with career-ops."""
    if not url or not settings.career_ops_dir.is_dir():
        return False
    pipeline_path = settings.career_ops_dir / "data" / "pipeline.md"
    pipeline_path.parent.mkdir(parents=True, exist_ok=True)
    existing = pipeline_path.read_text(encoding="utf-8", errors="replace") if pipeline_path.is_file() else ""
    if url in existing:
        return False
    stamp = datetime.now().strftime("%Y-%m-%d")
    entry = f"\n- {url}"
    if note:
        entry += f" — {note}"
    entry += f" *(added by offcampus-bot {stamp})*\n"
    if not existing:
        existing = "# Pipeline Inbox\n"
    pipeline_path.write_text(existing.rstrip() + "\n" + entry.lstrip("\n"), encoding="utf-8")
    return True


def record_contact(
    settings: Settings,
    *,
    company: str,
    email: str,
    role: str = "",
    source: str = "offcampus-bot",
) -> bool:
    """Append an approved recruiter email to career-ops/data/contacts.tsv (deduped)."""
    if not email or not settings.career_ops_dir.is_dir():
        return False
    contacts_path = settings.career_ops_dir / "data" / "contacts.tsv"
    contacts_path.parent.mkdir(parents=True, exist_ok=True)
    if contacts_path.is_file():
        existing = contacts_path.read_text(encoding="utf-8", errors="replace").lower()
        if email.strip().lower() in existing:
            return False
    else:
        contacts_path.write_text("company\tname\trole\temail\tsource\tdate\n", encoding="utf-8")
    stamp = datetime.now().strftime("%Y-%m-%d")
    clean = lambda s: re.sub(r"[\t\r\n]+", " ", (s or "").strip())
    line = f"{clean(company)}\t\t{clean(role)}\t{clean(email).lower()}\t{clean(source)}\t{stamp}\n"
    with contacts_path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(line)
    return True


def read_career_ops_contacts(settings: Settings, limit: int = 50) -> list[dict[str, Any]]:
    """Read any recruiter emails already saved in career-ops/data/contacts.tsv."""
    path = settings.career_ops_dir / "data" / "contacts.tsv"
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            email = (row.get("email") or "").strip().lower()
            if not email or "@" not in email:
                continue
            out.append(
                {
                    "source": "career-ops-contacts",
                    "company": (row.get("company") or "").strip(),
                    "role": (row.get("role") or "").strip(),
                    "location": "",
                    "recipient_email": email,
                    "apply_url": "",
                    "snippet": f"Saved contact from career-ops ({row.get('name') or 'Hiring Team'})",
                }
            )
            if len(out) >= limit:
                break
    return out


def run_career_ops_scan(settings: Settings, timeout_sec: int = 120) -> tuple[bool, str]:
    """Trigger `node scan.mjs` inside career-ops/ if configured."""
    scan_script = settings.career_ops_dir / "scan.mjs"
    if not scan_script.is_file():
        return False, f"scan.mjs not found in {settings.career_ops_dir}"
    try:
        proc = subprocess.run(
            ["node", "scan.mjs"],
            cwd=str(settings.career_ops_dir),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, output[-1200:]
    except FileNotFoundError:
        return False, "node binary not found on PATH."
    except subprocess.TimeoutExpired:
        return False, f"career-ops scan timed out after {timeout_sec}s."
