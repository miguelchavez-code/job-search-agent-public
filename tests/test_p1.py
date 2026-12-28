"""P1 review flow: separate pages, approve, bulk triage with undo, verdict, progress badge."""
import json

from fastapi.testclient import TestClient

from agent import config as config_mod, web
from agent.config import load
from agent.db import DB


def _setup(monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    for i, (sl, deal) in enumerate([(5, False), (3, False), (2, False), (4, True)]):
        db.upsert_posting({"key": f"k{i}", "run_id": run, "company": f"Co{i}", "ats_type": "greenhouse",
                           "title": f"Solutions Architect {i}", "lane": "remote", "status": "shortlisted",
                           "fingerprint": f"f{i}", "combined": 80 - i, "apply_url": f"https://x/{i}",
                           "recruiter_detail": json.dumps({"screen_likelihood": sl, "dealbreaker": deal,
                                                           "summary": f"First sentence {i}. Second sentence."})})
    db.finish_run(run, "done", found=4, passed=4)
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    return cfg, db, TestClient(web.create_app())


def test_pages_are_split_and_bookmarkable(env, monkeypatch):
    _, _, client = _setup(monkeypatch)
    review, report, settings = (client.get(p) for p in ("/", "/report", "/settings"))
    assert all(p.status_code == 200 for p in (review, report, settings))
    assert 'id="queue"' in review.text
    for marker in ("Filtered out this run", "Untick a company", "Hard filters", "Google Jobs (SerpApi)"):
        assert marker not in review.text                       # the Review page has no report or settings content
    assert "Filtered out this run" in report.text and "Company results" in report.text
    assert "Untick a company" in client.get("/settings/companies").text and "Hard filters" in client.get("/settings/filters").text
    usage = client.get("/usage").text
    assert 'aria-current="page"' in usage and "4 roles to triage" in usage   # rail badge on every page
    for page in (review.text, report.text, settings.text, usage):
        assert "Material+Symbols+Rounded" in page and "alert(" not in page and "confirm(" not in page


def test_verdict_and_first_sentence(env, monkeypatch):
    cfg, db, _ = _setup(monkeypatch)
    rows = {r["key"]: web.role_data(cfg, db, r) for r in db.postings(db.last_run("discover")["id"], "shortlisted")}
    assert [rows[f"k{i}"]["verdict"] for i in range(4)] == ["send", "borderline", "skip", "skip"]
    assert rows["k0"]["verdict_line"] == "First sentence 0."
    assert web.verdict_of({}, None) == "unknown" and web.verdict_of({}, 72) == "send"


def test_approve_ticks_pdf_and_bulk_reject_can_be_undone(env, monkeypatch):
    _, db, client = _setup(monkeypatch)
    r = client.post("/api/decision", json={"key": "k0", "decision": "approved"}).json()
    assert r["saved"] and r["pdf"] is True
    assert db.decision("f0")["decision"] == "approved" and db.decision("f0")["pdf"] == 1
    assert "k0" in db.decided_keys()                           # approved roles stay out of later shortlists
    client.post("/api/decision", json={"key": "k0", "decision": "reject"})
    assert db.decision("f0")["pdf"] == 0                       # rejecting unticks the PDF
    r = client.post("/api/decisions", json={"items": [{"key": "k2", "decision": "reject"}, {"key": "k3", "decision": "reject"},
                                                      {"key": "missing", "decision": "reject"}]}).json()
    assert r["saved"] == 2 and db.decision("f2")["decision"] == "reject"
    client.post("/api/decisions", json={"items": [{"key": "k2", "decision": "", "pdf": False}, {"key": "k3", "decision": ""}]})
    assert db.decision("f2")["decision"] is None and db.decision("f3")["decision"] is None
    assert client.post("/api/decisions", json={"items": [{"key": "k1", "decision": "maybe"}]}).status_code == 400
