"""Zero-dependency unit & smoke tests for offcampus-bot."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from offcampus.career_ops_bridge import append_to_pipeline, find_tailored_pdf, record_contact, select_cv_track
from offcampus.config import Settings
from offcampus.db import (
    STATUS_APPROVED,
    STATUS_DRY_RUN,
    STATUS_INFO_ONLY,
    STATUS_PENDING,
    STATUS_REJECTED,
    Database,
)
from offcampus.drafter import _scrub_phone_from_text, draft_email, draft_quick_pitch
from offcampus.email_extract import extract_emails, guess_company_and_role, is_valid_recruiter_email
from offcampus.mailer import send_approved_lead
from offcampus.pipeline import ingest_csv_file, ingest_pasted_text
from offcampus.sources import _is_india_eligible_location, matches_targeting
from offcampus.telegram_bot import build_lead_keyboard, format_lead_card, format_quick_fill_kit


class OffCampusBotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.settings = Settings(
            bot_root=self.tmp_dir,
            data_dir=self.tmp_dir / "data",
            db_path=self.tmp_dir / "data" / "test.db",
            career_ops_dir=self.tmp_dir / "mock-career-ops",
            dry_run=True,
            enrich_career_pages=False,
            candidate={
                "full_name": "Alex Dev",
                "email": "alex@example.net",
                "headline": "a final-year CS student",
                "skills": ["Python", "SQL", "FastAPI"],
                "github_url": "https://github.com/alexdev",
            },
        )
        self.settings.career_ops_dir.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.settings.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_email_extraction_and_filtering(self) -> None:
        sample = """
        We are hiring! Email us at hiring [at] startuphq [dot] io or careers@acme.in.
        Ignore noreply@linkedin.com, jobs@naukri.com, logo@2x.png, test@example.com,
        mailto:talent@coolco.dev, notifications@github.com
        """
        emails = extract_emails(sample)
        self.assertIn("hiring@startuphq.io", emails)
        self.assertIn("careers@acme.in", emails)
        self.assertIn("talent@coolco.dev", emails)
        self.assertNotIn("noreply@linkedin.com", emails)
        self.assertNotIn("jobs@naukri.com", emails)
        self.assertNotIn("test@example.com", emails)
        self.assertFalse(is_valid_recruiter_email("logo@2x.png"))
        self.assertFalse(is_valid_recruiter_email("hi@jobicy.com"))
        self.assertFalse(is_valid_recruiter_email("support@himalayas.app"))
        self.assertFalse(is_valid_recruiter_email("investorrelations@inmobi.com"))
        self.assertFalse(is_valid_recruiter_email("sales@stripe.com"))
        self.assertTrue(is_valid_recruiter_email("hr@rubrik.com"))

    def test_company_role_heuristic(self) -> None:
        text = "We are hiring a Backend Engineer Intern at Zephyr Labs. Mail hr@zephyrlabs.io"
        co, role = guess_company_and_role(text, email="hr@zephyrlabs.io")
        self.assertEqual(co, "Zephyr Labs")
        self.assertIn("Backend Engineer Intern", role)

    def test_linkedin_url_only_gives_safe_notice(self) -> None:
        summary = ingest_pasted_text(
            self.settings,
            self.db,
            "https://www.linkedin.com/posts/someone_hiring-12345",
            prefer_ai_draft=False,
        )
        self.assertEqual(summary.created_url_leads, 1)
        self.assertEqual(summary.created_email_leads, 0)
        self.assertTrue(any("login-gated" in n for n in summary.notes))

    def test_approval_gate_and_dry_run_send(self) -> None:
        summary = ingest_pasted_text(
            self.settings,
            self.db,
            "Role: Python Intern\nCompany: BrightByte\nApply: talent@brightbyte.io\nhttps://brightbyte.io/careers",
            prefer_ai_draft=False,
        )
        self.assertEqual(summary.created_email_leads, 1)
        lid = summary.lead_ids[0]

        # Dedup check: second paste must skip duplicate
        dup = ingest_pasted_text(
            self.settings,
            self.db,
            "Role: Python Intern\nCompany: BrightByte\nApply: talent@brightbyte.io",
            prefer_ai_draft=False,
        )
        self.assertEqual(dup.duplicates, 1)

        # Must refuse sending before approval
        ok, msg = send_approved_lead(self.settings, self.db, lid)
        self.assertFalse(ok)
        self.assertIn("Refusing to send", msg)

        # Rejecting also blocks sending
        self.db.set_status(lid, STATUS_REJECTED)
        ok, _ = send_approved_lead(self.settings, self.db, lid)
        self.assertFalse(ok)

        # Approve -> DRY_RUN simulation succeeds
        self.db.set_status(lid, STATUS_APPROVED)
        ok, msg = send_approved_lead(self.settings, self.db, lid)
        self.assertTrue(ok)
        self.assertIn("DRY_RUN", msg)
        lead = self.db.get_lead(lid)
        self.assertEqual(lead["status"], STATUS_DRY_RUN)

        # Telegram card & inline keyboard sanity (HTML escaping + buttons)
        card = format_lead_card(lead, self.settings)
        self.assertIn("BrightByte", card)
        self.assertIn("talent@brightbyte.io", card)
        kb = build_lead_keyboard(lead)
        callbacks = [btn.get("callback_data") for row in kb["inline_keyboard"] for btn in row]
        self.assertNotIn(f"approve:{lid}", callbacks)
        self.assertNotIn(f"reject:{lid}", callbacks)
        fresh_kb = build_lead_keyboard({**lead, "status": STATUS_PENDING})
        fresh_callbacks = [btn.get("callback_data") for row in fresh_kb["inline_keyboard"] for btn in row]
        self.assertIn(f"approve:{lid}", fresh_callbacks)

    def test_csv_import_and_career_ops_bridge(self) -> None:
        sample_csv = Path(__file__).resolve().parent / "sample_leads.csv"
        summary = ingest_csv_file(self.settings, self.db, sample_csv, prefer_ai_draft=False)
        self.assertGreaterEqual(summary.created_email_leads, 2)
        self.assertEqual(summary.created_url_leads, 1)

        leads = self.db.list_leads([STATUS_INFO_ONLY])
        self.assertEqual(len(leads), 1)
        url = leads[0]["apply_url"]
        self.assertTrue(append_to_pipeline(self.settings, url, "CloudGrid — Frontend Intern"))
        self.assertFalse(append_to_pipeline(self.settings, url, "duplicate"))

        self.assertTrue(record_contact(self.settings, company="Nova Stack", email="hiring@novastack.io", role="Backend"))
        self.assertFalse(record_contact(self.settings, company="Nova Stack", email="hiring@novastack.io", role="Backend"))

    def test_dual_cv_routing_and_title_filter(self) -> None:
        ai_pdf = self.tmp_dir / "ai.pdf"
        pm_pdf = self.tmp_dir / "pm.pdf"
        ai_pdf.write_bytes(b"%PDF-1.4 ai")
        pm_pdf.write_bytes(b"%PDF-1.4 pm")
        self.settings.cv_tracks = {
            "ai_eng": {
                "default": True,
                "resume_path": str(ai_pdf),
                "match_keywords": ["ai engineer", "llm", "machine learning"],
                "headline": "AI track",
                "skills": ["RAG", "LangGraph"],
            },
            "pm_ba": {
                "resume_path": str(pm_pdf),
                "match_keywords": ["product analyst", "apm", "growth"],
                "headline": "PM track",
                "skills": ["SQL", "GTM"],
            },
        }
        self.settings.targeting = {
            "keywords": ["ai engineer", "product analyst", "intern"],
            "exclude_keywords": ["senior", "accountant", "copywriter"],
            "match_description": False,
        }

        t_ai, _ = select_cv_track(self.settings, role="Junior AI Engineer")
        t_pm, _ = select_cv_track(self.settings, role="Product Analyst Intern")
        self.assertEqual(t_ai, "ai_eng")
        self.assertEqual(t_pm, "pm_ba")
        self.assertEqual(find_tailored_pdf(self.settings, role="LLM Engineer Intern"), ai_pdf)
        self.assertEqual(find_tailored_pdf(self.settings, role="Growth & Product Analyst"), pm_pdf)

        _, body_ai, prov_ai = draft_email(self.settings, {"company": "Acme Inc.", "role": "AI Engineer", "snippet": ""}, prefer_ai=False)
        self.assertEqual(prov_ai, "template:ai_eng")
        self.assertIn("Acme Inc", body_ai)
        self.assertNotIn("Inc..", body_ai)

        self.assertFalse(matches_targeting(self.settings, "Freelance Copywriter", "uses AI engineer software tools"))
        self.assertFalse(matches_targeting(self.settings, "Senior AI Engineer", "build LLM apps"))
        self.assertTrue(matches_targeting(self.settings, "Applied AI Engineer Intern", "LangGraph"))

        # India / location filtering checks
        self.settings.targeting["exclude_locations"] = ["germany", "berlin", "usa only"]
        self.assertFalse(matches_targeting(self.settings, "AI Engineer Intern", location="Berlin, Germany"))
        self.assertTrue(matches_targeting(self.settings, "AI Engineer Intern", location="Bengaluru, India"))
        self.assertTrue(_is_india_eligible_location("Worldwide"))
        self.assertTrue(_is_india_eligible_location("India / Remote"))
        self.assertFalse(_is_india_eligible_location("Germany"))

    def test_quick_fill_kit_and_button(self) -> None:
        lead = {
            "id": 99,
            "status": STATUS_INFO_ONLY,
            "company": "Bolna AI",
            "role": "AI Solutions Engineer",
            "recipient_email": "",
            "apply_url": "https://jobs.ashbyhq.com/bolna/test",
            "snippet": "Build voice AI agents",
        }
        kb = build_lead_keyboard(lead)
        callbacks = [btn.get("callback_data") for row in kb["inline_keyboard"] for btn in row]
        self.assertIn("kit:99", callbacks)
        self.assertIn("pipeline:99", callbacks)

        pitch, prov = draft_quick_pitch(self.settings, lead, prefer_ai=False)
        self.assertIn("Bolna AI", pitch)
        self.assertTrue(prov.startswith("template"))

        kit_html = format_quick_fill_kit(lead, self.settings, pitch, prov)
        self.assertIn("Quick-Fill Kit", kit_html)
        self.assertIn("<code>Alex Dev</code>", kit_html)
        self.assertIn("<code>alex@example.net</code>", kit_html)
        self.assertIn(pitch, kit_html)

        scrubbed = _scrub_phone_from_text("Phone: +91 9876543210\nBuilt RAG agent.", "+91 9876543210")
        self.assertNotIn("9876543210", scrubbed)
        self.assertIn("RAG agent", scrubbed)


if __name__ == "__main__":
    unittest.main()
