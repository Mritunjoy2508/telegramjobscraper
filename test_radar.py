"""Regression tests for rank, search sources, schema migration and approval safety."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from offcampus.config import Settings
from offcampus.db import Database, STATUS_PENDING, STATUS_DRY_RUN
from offcampus.radar import rate_lead, canonical_url
from offcampus.pipeline import ingest_leads
from offcampus.sources import fetch_indian_ats_leads
from offcampus.search_sources import collect_search_leads, jsearch_query, brave_query
from offcampus.mailer import send_approved_lead

class RadarTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        root=Path(self.tmp.name)
        self.settings=Settings(bot_root=root,data_dir=root,db_path=root/'test.db',career_ops_dir=root/'nonexistent',
                               targeting={"keywords":["business analyst","AI engineer"],"experience_years":0,"minimum_fit_score":50},
                               candidate={"skills":["Python","SQL","Excel"]},enrich_career_pages=False)
        self.db=Database(self.settings.db_path)
    def tearDown(self):
        self.db.close();self.tmp.cleanup()
    def lead(self, **changes):
        return {"role":"Business Analyst","company":"Example","location":"India","snippet":"Fresh graduates welcome. Excel and SQL.",
                "apply_url":"https://example.org/jobs/AbC?utm_source=test","source":"manual","recipient_email":"",**changes}
    def test_exp(self):
        self.assertGreaterEqual(rate_lead(self.settings,self.lead())["fit_score"],50)
        for text in ["3+ years of experience","2 to 6 years of hands-on ML engineering experience","Minimum 3-4 years of Business Analyst, with stock broking experience"]:
            self.assertLess(rate_lead(self.settings,self.lead(snippet=text))["fit_score"],50)
        self.assertLess(rate_lead(self.settings,self.lead(role="Accountant"))["fit_score"],50)
    def test_canonical_and_skip_draft(self):
        self.assertEqual(canonical_url("https://example.org/AbC?id=3&utm_source=x"),"https://example.org/AbC?id=3")
        item=self.lead(recipient_email="hiring@example.org")
        with patch("offcampus.pipeline.draft_email",return_value=("Subject","Body","template")) as draft:
            self.assertEqual(ingest_leads(self.settings,self.db,[item]).created_email_leads,1)
            self.assertEqual(ingest_leads(self.settings,self.db,[self.lead(apply_url="https://example.org/jobs/AbC?utm_source=other")]).duplicates,1)
            self.assertEqual(draft.call_count,1)
    def test_quota(self):
        self.assertTrue(self.db.reserve_search("test",1))
        self.assertFalse(self.db.reserve_search("test",1))
        self.assertTrue(self.db.reserve_search("monthly_test", 10, monthly_limit=1))
        self.assertFalse(self.db.reserve_search("monthly_test", 10, monthly_limit=1))
    def test_ats_rank_before_cap(self):
        self.settings.sources={"ats_boards":[{"provider":"greenhouse","slug":"x","name":"Example"}]}
        fixture={"jobs":[{"title":"Business Analyst","location":{"name":"India"},"content":"3 years of experience","absolute_url":"https://example.org/1"},
                         {"title":"Business Analyst","location":{"name":"India"},"content":"Fresh graduates accepted. SQL Excel","absolute_url":"https://example.org/2"}]}
        notes=[]
        with patch("offcampus.sources._fetch_json",return_value=fixture):
            rows=fetch_indian_ats_leads(self.settings,per_board_limit=1,notes=notes)
        self.assertTrue(rows[0]["apply_url"].endswith("/2"));self.assertEqual(rows[0]["recipient_email"],"");self.assertTrue(notes)
    def test_optional_sources_no_email_and_quota(self):
        with patch("offcampus.search_sources._get",return_value={"status":"OK","data":{"jobs":[{"job_title":"AI engineer","job_location":"India","job_apply_link":"https://example.org/job","job_description":"contact careers@example.org"}]}}):
            j=jsearch_query("AI engineer","key")[0]
        self.assertEqual(j["recipient_email"],"")
        with patch("offcampus.search_sources._get",return_value={"web":{"results":[{"title":"Hiring AI engineer","url":"https://www.linkedin.com/posts/hi","description":"Hiring"},{"title":"Other","url":"https://spam.invalid/x"}]}}):
            rows=brave_query("AI engineer","key")
        self.assertEqual(len(rows),1); self.assertEqual(rows[0]["source"],"search-linkedin");self.assertEqual(rows[0]["recipient_email"],"")
        self.settings.brave_search_api_key="key";self.settings.sources={"brave_daily_limit":1,"hidden_queries":["a","b"]}
        with patch("offcampus.search_sources.brave_query",return_value=rows) as q:
            collect_search_leads(self.settings,self.db);collect_search_leads(self.settings,self.db)
            self.assertEqual(q.call_count,1)
    def test_stale_approval_and_dry_run(self):
        lid,_=self.db.upsert_lead(source="test",company="Example",role="Analyst",recipient_email="hiring@realfirm.dev",draft_subject="Subject",draft_body="Body",status=STATUS_PENDING)
        self.assertTrue(self.db.approve_pending(lid))
        self.assertFalse(self.db.approve_pending(lid))
        self.assertTrue(send_approved_lead(self.settings,self.db,lid)[0])
        self.assertEqual(self.db.get_lead(lid)["status"],STATUS_DRY_RUN)
        self.assertFalse(self.db.reject_pending(lid))
        self.assertFalse(self.db.approve_pending(lid))
        self.assertFalse(send_approved_lead(self.settings,self.db,lid)[0])
    def test_schema_migration(self):
        import sqlite3
        old=Path(self.tmp.name)/"old.db"
        from offcampus.db import SCHEMA_SQL
        conn=sqlite3.connect(old);conn.executescript(SCHEMA_SQL);conn.execute("INSERT INTO leads(dedup_key,source,apply_url,created_at,updated_at) VALUES(?,?,?,?,?)",("old","old","https://example.org/Old?utm_source=old","2026","2026"));conn.commit();conn.close()
        db=Database(old)
        try:
            self.assertEqual(db.existing_lead(apply_url="https://example.org/Old?utm_medium=other"),1)
            self.assertEqual(db.get_lead(1)["fit_score"],-1)
        finally:db.close()

    def test_search_cache_and_fallback(self):
        sample = [{"source": "jsearch", "company": "TestCo", "role": "Business Analyst",
                   "location": "India", "recipient_email": "", "apply_url": "https://testco.example/job/1",
                   "snippet": "Fresh graduate SQL Excel"}]
        self.settings.jsearch_api_key = "dummy"
        self.settings.sources = {"jsearch_daily_limit": 1, "search_cache_ttl_hours": 12, "jsearch_queries": ["BA India"]}
        # First call hits API & caches; second call reuses cache with 0 quota consumed
        with patch("offcampus.search_sources.jsearch_query", return_value=sample) as jq:
            leads1, _ = collect_search_leads(self.settings, self.db)
            leads2, notes2 = collect_search_leads(self.settings, self.db)
            self.assertEqual(jq.call_count, 1)
            self.assertEqual(len(leads1), 1)
            self.assertEqual(len(leads2), 1)
            self.assertTrue(any("cached" in n and "0 quota" in n for n in notes2))
        # Simulate stale cache + failing API -> safely falls back to stale cache
        self.db._conn.execute("UPDATE search_cache SET fetched_at='2020-01-01T00:00:00+00:00'")
        self.db._conn.commit()
        with patch("offcampus.search_sources.jsearch_query", side_effect=RuntimeError("HTTP 429")):
            leads3, notes3 = collect_search_leads(self.settings, self.db)
            self.assertEqual(len(leads3), 1)
            self.assertTrue(any("reused" in n or "daily cap" in n for n in notes3))

if __name__=="__main__":unittest.main()
