"""Companies section on the review page: pause and resume companies for the next run."""
from fastapi.testclient import TestClient

from agent import config as config_mod
from agent.config import load
from agent.db import DB


def _client(monkeypatch, cfg):
    from agent.web import create_app
    monkeypatch.setattr(config_mod, "load", lambda: load())
    return TestClient(create_app())


def test_paused_companies_are_skipped_but_kept_in_catalog(env):
    cfg = load()
    names = [c["name"] for c in cfg["companies_all"]]
    assert names and [c["name"] for c in cfg["companies"]] == names          # nothing paused yet
    saved = config_mod.save_paused([names[0], "Not A Company"], set(names))
    assert saved == [names[0]]                                               # unknown names ignored
    cfg = load()
    assert names[0] not in [c["name"] for c in cfg["companies"]]             # not searched
    assert names[0] in [c["name"] for c in cfg["companies_all"]]             # still listed


def test_companies_section_shows_stats_and_saves(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    first = cfg["companies_all"][0]["name"]
    run = db.start_run("discover")
    for i, fit in enumerate([70.0, 40.0]):
        db.upsert_posting({"key": f"k{i}", "run_id": run, "company": first, "ats_type": "greenhouse", "title": "SA",
                           "status": "shortlisted" if fit > 55 else "filtered", "fingerprint": f"f{i}",
                           "description": "jd", "apply_url": "u", "ats_detail": {"keyword_fit": fit}})
    db.upsert_posting({"key": "k9", "run_id": run, "company": first, "ats_type": "greenhouse", "title": "SA",
                       "status": "filtered", "fingerprint": "f9", "description": "jd", "apply_url": "u",
                       "ats_detail": "not json"})                            # older rows may hold plain text
    st = db.company_stats(55)[first]
    assert (st["stored"], st["checked"], st["good"], st["shortlisted"]) == (3, 2, 1, 1)

    client = _client(monkeypatch, cfg)
    page = client.get("/settings/companies")
    assert page.status_code == 200 and "Untick a company to pause it" in page.text and f'value="{first}"' in page.text
    r = client.post("/api/companies", json={"paused": [first]}).json()
    assert r["saved"] and r["paused"] == [first] and r["active"] == len(cfg["companies_all"]) - 1
    page = client.get("/settings/companies")
    assert f'value="{first}" checked' not in page.text                      # shown unticked after saving
    client.post("/api/companies", json={"paused": []})
    assert first in [c["name"] for c in load()["companies"]]                 # turned back on


def test_job_posting_section_and_not_applicable(env, monkeypatch):
    """The role pane gets the posting text and keywords; Not applicable is saved and keeps the role out of later runs."""
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    db.upsert_posting({"key": "k1", "run_id": run, "company": "Acme", "ats_type": "greenhouse", "title": "Solutions Architect",
                       "status": "shortlisted", "fingerprint": "fp1", "description": "Design billing integrations.\nREST APIs.",
                       "apply_url": "https://x/1", "lane": "remote",
                       "ats_keywords": [{"term": "Billing", "importance": "required", "supported": True},
                                        {"term": "Kafka", "importance": "preferred", "supported": False}]})
    client = _client(monkeypatch, cfg)
    page = client.get("/").text
    assert "Design billing integrations." in page and '"term": "Kafka"' in page and "jobSection" in page
    assert "Not applicable" in page
    assert client.post("/api/decision", json={"key": "k1", "decision": "not_applicable"}).json()["saved"]
    assert "k1" in db.decided_keys() and "fp1" in db.decided_fingerprints()      # kept out of future shortlists
    assert client.post("/api/decision", json={"key": "k1", "decision": "maybe"}).status_code == 400
