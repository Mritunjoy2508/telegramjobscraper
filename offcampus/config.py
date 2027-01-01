"""Configuration loader for .env and config.json (zero external dependencies)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

BOT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = BOT_ROOT.parent


def _parse_bool(value: str | bool | None, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | int | None, default: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except ValueError:
        return default


def load_dotenv(env_path: Path) -> None:
    """Minimal .env loader that does not overwrite already-exported env vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
            val = val[1:-1]
        os.environ.setdefault(key, val)


def _resolve_path(raw: str | None, base: Path) -> Path | None:
    if not raw or not raw.strip():
        return None
    p = Path(raw.strip()).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


@dataclass
class Settings:
    # Paths
    bot_root: Path = BOT_ROOT
    data_dir: Path = field(default_factory=lambda: BOT_ROOT / "data")
    db_path: Path = field(default_factory=lambda: BOT_ROOT / "data" / "offcampus.db")
    career_ops_dir: Path = field(default_factory=lambda: WORKSPACE_ROOT / "career-ops")
    resume_path: Path | None = None

    # Safety
    dry_run: bool = True
    max_emails_per_day: int = 15
    recipient_cooldown_days: int = 30
    enrich_career_pages: bool = True

    # Telegram
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Gmail SMTP
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_use_ssl: bool = True
    smtp_user: str = ""
    smtp_password: str = ""
    from_name: str = ""
    from_email: str = ""

    # IMAP (job alert emails)
    imap_enabled: bool = False
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    imap_user: str = ""
    imap_password: str = ""
    imap_folder: str = "INBOX"
    imap_lookback_days: int = 7
    imap_max_messages: int = 40
    imap_sender_filters: list[str] = field(
        default_factory=lambda: [
            "linkedin.com",
            "naukri.com",
            "internshala.com",
            "wellfound.com",
            "indeed.com",
            "glassdoor.com",
            "google.com",
            "cutshort.io",
            "instahyre.com",
            "foundit.in",
            "unstop.com",
            "hirect.in",
        ]
    )

    # Optional recruiter email enrichment (Hunter.io free tier)
    hunter_api_key: str = ""

    # Optional search APIs (keys never stored in the database)
    jsearch_api_key: str = ""
    brave_search_api_key: str = ""

    # Gemini AI
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    # Candidate profile & targeting
    candidate: dict[str, Any] = field(default_factory=dict)
    cv_tracks: dict[str, Any] = field(default_factory=dict)
    targeting: dict[str, Any] = field(default_factory=dict)
    email_template: dict[str, Any] = field(default_factory=dict)
    sources: dict[str, Any] = field(default_factory=dict)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def smtp_configured(self) -> bool:
        return bool(self.smtp_user and self.smtp_password)

    @property
    def imap_configured(self) -> bool:
        return bool(self.imap_enabled and self.imap_user and self.imap_password)

    @property
    def effective_from_email(self) -> str:
        return self.from_email or self.smtp_user or str(self.candidate.get("email", ""))

    @property
    def effective_from_name(self) -> str:
        return self.from_name or str(self.candidate.get("full_name", "")).strip()


def load_settings(bot_root: Path | None = None) -> Settings:
    root = (bot_root or BOT_ROOT).resolve()
    load_dotenv(root / ".env")

    # Optionally reuse GEMINI_API_KEY from career-ops/.env if unset
    career_ops_env = WORKSPACE_ROOT / "career-ops" / ".env"
    if not os.environ.get("GEMINI_API_KEY") and career_ops_env.is_file():
        load_dotenv(career_ops_env)

    config_path = root / "config.json"
    if not config_path.is_file():
        config_path = root / "config.example.json"
    raw_cfg: dict[str, Any] = {}
    if config_path.is_file():
        raw_cfg = json.loads(config_path.read_text(encoding="utf-8"))

    career_ops_dir = _resolve_path(
        os.environ.get("CAREER_OPS_DIR") or raw_cfg.get("career_ops_dir"), root
    ) or (WORKSPACE_ROOT / "career-ops")

    resume_raw = os.environ.get("RESUME_PATH") or raw_cfg.get("candidate", {}).get("resume_path")
    resume_path = _resolve_path(resume_raw, root)

    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = _resolve_path(os.environ.get("OFFCAMPUS_DB_PATH"), root) or (data_dir / "offcampus.db")

    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip()
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_password = os.environ.get("SMTP_APP_PASSWORD", os.environ.get("SMTP_PASSWORD", "")).strip()
    if "gmail.com" in smtp_host.lower():
        smtp_password = smtp_password.replace(" ", "")
    imap_host = os.environ.get("IMAP_HOST", "imap.gmail.com").strip()
    imap_user = os.environ.get("IMAP_USER", "").strip() or smtp_user
    imap_password = (
        os.environ.get("IMAP_APP_PASSWORD", os.environ.get("IMAP_PASSWORD", "")).strip()
        or smtp_password
    )
    if "gmail.com" in imap_host.lower():
        imap_password = imap_password.replace(" ", "")

    imap_cfg = raw_cfg.get("imap", {}) if isinstance(raw_cfg.get("imap"), dict) else {}
    sender_filters = imap_cfg.get("sender_filters") or Settings().imap_sender_filters

    return Settings(
        bot_root=root,
        data_dir=data_dir,
        db_path=db_path,
        career_ops_dir=career_ops_dir,
        resume_path=resume_path,
        dry_run=_parse_bool(os.environ.get("DRY_RUN"), default=True),
        max_emails_per_day=_parse_int(os.environ.get("MAX_EMAILS_PER_DAY"), default=15),
        recipient_cooldown_days=_parse_int(os.environ.get("RECIPIENT_COOLDOWN_DAYS"), default=30),
        enrich_career_pages=_parse_bool(os.environ.get("ENRICH_CAREER_PAGES"), default=True),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        smtp_host=smtp_host,
        smtp_port=_parse_int(os.environ.get("SMTP_PORT"), default=465),
        smtp_use_ssl=_parse_bool(os.environ.get("SMTP_USE_SSL"), default=True),
        smtp_user=smtp_user,
        smtp_password=smtp_password,
        from_name=os.environ.get("FROM_NAME", "").strip(),
        from_email=os.environ.get("FROM_EMAIL", "").strip(),
        imap_enabled=_parse_bool(os.environ.get("IMAP_ENABLED"), default=False),
        imap_host=imap_host,
        imap_port=_parse_int(os.environ.get("IMAP_PORT"), default=993),
        imap_user=imap_user,
        imap_password=imap_password,
        imap_folder=os.environ.get("IMAP_FOLDER", "INBOX").strip(),
        imap_lookback_days=_parse_int(os.environ.get("IMAP_LOOKBACK_DAYS"), default=7),
        imap_max_messages=_parse_int(os.environ.get("IMAP_MAX_MESSAGES"), default=40),
        imap_sender_filters=[str(s).lower().strip() for s in sender_filters if str(s).strip()],
        hunter_api_key=os.environ.get("HUNTER_API_KEY", "").strip(),
        jsearch_api_key=os.environ.get("JSEARCH_API_KEY", "").strip(),
        brave_search_api_key=os.environ.get("BRAVE_SEARCH_API_KEY", "").strip(),
        gemini_api_key=os.environ.get("GEMINI_API_KEY", "").strip(),
        gemini_model=os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip(),
        candidate=raw_cfg.get("candidate", {}) or {},
        cv_tracks=raw_cfg.get("cv_tracks", {}) or {},
        targeting=raw_cfg.get("targeting", {}) or {},
        email_template=raw_cfg.get("email_template", {}) or {},
        sources=raw_cfg.get("sources", {}) or {},
    )
