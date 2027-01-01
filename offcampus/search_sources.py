"""Optional quota-limited discovery; no private account or direct portal scraping."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from .radar import canonical_url

DEFAULT_JOB_QUERIES = [
    "business analyst associate consultant strategy analyst entry level India",
    "product analyst associate product manager fresher India",
    "generative AI engineer machine learning engineer fresher India",
]
DEFAULT_HIDDEN_QUERIES = [
    'site:linkedin.com/posts/ hiring (fresher OR graduate OR "2027 batch") (analyst OR consultant) India',
    'site:linkedin.com/posts/ hiring (fresher OR graduate OR "2027 batch") ("AI engineer" OR "product analyst") India',
    'site:naukri.com/job-listings (business analyst OR AI engineer) fresher India',
    'site:in.indeed.com/viewjob (business analyst OR product analyst) fresher India',
]

def _get(endpoint, params, headers):
    req = urllib.request.Request(endpoint + "?" + urllib.parse.urlencode(params),
                                 headers={"Accept": "application/json", **headers})
    # Do not log request URLs, credentials or full remote errors.
    try:
        with urllib.request.urlopen(req, timeout=18) as r:
            body=r.read(8_000_001)
            if len(body)>8_000_000:
                raise ValueError("response too large")
            return json.loads(body)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}; check API access/credits") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise RuntimeError("network or response error") from None

def jsearch_query(query, key):
    data = _get("https://api.openwebninja.com/jsearch/search-v2",
                {"query":query,"country":"in","date_posted":"week","num_pages":1},
                {"x-api-key":key})
    if data.get("status") not in (None,"OK"):
        raise RuntimeError("JSearch returned a non-OK status")
    results = data.get("data", {})
    results = results.get("jobs", []) if isinstance(results,dict) else results
    if not isinstance(results,list): raise RuntimeError("unexpected JSearch response")
    leads=[]
    for j in results:
        url=str(j.get("job_apply_link") or "")
        if not canonical_url(url):continue
        loc=str(j.get("job_location") or ", ".join(str(x) for x in [j.get("job_city"),j.get("job_state"),j.get("job_country")] if x))
        if j.get("job_country")=="IN" and "india" not in loc.lower():loc+=", India"
        leads.append({"source":"jsearch", "company":str(j.get("employer_name") or ""),
                      "role":str(j.get("job_title") or ""), "location":loc,
                      "recipient_email":"", "apply_url":url,
                      "snippet":str(j.get("job_description") or "")[:12000]})
    return leads

def brave_query(query, key):
    data = _get("https://api.search.brave.com/res/v1/web/search",
                {"q":query,"country":"IN","search_lang":"en","freshness":"pw","count":10},
                {"X-Subscription-Token":key})
    result=[]
    for row in (data.get("web") or {}).get("results",[]):
        url=str(row.get("url") or "")
        if not canonical_url(url):continue
        p=urllib.parse.urlsplit(url)
        host=(p.hostname or "").lower()
        if (host=="linkedin.com" or host.endswith(".linkedin.com")) and ("/posts/" in p.path or "/feed/update/" in p.path):platform="linkedin"
        elif (host=="naukri.com" or host.endswith(".naukri.com")) and "job-listings" in p.path:platform="naukri"
        elif (host=="indeed.com" or host.endswith(".indeed.com")) and "viewjob" in p.path:platform="indeed"
        else:continue
        title=str(row.get("title") or "")
        desc=str(row.get("description") or "")
        result.append({"source":"search-"+platform, "company":"", "role":title[:200],
                       "location":"", "recipient_email":"", "apply_url":url,
                       "snippet":desc[:4000]})
    return result

def collect_search_leads(settings, db):
    leads, notes = [], []
    c = settings.sources or {}
    ttl_hours = float(c.get("search_cache_ttl_hours", 12))
    for name, key, queries, cap, mcap, fn in [
        ("JSearch", settings.jsearch_api_key, c.get("jsearch_queries", DEFAULT_JOB_QUERIES), int(c.get("jsearch_daily_limit", 3)), int(c.get("jsearch_monthly_limit", 150)), jsearch_query),
        ("Brave", settings.brave_search_api_key, c.get("hidden_queries", DEFAULT_HIDDEN_QUERIES), int(c.get("brave_daily_limit", 4)), int(c.get("brave_monthly_limit", 500)), brave_query),
    ]:
        if not key:
            notes.append(f"{name}: optional API key not configured (falling back to free ATS & public feeds)")
            continue
        for query in queries:
            cached, is_fresh = db.get_search_cache(name, query, ttl_hours=ttl_hours)
            if cached is not None and is_fresh:
                leads.extend(cached)
                notes.append(f"{name}: {len(cached)} cached results (0 quota used)")
                continue
            if not db.reserve_search(name, max(0, cap), monthly_limit=max(0, mcap)):
                if cached is not None:
                    leads.extend(cached)
                    notes.append(f"{name}: daily/monthly cap reached — reused {len(cached)} stale cached results")
                else:
                    notes.append(f"{name}: daily/monthly request cap reached (falling back to free ATS & public feeds)")
                break
            try:
                batch = fn(query, key)
                db.set_search_cache(name, query, batch)
                leads.extend(batch)
                notes.append(f"{name}: {len(batch)} indexed results (cached {ttl_hours:g}h)")
            except (RuntimeError, TypeError, AttributeError, ValueError):
                if cached is not None:
                    leads.extend(cached)
                    notes.append(f"{name}: request failed — reused {len(cached)} stale cached results")
                else:
                    notes.append(f"{name}: request/response failed (check provider access and credits; using free feeds)")
    return leads, notes
