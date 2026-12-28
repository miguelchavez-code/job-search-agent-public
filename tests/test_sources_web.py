"""Career site (browser) source, SmartRecruiters source, and the first-seen baseline for undated sites."""
import json
import threading
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent import http, pipeline, validate
from agent.config import load
from agent.db import DB
from agent.models import Posting
from agent.sources import smartrecruiters, web


class Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload, text

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def test_job_links_ids_and_query_handling():
    anchors = [("/about/careers/applications/jobs/results/123-solutions-architect?q=x", "Solutions Architect"),
               ("/about/careers/applications/jobs/results/123-solutions-architect?page=2", "dup"),
               ("https://www.kpmguscareers.com/jobdetail/?jobId=555", "Director"),
               ("/privacy", "Privacy")]
    g = web.job_links(anchors[:2] + anchors[3:], r"/jobs/results/(?P<id>\d+)-", "https://www.google.com/x")
    assert list(g) == ["123"]
    assert g["123"][0] == "https://www.google.com/about/careers/applications/jobs/results/123-solutions-architect"
    k = web.job_links(anchors[2:3], r"kpmguscareers\.com/jobdetail/\?jobId=(?P<id>\d+)", "https://www.kpmguscareers.com/")
    assert k["555"][0].endswith("?jobId=555")


def test_parse_job_page_prefers_json_ld():
    ld = json.dumps({"@context": "https://schema.org", "@type": "JobPosting", "title": "Principal Solutions Architect",
                     "datePosted": "2026-10-10", "description": "<p>Telecom BSS</p>", "identifier": {"value": "R9"},
                     "jobLocation": {"address": {"addressLocality": "Philadelphia", "addressRegion": "PA",
                                                 "addressCountry": "US"}},
                     "baseSalary": {"value": {"minValue": 170000, "maxValue": 220000, "unitText": "YEAR"}}})
    p = web.parse_job_page({"name": "Acme"}, "9", "https://acme.com/job/9", [ld], "body", "h1")
    assert (p.title, p.location, p.requisition_id) == ("Principal Solutions Architect", "Philadelphia, PA, US", "R9")
    assert p.first_published.date().isoformat() == "2026-10-10"
    assert (p.pay_min, p.pay_max) == (170000, 220000)


def test_parse_job_page_label_fallback():
    body = "AWS Solution Architect\nLocation: New York, NY, US\nPosted on: Oct 6, 2026\nPay $165,000 - $200,000\nApply now"
    p = web.parse_job_page({"name": "Capgemini"}, "1", "https://x/job/1", [], body, "AWS Solution Architect")
    assert p.location == "New York, NY, US"
    assert p.first_published.date().isoformat() == "2026-10-06"
    assert p.extra["date_source"] == "page"
    undated = web.parse_job_page({"name": "Google"}, "2", "https://x/2", [], "Solutions Architect\nApply", "Solutions Architect")
    assert undated.first_published is None


SEARCH = """<html><body><a href="/job/101/principal-solutions-architect">Principal Solutions Architect</a>
<a href="/job/102/software-engineer">Software Engineer</a><a href="/about">About</a></body></html>"""
JOB = """<html><head><script type="application/ld+json">{ld}</script></head><body><h1>Principal Solutions Architect</h1>
<p>Location: Philadelphia, PA</p><p>Design BSS billing solutions.</p><button>Apply now</button></body></html>"""


@pytest.fixture
def site(tmp_path):
    ld = json.dumps({"@type": "JobPosting", "title": "Principal Solutions Architect",
                     "datePosted": (datetime.now(timezone.utc) - timedelta(days=3)).date().isoformat()})
    (tmp_path / "search.html").write_text(SEARCH)
    (tmp_path / "job" / "101").mkdir(parents=True)
    (tmp_path / "job" / "101" / "principal-solutions-architect").write_text(JOB.format(ld=ld))
    (tmp_path / "job" / "102").mkdir()
    (tmp_path / "job" / "102" / "software-engineer").write_text("<h1>Software Engineer</h1>")

    class H(SimpleHTTPRequestHandler):
        def guess_type(self, path):
            return "text/html"

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(H, directory=str(tmp_path)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_web_source_with_real_browser(env, site):
    cfg = load()
    company = {"name": "Acme", "type": "web", "search_url": site + "/search.html?q={q}",
               "job_link": r"/job/(?P<id>\d+)/", "search": ["solutions architect"]}
    posts = web.list_postings(company, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
    assert [p.ats_job_id for p in posts] == ["101"]
    p = posts[0]
    assert p.location == "Philadelphia, PA" and p.first_published is not None
    ok, method, ev = web.check_open(p)
    assert ok, ev


def test_smartrecruiters(env, monkeypatch):
    cfg = load()
    detail = {"id": "744000155", "name": "Principal Solution Consultant", "releasedDate": "2026-10-12T10:00:00.000Z",
              "location": {"city": "Philadelphia", "region": "PA", "country": "us", "remote": False},
              "postingUrl": "https://jobs.smartrecruiters.com/ServiceNow/744000155",
              "jobAd": {"sections": {"jobDescription": {"text": "<p>Telecom OSS. $180,000 - $250,000</p>"}}}}

    def fake_get(url, **kw):
        if url.endswith("/postings"):
            return Resp(200, {"totalFound": 2, "content": [{"id": "744000155", "name": detail["name"]},
                                                         {"id": "744000999", "name": "Sales Development Rep"}]})
        if url.endswith("/744000155"):
            return Resp(200, detail)
        return Resp(404)

    monkeypatch.setattr(http, "get", fake_get)
    company = {"name": "ServiceNow", "company_id": "ServiceNow", "search": ["solution"]}
    cfg.raw["search"]["target_titles"].append("solution consultant")
    posts = smartrecruiters.list_postings(company, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
    assert len(posts) == 1
    p = posts[0]
    assert (p.location, p.pay_min) == ("Philadelphia, PA, United States", 180000)
    assert smartrecruiters.check_open(p)[0]
    p.ats_job_id = "1"
    assert not smartrecruiters.check_open(p)[0]


def test_undated_site_baseline_then_first_seen(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    jobs = [Posting(company="Google", ats_type="web", ats_job_id="1", title="Principal Solutions Architect",
                    location="Philadelphia, PA, USA", description="Telecom billing. Apply", apply_url="https://g/1")]
    monkeypatch.setattr(pipeline.sources, "fetch_company", lambda c, title_ok=None: list(jobs))
    monkeypatch.setattr(pipeline.validate, "g2_open", lambda p, use_browser=True: validate.ok("2 open in ATS", "stub"))
    cfg.raw["companies"] = [{"name": "Google", "type": "web"}]
    cfg.raw["discovery"] = {}

    run1 = pipeline.discover(cfg, db, use_browser=False)
    r = db.postings(run1, "filtered")[0]
    assert r["failed_gate"] == "3 freshness" and "first crawled" in r["reason"]

    jobs.append(Posting(company="Google", ats_type="web", ats_job_id="2", title="Senior Solutions Architect, Telecom",
                        location="Philadelphia, PA, USA", description="Telecom billing. Apply", apply_url="https://g/2"))
    run2 = pipeline.discover(cfg, db, use_browser=False)
    rows = {x["ats_job_id"]: x for x in db.postings(run2, "filtered") + db.postings(run2, "shortlisted")
            + db.postings(run2, "passed")}
    assert rows["1"]["failed_gate"] == "3 freshness"           # still baseline: age unknown
    assert rows["2"]["failed_gate"] != "3 freshness"           # new since the baseline, dated by first sighting


def test_web_quick_mode(env, site):
    cfg = load()
    company = {"name": "Acme", "type": "web", "search_url": site + "/search.html?q={q}",
               "job_link": r"/job/(?P<id>\d+)/", "search": ["solutions architect"]}
    posts = web.list_postings(company, title_ok=lambda t: validate.title_relevant(t, cfg.raw), quick=True)
    assert [(p.ats_job_id, p.title) for p in posts] == [("101", "Principal Solutions Architect")]


GOOGLE_BODY = ("Jobs search results\nAI Outcome Engineer, Forward Deployed Engineering\nMilan, Italy\n"
               "Showing 1 to 20 of 3690 rows\nnavigate_next\nGo to next page\n"
               "Senior AI and Automation Solutions Architect, Finance Operations\nshare\n"
               "corporate_fare\nGoogle\nplace\nChicago, IL, USA\n; Sunnyvale, CA, USA\nbar_chart\nAdvanced\nApply\n"
               "Minimum qualifications:\nBachelor's degree in Business, Finance, Engineering.\n")


def test_google_style_job_page():
    from agent.sources import web
    company = {"name": "Google", "content_start": "Go to next page",
               "location_regex": r"\nplace\n([^\n]+(?:\n\s*;[^\n]+)*)"}
    p = web.parse_job_page(company, "982", "https://www.google.com/about/careers/applications/jobs/results/982-x",
                           [], GOOGLE_BODY, "Job Details", "",
                           "Senior AI and Automation Solutions Architect, Finance Operations — Google Careers")
    assert p.title == "Senior AI and Automation Solutions Architect, Finance Operations"
    assert p.location == "Chicago, IL, USA; Sunnyvale, CA, USA"
    assert "AI Outcome Engineer" not in p.description and "Minimum qualifications" in p.description


def test_link_text_falls_back_to_aria_label_wording():
    from agent.sources import web
    got = web.job_links([("https://www.google.com/about/careers/applications/jobs/results/123-sa",
                          "Learn more about Principal Architect, Google Cloud")],
                        r"/about/careers/applications/jobs/results/(?P<id>\d+)-", "https://www.google.com/")
    assert got["123"][1] == "Principal Architect, Google Cloud"
