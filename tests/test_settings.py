"""Settings pages: one settings file layered on the defaults, history and restore, and each section's save."""
import yaml
from fastapi.testclient import TestClient

from agent import config as config_mod, user_settings, web
from agent.config import load
from agent.db import DB
from agent.models import Posting


def _client(monkeypatch):
    real = config_mod.load
    monkeypatch.setattr(config_mod, "load", lambda: real())
    return TestClient(web.create_app())


def test_every_section_renders(env, monkeypatch):
    client = _client(monkeypatch)
    for sec in web.SETTINGS_SECTIONS:
        r = client.get("/settings" if sec == "overview" else f"/settings/{sec}")
        assert r.status_code == 200 and 'class="subnav"' in r.text, sec
    assert client.get("/settings/nope").status_code == 404
    assert "companies" in client.get("/settings").text and "Recent changes" in client.get("/settings").text


def test_old_files_are_read_and_folded_in(env):
    (config_mod.DATA_DIR / "overrides.yaml").write_text("min_base_pay: 170000\ndraft_min_score: 60\nserpapi_paused: true\n")
    (config_mod.DATA_DIR / "companies.yaml").write_text("paused: [Apple]\n")
    cfg = load()
    assert cfg["validation"]["min_base_pay"] == 170000 and cfg["scoring"]["draft_min_score"] == 60
    assert cfg["discovery"]["serpapi_paused"] is True and "Apple" not in {c["name"] for c in cfg["companies"]}
    config_mod.save_overrides({"max_age_days": "14"})
    assert not (config_mod.DATA_DIR / "overrides.yaml").exists() and (config_mod.DATA_DIR / "overrides.yaml.migrated").exists()
    s = yaml.safe_load((config_mod.DATA_DIR / "settings.yaml").read_text())
    assert s["validation"] == {"min_base_pay": 170000, "max_age_days": 14} and s["companies"]["paused"] == ["Apple"]


def test_titles_save_history_and_restore(env, monkeypatch):
    client = _client(monkeypatch)
    before = load()["search"]["target_titles"]
    titles = before + ["AI Solutions Architect", "ai solutions architect", "  "]
    r = client.post("/api/settings/titles", json={"target_titles": titles, "exclude_title_words": ["intern", "crypto"],
                                                   "qualified_targets": {"product manager": ["billing"], "x": []}})
    assert r.json()["target_titles"][-1] == "ai solutions architect" and len(r.json()["target_titles"]) == len(before) + 1
    cfg = load()
    assert cfg["search"]["exclude_title_words"] == ["intern", "crypto"]
    assert cfg["search"]["qualified_targets"] == {"product manager": ["billing"]}
    from agent.validate import title_relevant
    assert title_relevant("Senior AI Solutions Architect", cfg.raw) and not title_relevant("Crypto Solutions Architect", cfg.raw)
    h = user_settings.history()[0]
    assert h["area"] == "titles" and "added ai solutions architect" in h["summary"]
    assert client.post("/api/settings/titles", json={"target_titles": []}).status_code == 400
    client.post("/api/settings/restore", json={"id": h["id"]})
    assert load()["search"]["target_titles"] == before                          # put back, as a new save
    assert user_settings.history()[0]["summary"].startswith("Restored:")


def test_locations_filters_and_google_jobs(env, monkeypatch):
    client = _client(monkeypatch)
    client.post("/api/settings/locations", json={"lanes": {"local": {"places": ["Philadelphia", "Doylestown", "Ambler"], "size": "12"},
                                                           "nynj": {"states": ["nj", "ny", "bad1"], "require_hybrid": True},
                                                           "mars": {"size": 3}}})
    lanes = load()["search"]["lanes"]
    assert lanes["local"]["places"] == ["Philadelphia", "Doylestown", "Ambler"] and lanes["local"]["size"] == 12
    assert lanes["nynj"]["states"] == ["NJ", "NY"] and lanes["nynj"]["require_hybrid"] is True and "mars" not in lanes
    client.post("/api/filters", json={"min_base_pay": "175000", "draft_min_score": "65"})
    cfg = load()
    assert cfg["validation"]["min_base_pay"] == 175000 and cfg["scoring"]["draft_min_score"] == 65
    client.post("/api/settings/serpapi", json={"paused": True, "queries": [{"q": "billing architect", "location": ""}, {"q": " "}]})
    d = load()["discovery"]
    assert d["serpapi_paused"] is True and d["serpapi_queries"] == [{"q": "billing architect", "location": "United States"}]


def test_keywords_replace_the_vocabulary_and_clear_the_queue(env, monkeypatch):
    client = _client(monkeypatch)
    db = DB(load().db_path)
    db.queue_for_master("Zuora", "k", "Conga", "SA")
    terms = [{"term": "Billing", "synonyms": ["invoicing", "billing", "Invoicing"], "domain": True}, {"term": "zuora", "synonyms": []},
             {"term": "billing", "synonyms": []}, {"term": "", "synonyms": ["x"]}]
    assert client.post("/api/settings/keywords", json={"terms": terms, "dequeue": ["Zuora"]}).json()["count"] == 2
    cfg = load()
    assert cfg.skills["terms"] == [{"term": "billing", "synonyms": ["invoicing"], "domain": True}, {"term": "zuora", "synonyms": []}]
    assert db.master_queue() == []
    assert client.post("/api/settings/keywords", json={"terms": []}).status_code == 400


def test_detect_and_add_company(env, monkeypatch):
    det = user_settings.detect_company
    assert det("https://boards.greenhouse.io/twilio/jobs/123") == {"type": "greenhouse", "slug": "twilio"}
    assert det("https://job-boards.greenhouse.io/anthropic") == {"type": "greenhouse", "slug": "anthropic"}
    assert det("https://jobs.lever.co/metronome/abc") == {"type": "lever", "slug": "metronome"}
    assert det("https://jobs.ashbyhq.com/openai") == {"type": "ashby", "slug": "openai"}
    assert det("https://jobs.smartrecruiters.com/CoxEnterprises2/123") == {"type": "smartrecruiters", "company_id": "CoxEnterprises2"}
    assert det("https://fiserv.wd5.myworkdayjobs.com/en-US/EXT/job/x") == {"type": "workday", "host": "fiserv.wd5.myworkdayjobs.com",
                                                                            "tenant": "fiserv", "site": "EXT"}
    assert det("https://careers.example.com/jobs") is None
    client = _client(monkeypatch)
    from agent import sources
    monkeypatch.setattr(sources, "fetch_company", lambda c, title_ok=None, quick=False: [
        Posting(company=c["name"], ats_type=c["type"], ats_job_id=str(i), title=t, location="", description="", apply_url="u")
        for i, t in enumerate(["Senior Solutions Architect", "Software Engineer II", "Product Manager, Billing"])])
    r = client.post("/api/companies/test", json={"name": "Metronome", "type": "lever", "slug": "metronome"}).json()
    assert r["ok"] and r["total"] == 3 and r["matching"] == 2
    assert client.post("/api/companies/add", json={"name": "Metronome2", "type": "workday", "host": "h"}).status_code == 400
    assert client.post("/api/companies/add", json={"name": "Acme Billing", "type": "lever", "slug": "acme"}).json()["saved"]
    cat = {c["name"]: c for c in load()["companies"]}
    assert cat["Acme Billing"] == {"name": "Acme Billing", "type": "lever", "slug": "acme", "added_on_page": True}
    assert client.post("/api/companies/add", json={"name": "acme billing", "type": "lever", "slug": "x"}).status_code == 409
    page = client.get("/settings/companies").text
    assert "Added here" in page and 'data-remove="Acme Billing"' in page
    assert client.post("/api/companies/remove", json={"name": "Amazon"}).status_code == 400   # defaults are paused, not removed
    client.post("/api/companies/remove", json={"name": "Acme Billing"})
    assert "Acme Billing" not in {c["name"] for c in load()["companies_all"]}
