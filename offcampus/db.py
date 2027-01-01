"""SQLite storage for discovered job leads, drafts, Telegram approvals, and send audit logs."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from .radar import canonical_url
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Canonical lifecycle states
STATUS_PENDING = "PENDING"        # New lead waiting to be notified / approved in Telegram
STATUS_NOTIFIED = "NOTIFIED"      # Telegram approval card sent; waiting for user Accept/Reject
STATUS_APPROVED = "APPROVED"      # User pressed Approve in Telegram
STATUS_REJECTED = "REJECTED"      # User pressed Reject in Telegram
STATUS_SENT = "SENT"              # Email dispatched via SMTP (or simulated in DRY_RUN)
STATUS_DRY_RUN = "DRY_RUN"        # Approved while DRY_RUN=true (not actually sent over SMTP)
STATUS_FAILED = "FAILED"          # SMTP error after approval
STATUS_INFO_ONLY = "INFO_ONLY"    # Job URL found with no recruiter email (apply-link card)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    recipient_email TEXT NOT NULL DEFAULT '',
    apply_url TEXT NOT NULL DEFAULT '',
    snippet TEXT NOT NULL DEFAULT '',
    draft_subject TEXT NOT NULL DEFAULT '',
    draft_body TEXT NOT NULL DEFAULT '',
    attachment_path TEXT NOT NULL DEFAULT '',
    draft_provider TEXT NOT NULL DEFAULT 'template',
    status TEXT NOT NULL DEFAULT 'PENDING',
    telegram_message_id INTEGER,
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_email ON leads(recipient_email);

CREATE TABLE IF NOT EXISTS processed_imap (
    uid TEXT PRIMARY KEY,
    subject TEXT NOT NULL DEFAULT '',
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_quota (
    day TEXT NOT NULL, provider TEXT NOT NULL, requests INTEGER NOT NULL,
    PRIMARY KEY(day, provider)
);

CREATE TABLE IF NOT EXISTS search_cache (
    provider TEXT NOT NULL,
    query_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY(provider, query_key)
);

CREATE TABLE IF NOT EXISTS send_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id INTEGER NOT NULL,
    recipient_email TEXT NOT NULL,
    mode TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    FOREIGN KEY (lead_id) REFERENCES leads(id)
);
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def make_dedup_key(
    recipient_email: str = "",
    company: str = "",
    role: str = "",
    apply_url: str = "",
    snippet: str = "",
) -> str:
    email_n = _norm(recipient_email)
    company_n = re.sub(r"[^a-z0-9]+", "", _norm(company))
    role_n = re.sub(r"[^a-z0-9]+", "", _norm(role))
    url_n = canonical_url(apply_url)

    if email_n:
        base = f"email:{email_n}|co:{company_n}|role:{role_n}"
    elif url_n:
        base = f"url:{url_n}"
    else:
        base = f"txt:{company_n}|{role_n}|{_norm(snippet)[:160]}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA_SQL)
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(leads)")}
        for key, ddl in {"canonical_url": "TEXT NOT NULL DEFAULT ''", "fit_score": "INTEGER NOT NULL DEFAULT -1",
                         "fit_label": "TEXT NOT NULL DEFAULT ''", "fit_reasons": "TEXT NOT NULL DEFAULT ''",
                         "cv_track": "TEXT NOT NULL DEFAULT ''"}.items():
            if key not in cols:
                self._conn.execute(f"ALTER TABLE leads ADD COLUMN {key} {ddl}")
        for row in self._conn.execute("SELECT id,apply_url FROM leads WHERE canonical_url='' AND apply_url<>''").fetchall():
            self._conn.execute("UPDATE leads SET canonical_url=? WHERE id=?", (canonical_url(row["apply_url"]), row["id"]))
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_leads_canonical ON leads(canonical_url)")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def existing_lead(self, *, recipient_email="", company="", role="", apply_url="", snippet="") -> int | None:
        key=make_dedup_key(recipient_email,company,role,apply_url,snippet)
        canon=canonical_url(apply_url)
        row=self._conn.execute("SELECT id FROM leads WHERE dedup_key=? OR (canonical_url<>'' AND canonical_url=?) ORDER BY id LIMIT 1",(key,canon)).fetchone()
        return int(row["id"]) if row else None

    def reserve_search(self, provider: str, limit: int, monthly_limit: int | None = None) -> bool:
        now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        day = now_ist.date().isoformat()
        month_prefix = day[:7]
        with self._conn:
            if monthly_limit is not None:
                row = self._conn.execute(
                    "SELECT COALESCE(SUM(requests), 0) AS total FROM search_quota WHERE provider=? AND day LIKE ?",
                    (provider, f"{month_prefix}%"),
                ).fetchone()
                if int(row["total"]) >= max(0, monthly_limit):
                    return False
            self._conn.execute("INSERT OR IGNORE INTO search_quota VALUES(?,?,0)", (day, provider))
            return (
                self._conn.execute(
                    "UPDATE search_quota SET requests=requests+1 WHERE day=? AND provider=? AND requests<?",
                    (day, provider, max(0, limit)),
                ).rowcount
                == 1
            )

    def get_search_cache(self, provider: str, query: str, ttl_hours: float = 12.0) -> tuple[list[dict[str, Any]] | None, bool]:
        """Return (cached_leads, is_fresh). Stale cache can still serve as an offline/error fallback."""
        import json as _json
        qkey = hashlib.sha256(_norm(query).encode("utf-8")).hexdigest()[:24]
        row = self._conn.execute(
            "SELECT payload_json, fetched_at FROM search_cache WHERE provider=? AND query_key=?",
            (provider, qkey),
        ).fetchone()
        if not row:
            return None, False
        try:
            payload = _json.loads(row["payload_json"])
            if not isinstance(payload, list):
                return None, False
            fetched = datetime.fromisoformat(row["fetched_at"])
            if fetched.tzinfo is None:
                fetched = fetched.replace(tzinfo=timezone.utc)
            age_hours = (datetime.now(timezone.utc) - fetched).total_seconds() / 3600.0
            return payload, age_hours < max(0.0, ttl_hours)
        except (ValueError, TypeError):
            return None, False

    def set_search_cache(self, provider: str, query: str, results: list[dict[str, Any]]) -> None:
        import json as _json
        qkey = hashlib.sha256(_norm(query).encode("utf-8")).hexdigest()[:24]
        with self._conn:
            self._conn.execute(
                "INSERT INTO search_cache(provider, query_key, payload_json, fetched_at) VALUES(?,?,?,?) "
                "ON CONFLICT(provider, query_key) DO UPDATE SET payload_json=excluded.payload_json, fetched_at=excluded.fetched_at",
                (provider, qkey, _json.dumps(results, ensure_ascii=False), _utc_now()),
            )

    def upsert_lead(
        self,
        *,
        source: str,
        company: str = "",
        role: str = "",
        location: str = "",
        recipient_email: str = "",
        apply_url: str = "",
        snippet: str = "",
        draft_subject: str = "",
        draft_body: str = "",
        attachment_path: str = "",
        draft_provider: str = "template",
        status: str | None = None,
        fit_score: int = -1, fit_label: str = "", fit_reasons: str = "", cv_track: str = "",
    ) -> tuple[int | None, bool]:
        """Insert a lead if not already seen. Returns (lead_id, created)."""
        email_clean = recipient_email.strip().lower()
        dedup_key = make_dedup_key(email_clean, company, role, apply_url, snippet)
        existing = self.existing_lead(recipient_email=email_clean, company=company, role=role, apply_url=apply_url, snippet=snippet)
        if existing is not None:
            return existing, False

        if status is None:
            status = STATUS_PENDING if email_clean else STATUS_INFO_ONLY

        now = _utc_now()
        cur = self._conn.execute(
            """
            INSERT INTO leads (
                dedup_key, source, company, role, location, recipient_email,
                apply_url, snippet, draft_subject, draft_body, attachment_path,
                draft_provider, status, created_at, updated_at, canonical_url, fit_score, fit_label, fit_reasons, cv_track
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dedup_key,
                source.strip(),
                company.strip(),
                role.strip(),
                location.strip(),
                email_clean,
                apply_url.strip(),
                snippet.strip()[:4000],
                draft_subject.strip(),
                draft_body.strip(),
                attachment_path.strip(),
                draft_provider.strip(),
                status,
                now,
                now,
                canonical_url(apply_url), fit_score, fit_label, fit_reasons, cv_track,
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid), True

    def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        return dict(row) if row else None

    def list_leads(self, statuses: list[str] | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            rows = self._conn.execute(
                f"SELECT * FROM leads WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
                (*statuses, limit),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def get_unnotified_leads(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM leads
            WHERE status IN (?, ?) AND telegram_message_id IS NULL
            ORDER BY fit_score DESC, id ASC LIMIT ?
            """,
            (STATUS_PENDING, STATUS_INFO_ONLY, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_notified(self, lead_id: int, telegram_message_id: int) -> None:
        row = self.get_lead(lead_id)
        if not row:
            return
        new_status = STATUS_NOTIFIED if row["status"] == STATUS_PENDING else row["status"]
        self._conn.execute(
            "UPDATE leads SET status = ?, telegram_message_id = ?, updated_at = ? WHERE id = ?",
            (new_status, telegram_message_id, _utc_now(), lead_id),
        )
        self._conn.commit()

    def top_leads(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM leads WHERE status IN (?,?,?) ORDER BY fit_score DESC, id DESC LIMIT ?",
            (STATUS_PENDING, STATUS_NOTIFIED, STATUS_INFO_ONLY, limit)).fetchall()
        return [dict(r) for r in rows]

    def approve_pending(self, lead_id: int) -> bool:
        """Reject stale or duplicate approval actions; never revive terminal states."""
        with self._conn:
            return self._conn.execute(
                "UPDATE leads SET status=?,approved_at=?,updated_at=? WHERE id=? AND recipient_email<>'' AND status IN (?,?)",
                (STATUS_APPROVED,_utc_now(),_utc_now(),lead_id,STATUS_PENDING,STATUS_NOTIFIED)).rowcount == 1

    def claim_send(self, lead_id: int) -> bool:
        """Atomic send claim prevents two processes sending the same approved lead."""
        with self._conn:
            return self._conn.execute(
                "UPDATE leads SET status='SENDING',updated_at=? WHERE id=? AND status=?",
                (_utc_now(),lead_id,STATUS_APPROVED)).rowcount==1

    def reject_pending(self, lead_id: int) -> bool:
        with self._conn:
            return self._conn.execute(
                "UPDATE leads SET status=?,updated_at=? WHERE id=? AND status IN (?,?,?)",
                (STATUS_REJECTED,_utc_now(),lead_id,STATUS_PENDING,STATUS_NOTIFIED,STATUS_INFO_ONLY)).rowcount==1

    def update_draft(
        self, lead_id: int, subject: str, body: str, provider: str = "template"
    ) -> None:
        self._conn.execute(
            "UPDATE leads SET draft_subject = ?, draft_body = ?, draft_provider = ?, updated_at = ? WHERE id = ?",
            (subject.strip(), body.strip(), provider, _utc_now(), lead_id),
        )
        self._conn.commit()

    def set_status(self, lead_id: int, status: str, error_message: str = "") -> None:
        now = _utc_now()
        approved_clause = ", approved_at = ?" if status == STATUS_APPROVED else ""
        sent_clause = ", sent_at = ?" if status in {STATUS_SENT, STATUS_DRY_RUN} else ""
        params: list[Any] = [status, error_message.strip(), now]
        if approved_clause:
            params.append(now)
        if sent_clause:
            params.append(now)
        params.append(lead_id)
        self._conn.execute(
            f"UPDATE leads SET status = ?, error_message = ?, updated_at = ?{approved_clause}{sent_clause} WHERE id = ?",
            params,
        )
        self._conn.commit()

    def record_send(self, lead_id: int, recipient_email: str, mode: str) -> None:
        self._conn.execute(
            "INSERT INTO send_log (lead_id, recipient_email, mode, sent_at) VALUES (?, ?, ?, ?)",
            (lead_id, recipient_email.strip().lower(), mode, _utc_now()),
        )
        self._conn.commit()

    def count_sent_today(self, include_dry_run: bool = False) -> int:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if include_dry_run:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE sent_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE sent_at LIKE ? AND mode = 'smtp'",
                (f"{today_prefix}%",),
            ).fetchone()
        return int(row["c"]) if row else 0

    def recently_sent_to(self, recipient_email: str, cooldown_days: int) -> bool:
        if not recipient_email or cooldown_days <= 0:
            return False
        cutoff = (datetime.now(timezone.utc) - timedelta(days=cooldown_days)).isoformat(
            timespec="seconds"
        )
        row = self._conn.execute(
            """
            SELECT 1 FROM send_log
            WHERE recipient_email = ? AND mode = 'smtp' AND sent_at >= ?
            LIMIT 1
            """,
            (recipient_email.strip().lower(), cutoff),
        ).fetchone()
        return row is not None

    def is_imap_processed(self, uid: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM processed_imap WHERE uid = ?", (uid,)
        ).fetchone()
        return row is not None

    def mark_imap_processed(self, uid: str, subject: str = "") -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO processed_imap (uid, subject, processed_at) VALUES (?, ?, ?)",
            (uid, subject[:300], _utc_now()),
        )
        self._conn.commit()

    def stats(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS c FROM leads GROUP BY status"
        ).fetchall()
        out = {r["status"]: int(r["c"]) for r in rows}
        out["TOTAL"] = sum(out.values())
        out["SENT_TODAY"] = self.count_sent_today(include_dry_run=False)
        return out
