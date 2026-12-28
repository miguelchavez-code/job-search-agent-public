"""End to end run with no network: Greenhouse responses are stubbed, Claude is faked, browser checks skipped."""
import json

from fastapi.testclient import TestClient

from agent import http, pipeline
from agent.config import load
from agent.db import DB
from agent.sources import greenhouse

from conftest import gh_job

GOOD = ("<p>Design billing and revenue management solutions across the BSS stack, order management and REST APIs "
        "for telecom operators. 7+ years.</p><p>The range is $170,000 - $215,000.</p>")
JOBS = [
    gh_job(101, "Senior Billing Solution Architect", "Philadelphia, PA", 4, GOOD, "R101"),
    gh_job(102, "Principal Solutions Architect, Telecom", "Remote - US", 6, GOOD, "R102"),
    gh_job(103, "Solutions Architect", "Remote - US", 3,
           GOOD + "<p>This role will be remote, but is not eligible to be hired in NJ, NY, PA.</p>", "R103"),
    gh_job(104, "Senior Solutions Architect", "Philadelphia, PA", 120, GOOD, "R104"),
    gh_job(105, "Product Manager, Billing", "Malvern, PA", 2, GOOD.replace("$170,000", "$120,000").replace("$215,000", "$150,000"), "R105"),
    gh_job(106, "Software Engineer", "Philadelphia, PA", 2, GOOD, "R106"),
]


class Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code, self._p, self.text = status, payload, text

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


def fake_get(url, **kw):
    if url.endswith("/jobs") and "boards-api" in url:
        return Resp(200, {"jobs": JOBS})
    if "boards-api" in url:
        job_id = int(url.rsplit("/", 1)[1])
        return Resp(200, next(j for j in JOBS if j["id"] == job_id)) if job_id != 102 else Resp(404)
    if "embed/job_app" in url:
        job_id = int(url.rsplit("=", 1)[1])
        title = next(j["title"] for j in JOBS if j["id"] == job_id)
        return Resp(200, text=f"<h1>{title}</h1><button>Submit application</button>")
    raise AssertionError(url)


def test_full_offline_run(env, monkeypatch):
    monkeypatch.setattr(http, "get", fake_get)
    cfg = load()
    cfg.raw["companies"] = [{"name": "Acme", "type": "greenhouse", "slug": "acme"}]
    cfg.raw["discovery"] = {}
    cfg.raw["validation"].update(max_age_days=21, max_open_days=60)   # pinned: the test fixtures assume these limits
    db = DB(cfg.db_path)
    run_id = pipeline.discover(cfg, db, use_browser=False)

    short = {r["ats_job_id"]: r for r in db.postings(run_id, "shortlisted")}
    filtered = {r["ats_job_id"]: r for r in db.postings(run_id, "filtered")}
    assert set(short) == {"101"}                                  # only the fresh, open, local, well paid role
    assert filtered["102"]["failed_gate"] == "2 open in ATS"       # closed in the ATS (404)
    assert filtered["103"]["failed_gate"] == "6 location"          # remote but excludes PA
    # Posted 120 days ago but updated yesterday: fresh by its update date, so gate 3 passes and gate 4
    # (open more than max_open_days) stops it. Old roles cannot come back just because they were edited.
    assert filtered["104"]["failed_gate"] == "4 not evergreen"
    assert filtered["105"]["failed_gate"] == "7 hard filters"      # pay under $160K
    assert "106" not in filtered                                   # irrelevant title is not logged
    ev = json.loads(short["101"]["evidence"])
    assert [e["gate"][0] for e in ev] == ["1", "6", "3", "4", "7", "8", "2", "5"]

    kept = pipeline.draft(cfg, db, run_id, use_browser=False, send_email=False)
    assert kept == 1
    assert db.draft(short["101"]["key"])["guard_status"] == "pass"

    # Review page renders and saves a PDF tick
    from agent.web import create_app
    import agent.config as config_mod
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    client = TestClient(create_app())
    page = client.get("/")
    assert page.status_code == 200 and "Senior Billing Solution Architect" in page.text
    assert "Filtered out this run" in client.get("/report").text and "Filtered out this run" not in page.text
    assert client.post("/api/decision", json={"key": short["101"]["key"], "pdf": True}).json()["saved"]
    assert db.decision(short["101"]["fingerprint"])["pdf"] == 1
    assert client.post("/api/filters", json={"min_base_pay": "175000"}).json()["saved"] == {"min_base_pay": 175000}


def test_fit_floor_and_missing_fit_check(env, monkeypatch):
    """Roles below the keyword fit floor, or without a keyword based fit check, are never shortlisted."""
    monkeypatch.setattr(http, "get", fake_get)
    cfg = load()
    cfg.raw["companies"] = [{"name": "Acme", "type": "greenhouse", "slug": "acme"}]
    cfg.raw["discovery"] = {}
    cfg.raw["validation"].update(max_age_days=21, max_open_days=60)   # pinned: the test fixtures assume these limits
    assert cfg["scoring"]["fit_floor"] == 55 and not cfg["scoring"]["recruiter_top_n"]

    # 1) Honest fit below the floor
    monkeypatch.setattr(pipeline, "keyword_fit", lambda title, kw, master: {"score": 40.0, "matched": [], "missing": ["Ataccama"]})
    db = DB(cfg.db_path)
    run_id = pipeline.discover(cfg, db, use_browser=False)
    assert not db.postings(run_id, "shortlisted")
    row = {r["ats_job_id"]: r for r in db.postings(run_id, "filtered")}["101"]
    assert row["failed_gate"] == "fit floor" and "40.0% is below the 55% floor" in row["reason"]

    # 2) No keyword based fit (review missing): filtered, not ranked on the inflated rule score
    monkeypatch.setattr(pipeline, "keyword_fit", lambda title, kw, master: None)
    run_id = pipeline.discover(cfg, db, use_browser=False)
    assert not db.postings(run_id, "shortlisted")
    assert {r["ats_job_id"]: r for r in db.postings(run_id, "filtered")}["101"]["failed_gate"] == "fit check"


def test_draft_skips_roles_below_fit_floor(env, monkeypatch):
    """A shortlisted role whose keyword fit is below the floor (or unknown) is not drafted, so no Claude usage."""
    monkeypatch.setattr(http, "get", fake_get)
    cfg = load()
    cfg.raw["companies"] = [{"name": "Acme", "type": "greenhouse", "slug": "acme"}]
    cfg.raw["discovery"] = {}
    cfg.raw["validation"].update(max_age_days=21, max_open_days=60)   # pinned: the test fixtures assume these limits
    cfg.raw["scoring"]["fit_floor"] = 0            # an old style shortlist, made before the floor existed
    monkeypatch.setattr(pipeline, "keyword_fit", lambda title, kw, master: {"score": 40.0, "matched": [], "missing": ["X"]})
    db = DB(cfg.db_path)
    run_id = pipeline.discover(cfg, db, use_browser=False)
    key = db.postings(run_id, "shortlisted")[0]["key"]

    cfg.raw["scoring"]["fit_floor"] = 55
    monkeypatch.setattr(pipeline, "tailor", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not draft")))
    assert pipeline.draft(cfg, db, run_id, use_browser=False, send_email=False) == 0
    row = {r["key"]: r for r in db.postings(run_id, "filtered")}[key]
    assert row["failed_gate"] == "fit floor" and "below the 55% floor; not drafted" in row["reason"]


def test_recheck_marks_closed_roles_after_two_failed_checks(env, monkeypatch):
    """The daily recheck keeps open roles, retries a failed check once, and only then marks the role closed."""
    monkeypatch.setattr(http, "get", fake_get)
    cfg = load()
    cfg.raw["companies"] = [{"name": "Acme", "type": "greenhouse", "slug": "acme"}]
    cfg.raw["discovery"] = {}
    cfg.raw["validation"].update(max_age_days=21, max_open_days=60)   # pinned: the test fixtures assume these limits
    db = DB(cfg.db_path)
    run_id = pipeline.discover(cfg, db, use_browser=False)
    key = db.postings(run_id, "shortlisted")[0]["key"]

    calls = []

    def flaky(*a, **k):                     # fails once (a blip), then loads fine
        calls.append(1)
        return (False, "page gone") if len(calls) == 1 else (True, "ok")
    monkeypatch.setattr(pipeline, "revalidate", flaky)
    checked, closed = pipeline.recheck(cfg, db, run_id, use_browser=False, retry_wait=0)
    assert checked == 1 and closed == [] and len(calls) == 2           # first check failed, retry succeeded: kept
    assert db.postings(run_id, "shortlisted")[0]["key"] == key

    monkeypatch.setattr(pipeline, "revalidate", lambda *a, **k: (False, "Workday returned no posting"))
    checked, closed = pipeline.recheck(cfg, db, run_id, use_browser=False, retry_wait=0)
    assert checked == 1 and len(closed) == 1
    row = {r["key"]: r for r in db.postings(run_id, "filtered")}[key]
    assert row["failed_gate"] == "closed after shortlist" and "daily recheck" in row["reason"]

    def boom(*a, **k):
        raise RuntimeError("browser crashed")
    monkeypatch.setattr(pipeline, "revalidate", boom)                    # unknown result: nothing changes
    assert pipeline.recheck(cfg, db, run_id, use_browser=False, retry_wait=0) == (0, [])


def test_roles_outside_locations_are_counted_not_saved(env, monkeypatch):
    jobs = JOBS + [gh_job(201, "Senior Solutions Architect", "London, United Kingdom", 3, GOOD, "R201"),
                   gh_job(202, "Principal Solutions Architect", "Seattle, WA", 3, GOOD, "R202")]

    def get(url, **kw):
        if url.endswith("/jobs") or "jobs?content" in url:
            return Resp(200, {"jobs": jobs})
        if "boards-api" in url:
            job_id = int(url.rsplit("/", 1)[1])
            return Resp(200, next(j for j in jobs if j["id"] == job_id)) if job_id != 102 else Resp(404)
        return fake_get(url, **kw)

    monkeypatch.setattr(http, "get", get)
    cfg = load()
    cfg.raw["companies"] = [{"name": "Acme", "type": "greenhouse", "slug": "acme"}]
    cfg.raw["discovery"] = {}
    cfg.raw["validation"].update(max_age_days=21, max_open_days=60)   # pinned: the test fixtures assume these limits
    db = DB(cfg.db_path)
    run_id = pipeline.discover(cfg, db, use_browser=False)
    stored = {r["ats_job_id"] for r in db.postings(run_id)}
    assert "201" not in stored and "202" not in stored                  # never saved
    assert "103" in stored                                              # special case (not open to PA) still saved
    sk = db.cache_get(f"run:{run_id}:location_skipped")
    assert sk["non_us"] >= 1 and sk["out_of_area"] >= 1 and sk["by_company"]["Acme"] == sk["total"]

    from agent.web import create_app
    import agent.config as config_mod
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    page = TestClient(create_app()).get("/report").text
    assert "Also skipped and not saved" in page and "outside the US" in page
