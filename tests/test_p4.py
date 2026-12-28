"""P4: draft after triage, reuse passed drafts, ATS round cap, failure banner, SerpApi pause."""
import json
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent import ats_agent, config as config_mod, discovery, pipeline, web, writer
from agent.config import load
from agent.db import DB


def _role(db, run, key, score, sl=None, deal=False, fit=70.0):
    rec = {} if sl is None else {"screen_likelihood": sl, "dealbreaker": deal, "summary": "x."}
    db.upsert_posting({"key": key, "run_id": run, "company": "Co " + key, "ats_type": "greenhouse", "title": "SA " + key,
                       "status": "shortlisted", "fingerprint": "f" + key, "combined": score, "apply_url": "u",
                       "description": "jd", "recruiter_detail": json.dumps(rec) if rec else None,
                       "ats_detail": {"keyword_fit": fit}})


def test_only_send_roles_above_the_bar_are_predrafted(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    _role(db, run, "send80", 80, sl=5)
    _role(db, run, "send60", 60, sl=5)            # under the default bar of 70
    _role(db, run, "border", 85, sl=3)
    _role(db, run, "skip", 90, sl=4, deal=True)
    _role(db, run, "skipok", 50, sl=1)             # Skip, but you approved it
    _role(db, run, "rej", 95, sl=5)
    db.set_decision("fskipok", "skipok", decision="approved")
    db.set_decision("frej", "rej", decision="reject")
    drafted = []
    monkeypatch.setattr(pipeline, "draft_role", lambda cfg, db, row, *a, **k: drafted.append(row["key"]) or
                        {"ok": True, "status": "pass", "findings": [], "ats": 80.0})
    pipeline.draft(cfg, db, run, use_browser=False, send_email=False)
    assert sorted(drafted) == ["send80", "skipok"]
    cfg.raw["scoring"]["draft_min_score"] = 55
    drafted.clear()
    pipeline.draft(cfg, db, run, use_browser=False, send_email=False)
    assert "send60" in drafted and "border" not in drafted


def test_a_passed_draft_is_reused_in_the_next_run(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    old = db.start_run("discover")
    _role(db, old, "k", 80, sl=5)
    db.save_draft("k", old, "# M\nResume", [], {}, "pass", [])
    new = db.start_run("discover")
    _role(db, new, "k", 80, sl=5)
    monkeypatch.setattr(pipeline, "draft_role", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reuse")))
    assert pipeline.draft(cfg, db, new, use_browser=False, send_email=False) == 1
    assert db.draft("k")["run_id"] == new and db.draft("k")["markdown"] == "# M\nResume"


def _scores(monkeypatch, seq, ceiling):
    it = iter(seq)

    def score(md, title, kws, master):
        s = next(it)
        return SimpleNamespace(score=s, ceiling=ceiling, missing_supported=["x"], missing_unsupported=[], matched=[])
    monkeypatch.setattr(ats_agent, "score", score)
    monkeypatch.setattr(ats_agent, "extract", lambda *a, **k: [{"term": "x", "supported": True, "importance": "required"}])
    monkeypatch.setattr(ats_agent, "annotate", lambda kws, prof: kws)
    monkeypatch.setattr(writer, "draft", lambda *a, **k: {"markdown": "# M\nA", "highlights": [], "gap": {}})
    monkeypatch.setattr(writer, "revise", lambda cur, *a, **k: {**cur, "markdown": cur["markdown"] + "x"})
    for f in ("structure_findings", "style_findings", "highlight_findings"):
        monkeypatch.setattr(writer, f, lambda *a, **k: [])
    monkeypatch.setattr(writer, "fix_highlights", lambda h, *a: h)


def test_ats_rounds_stop_early(env, monkeypatch):
    cfg = load()
    cfg.raw["scoring"].update(ats_target=80, max_revisions=10)
    row = {"title": "SA", "company": "Acme", "description": "jd"}
    _scores(monkeypatch, [50, 60, 70, 75, 79], ceiling=95)
    _, ats = pipeline.tailor(cfg, row, "master", one_page=False)
    assert len(ats["rounds"]) == 3 and ats["stopped"] == "round limit"            # never more than 3 rounds
    _scores(monkeypatch, [52, 56, 52], ceiling=95)
    _, ats = pipeline.tailor(cfg, row, "master", one_page=False)
    assert [r["score"] for r in ats["rounds"]] == [52, 56, 52] and ats["final"] == 56
    _scores(monkeypatch, [52, 50], ceiling=95)
    _, ats = pipeline.tailor(cfg, row, "master", one_page=False)
    assert len(ats["rounds"]) == 2 and ats["stopped"] == "the last round did not improve the score"
    _scores(monkeypatch, [45], ceiling=58)                                       # Global Payments: ceiling 58 vs 80
    _, ats = pipeline.tailor(cfg, row, "master", one_page=False)
    assert len(ats["rounds"]) == 1 and ats["stopped"] == "the ceiling is below the target"


def test_approving_an_undrafted_role_drafts_then_builds(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    _role(db, run, "k", 60, sl=3)
    db.finish_run(run, "done", found=1, passed=1)
    monkeypatch.setattr(config_mod, "load", lambda: cfg)

    def draft_one(cfg, db, key, use_browser=True):
        time.sleep(0.1)
        db.save_draft(key, run, "# Miguel\nSA\n\n## Summary\nText.\n", [], {}, "pass", [])
        return {"ok": True}

    def build_pdf(cfg, db, key, use_browser=True):
        row = db.posting(key)
        path = cfg.output_dir / "k.pdf"
        path.write_bytes(b"%PDF")
        from agent.db import effective, md_hash
        h = md_hash(effective(db.draft(key))[0], db.draft(key)["highlights"])
        db.set_decision(row["fingerprint"], key, pdf_status="built", pdf_path=str(path), pdf_hash=h)
        return True, str(path), h
    monkeypatch.setattr(pipeline, "draft_one", draft_one)
    monkeypatch.setattr(pipeline, "build_pdf", build_pdf)
    client = TestClient(web.create_app())
    data = web.role_data(cfg, db, db.posting("k"))
    assert not data["markdown"] and data["draft_state"] == {"state": "none"}
    out = client.post("/api/decision", json={"key": "k", "decision": "approved"}).json()
    assert out["draft_state"]["state"] in ("queued", "drafting") and "pdf_state" not in out
    end = time.time() + 5
    while time.time() < end:
        j = client.get("/api/jobs").json()
        if j["states"].get("k", {}).get("state") == "ready":
            break
        time.sleep(0.05)
    assert j["states"]["k"]["state"] == "ready" and j["drafts"]["k"] == {"state": "none"}
    assert client.get("/api/role/k").json()["markdown"].startswith("# Miguel")


def test_failure_banner_and_serpapi_pause(env, monkeypatch):
    real_load = config_mod.load
    cfg = load()
    db = DB(cfg.db_path)
    for _ in range(3):
        r = db.start_run("discover")
        db.finish_run(r, "done", found=0, passed=0, serpapi={"enabled": True, "key_set": True, "readable": 0, "results": 30})
    run = db.start_run("discover")
    _role(db, run, "k", 80, sl=5)
    db.finish_run(run, "done", found=1, passed=1, serpapi={"enabled": True, "key_set": True, "readable": 0})
    now = "2026-11-12T10:00:00"
    log = [{"stage": "discover", "run_id": run, "task": "recruiter", "ok": False, "input_tokens": 0, "output_tokens": 0, "ts": now}] * 60
    import agent.config as c
    from datetime import datetime
    log = [{**e, "ts": datetime.now().isoformat()} for e in log]
    (c.DATA_DIR / "llm_usage.jsonl").write_text("\n".join(json.dumps(e) for e in log))
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    client = TestClient(web.create_app())
    page = client.get("/").text
    assert "Run %d Discover: 60 Claude calls returned no tokens" % run in page and 'href="/usage"' in page
    settings = client.get("/settings/google-jobs").text
    assert "SerpApi produced no usable roles in the last 3 runs. Pause it?" in settings
    client.post("/api/filters", json={"min_base_pay": "170000"})
    client.post("/api/filters", json={"serpapi_paused": "true"})
    raw = __import__("yaml").safe_load((c.DATA_DIR / "settings.yaml").read_text())
    assert raw == {"validation": {"min_base_pay": 170000}, "discovery": {"serpapi_paused": True}}   # merged, not replaced
    cfg2 = real_load()
    assert cfg2["discovery"]["serpapi_paused"] is True and cfg2["validation"]["min_base_pay"] == 170000
    seen = {}

    def leads(queries):
        seen["queries"] = queries
        return [], {"enabled": bool(queries), "key_set": True, "queries": [], "results": 0, "readable": 0}
    monkeypatch.setattr(discovery, "serpapi_leads", leads)
    cfg2.raw["companies"] = []
    cfg2.raw["discovery"]["serpapi_queries"] = [{"q": "sa", "location": "US"}]
    rid = pipeline.discover(cfg2, db, use_browser=False)
    assert seen["queries"] == [] and json.loads(db.last_run("discover")["serpapi"])["paused"] is True
