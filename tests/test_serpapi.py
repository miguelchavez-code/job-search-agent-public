"""SerpApi Google Jobs leads: report, source tracking and the shortlist panel."""
from agent import discovery, http
from agent.db import DB
from agent.models import Posting


class Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code, self.content = payload, status, b"x"

    def json(self):
        return self._p


def _posting(i):
    return Posting(company="Acme", ats_type="greenhouse", ats_job_id=str(i), title="Solutions Architect",
                   location="Remote", description="jd", apply_url=f"https://boards.greenhouse.io/acme/jobs/{i}")


def test_leads_report_counts_readable_and_other_sites(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "k")
    jobs = [{"title": "SA", "apply_options": [{"link": "https://www.linkedin.com/jobs/1"},
                                              {"link": "https://boards.greenhouse.io/acme/jobs/1"}]},
            {"title": "SA", "apply_options": [{"link": "https://www.linkedin.com/jobs/2"}]},
            {"title": "SA", "apply_options": [{"link": "https://indeed.com/x"}]}]
    monkeypatch.setattr(http, "get", lambda url, **k: Resp({"jobs_results": jobs}))
    monkeypatch.setattr(discovery, "resolve_url", lambda u: (lambda: _posting(1)) if "greenhouse" in u else None)
    leads, rep = discovery.serpapi_leads([{"q": "solutions architect"}])
    assert [p.source for p in leads] == ["serpapi"]
    assert (rep["results"], rep["readable"], rep["loaded"]) == (3, 1, 1)
    assert dict(rep["other_sites"]) == {"linkedin.com": 1, "indeed.com": 1}


def test_api_error_is_recorded(monkeypatch):
    monkeypatch.setenv("SERPAPI_KEY", "bad")
    monkeypatch.setattr(http, "get", lambda url, **k: Resp({"error": "Invalid API key."}, 401))
    leads, rep = discovery.serpapi_leads([{"q": "x"}])
    assert leads == [] and rep["queries"][0]["error"] == "Invalid API key."


def test_no_key_means_off(monkeypatch):
    monkeypatch.delenv("SERPAPI_KEY", raising=False)
    leads, rep = discovery.serpapi_leads([{"q": "x"}])
    assert leads == [] and not rep["enabled"] and not rep["key_set"]


def test_page_shows_google_jobs_panel(env):
    from fastapi.testclient import TestClient
    from agent.config import load
    from agent.web import create_app
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    db.upsert_posting({"key": "g1", "run_id": run, "company": "Newco", "ats_type": "greenhouse", "title": "SA",
                       "status": "filtered", "failed_gate": "3 freshness", "fingerprint": "f", "source": "serpapi"})
    db.finish_run(run, "done", found=1, serpapi={"enabled": True, "key_set": True, "results": 10, "readable": 2,
                                                 "loaded": 2, "new": 1, "already_crawled": 1,
                                                 "queries": [{"q": "sa", "location": "US", "results": 10, "readable": 2,
                                                              "loaded": 2, "error": ""}],
                                                 "other_sites": [["linkedin.com", 6]]})
    html = TestClient(create_app()).get("/report").text
    assert "10 results · 2 on a readable hiring system · 1 new roles · 0 shortlisted" in html
    assert "3 freshness 1" in html and "linkedin.com 6" in html and "Google Jobs</td>" in html


def test_each_match_shows_its_source(env):
    from fastapi.testclient import TestClient
    from agent.config import load
    from agent.web import create_app
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    for k, src in (("a", "serpapi"), ("b", "ats"), ("c", "both")):
        db.upsert_posting({"key": k, "run_id": run, "company": "Co" + k, "ats_type": "greenhouse", "title": "SA",
                           "lane": "remote", "status": "shortlisted", "fingerprint": "f" + k, "combined": 90,
                           "source": src})
    db.finish_run(run, "done", found=3, passed=3)
    client = TestClient(create_app())
    html = client.get("/").text
    assert '"source": "serpapi"' in html and '"source": "ats"' in html and '"source": "both"' in html
    assert "'Company crawl'" in html                                   # source filter chip
    assert "<b>2</b><span>from SerpApi</span>" in client.get("/report").text
