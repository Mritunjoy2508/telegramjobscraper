"""End-to-end Playwright + unit tests for apply_assist.py against the local sample HTML form."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BOT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(BOT_ROOT))

import apply_assist  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


class ApplyAssistTests(unittest.TestCase):
    def test_pii_scrubbing_removes_phone_and_address(self) -> None:
        profile = {
            "phone": "+91 98765 43210",
            "address": "42 Park Street, Salt Lake, Kolkata 700091",
        }
        raw_cv = (
            "# Test Candidate\n"
            "- **Email:** test@example.net\n"
            "- **Phone:** +91 98765 43210\n"
            "- **Address:** 42 Park Street, Salt Lake, Kolkata 700091\n"
            "Alternative call: 98765-43210 or 9876543210\n"
            "Also lived at 42 Park Street near metro.\n"
            "Built RAG agent with LangGraph and Qdrant.\n"
        )
        scrubbed = apply_assist.scrub_pii_for_llm(raw_cv, profile)
        self.assertNotIn("98765", scrubbed)
        self.assertNotIn("43210", scrubbed)
        self.assertNotIn("42 Park Street", scrubbed)
        self.assertNotIn("700091", scrubbed)
        self.assertIn("LangGraph", scrubbed)
        self.assertIn("Qdrant", scrubbed)

    def test_local_sample_html_and_iframe(self) -> None:
        sample_html = (BOT_ROOT / "tests" / "sample_application.html").resolve()
        self.assertTrue(sample_html.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            fake_pdf = Path(tmp) / "Resume_Test.pdf"
            fake_pdf.write_bytes(b"%PDF-1.4\n%test\n")

            profile = {
                "full_name": "Alex Candidate",
                "first_name": "Alex",
                "last_name": "Candidate",
                "email": "alex@example.net",
                "phone": "+91 9999999999",
                "address": "Hostel Room 123, Example City 700001",
                "links": {
                    "linkedin": "https://www.linkedin.com/in/alex-candidate/",
                    "github": "https://github.com/alex-candidate",
                    "portfolio": "",
                },
                "education": {
                    "school": "Example Institute of Technology",
                    "degree": "B.Tech. (Hons.)",
                    "grad_year": "2027",
                    "cgpa": "8.50",
                },
                "resumes": {
                    "default": str(fake_pdf),
                    "cv_md": str(BOT_ROOT.parent / "career-ops" / "cv.md"),
                },
            }

            captured_prompts: list[str] = []

            def fake_gemini(question, scrubbed_resume, prof, api_key, model="gemini-2.5-flash"):
                captured_prompts.append(scrubbed_resume)
                # Strict assertion: phone number and address NEVER enter Gemini
                self.assertNotIn("9999999999", scrubbed_resume)
                self.assertNotIn("Hostel Room 123", scrubbed_resume)
                self.assertNotIn("700001", scrubbed_resume)
                return "I built ResearchPilot with LangGraph and Qdrant and LLM Cost Autopilot cutting inference cost by ~60%."

            with mock.patch.object(apply_assist, "draft_open_answer_gemini", side_effect=fake_gemini):
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context()
                    page = context.new_page()
                    page.goto(sample_html.as_uri(), wait_until="domcontentloaded")

                    # Confirm newest-tab logic works when a second tab is opened
                    newest = context.new_page()
                    newest.goto(sample_html.as_uri(), wait_until="domcontentloaded")
                    open_pages = [p for p in context.pages if not p.is_closed()]
                    target = open_pages[-1]
                    self.assertIs(target, newest)

                    report = apply_assist.process_page_frames(
                        target,
                        profile,
                        fake_pdf,
                        use_ai=True,
                        api_key="dummy-test-key",
                    )

                    # Verify rule-based main form fills
                    self.assertEqual(target.locator("#first_name").input_value(), "Alex")
                    self.assertEqual(target.locator("#last_name").input_value(), "Candidate")
                    self.assertEqual(target.locator("#email").input_value(), "alex@example.net")
                    self.assertEqual(target.locator("#phone").input_value(), "+91 9999999999")
                    self.assertEqual(target.locator("#linkedin").input_value(), "https://www.linkedin.com/in/alex-candidate/")
                    self.assertEqual(target.locator("#github").input_value(), "https://github.com/alex-candidate")
                    uploaded = target.evaluate("() => document.getElementById('resume').files[0]?.name || ''")
                    self.assertEqual(uploaded, "Resume_Test.pdf")

                    # Verify iframe fields were inspected and filled!
                    iframe = target.frame_locator("#embedded-ats")
                    self.assertEqual(iframe.locator("#iframe_school").input_value(), "Example Institute of Technology")
                    self.assertEqual(iframe.locator("#iframe_grad").input_value(), "2027")
                    self.assertEqual(iframe.locator("#iframe_portfolio").input_value(), "")  # blank in profile
                    self.assertFalse(iframe.locator("#iframe_agree").is_checked())

                    # Verify open question was AI-drafted
                    self.assertIn("ResearchPilot", target.locator("#why_role").input_value())
                    self.assertEqual(len(captured_prompts), 1)

                    # Verify skipped sensitive/checkbox/radio/CAPTCHA fields stayed EMPTY/UNCHECKED
                    self.assertEqual(target.locator("#salary").input_value(), "")
                    self.assertEqual(target.locator("#visa").input_value(), "")
                    self.assertEqual(target.locator("#captcha").input_value(), "")
                    self.assertFalse(target.locator("#relocate").is_checked())
                    self.assertEqual(target.locator("input[name='gender']:checked").count(), 0)

                    # Verify Submit was NEVER clicked!
                    submitted = target.evaluate("() => Boolean(window.__FORM_SUBMITTED)")
                    self.assertFalse(submitted)
                    self.assertEqual(report.frame_count, 2)
                    self.assertGreaterEqual(len(report.filled), 9)
                    self.assertEqual(len(report.ai_drafted), 1)
                    self.assertGreaterEqual(len(report.skipped), 6)

                    # Also verify CLI print_report runs cleanly
                    apply_assist.print_report(report, fake_pdf)
                    browser.close()

    def test_profile_yaml_gitignored(self) -> None:
        gitignore = (BOT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("profile.yaml", [line.strip() for line in gitignore])


if __name__ == "__main__":
    unittest.main()
