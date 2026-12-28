"""Usage recording and the report."""
import json
import subprocess

from agent import llm, usage


def test_usage_recorded_and_reported(env, monkeypatch):
    monkeypatch.delenv("AGENT_FAKE_LLM", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    out = {"is_error": False, "structured_output": {"ok": True}, "total_cost_usd": 0.0123,
           "usage": {"input_tokens": 1200, "output_tokens": 300, "cache_creation_input_tokens": 500,
                     "cache_read_input_tokens": 9000}}

    class P:
        returncode, stdout, stderr = 0, json.dumps(out), ""

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: P())
    assert llm.ask_json("hi", {"type": "object"}, model="haiku", task="recruiter") == {"ok": True}
    assert llm.ask_json("hi", {"type": "object"}, model="sonnet", task="write") == {"ok": True}
    text = usage.report(env / "llm_usage.jsonl", 7)
    assert "recruiter" in text and "write" in text and "1,700" in text and "0.02" in text


def test_usage_page(env):
    import json as _json
    from fastapi.testclient import TestClient
    from agent.web import create_app
    rows = [{"ts": "2026-10-16T09:00:00", "task": "recruiter", "model": "haiku", "stage": "discover", "run_id": 7,
             "role": "Acme · SA", "input_tokens": 3000, "output_tokens": 800, "cache_read_tokens": 0, "api_equivalent_usd": 0.001},
            {"ts": "2026-10-16T13:00:00", "task": "write", "model": "sonnet", "stage": "draft", "run_id": 7,
             "role": "Acme · SA", "input_tokens": 2500, "cache_write_tokens": 8000, "output_tokens": 2000, "api_equivalent_usd": 0.05},
            {"ts": "2026-10-16T13:02:00", "task": "guard", "model": "sonnet", "stage": "draft", "run_id": 7,
             "role": "Acme · SA", "input_tokens": 1500, "cache_read_tokens": 8000, "output_tokens": 300, "api_equivalent_usd": 0.01}]
    (env / "llm_usage.jsonl").write_text("\n".join(_json.dumps(r) for r in rows))
    html = TestClient(create_app()).get("/usage?days=0").text
    for s in ("Discover", "Draft", "Recruiter review and ATS keywords", "Write first draft", "Accuracy guard",
              "Draft cost per resume", "Acme · SA", "0.060"):
        assert s in html, s


def test_review_page_and_edit_flow(env, monkeypatch):
    from fastapi.testclient import TestClient
    from agent.config import load
    from agent.db import DB
    from agent.web import create_app
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    db.upsert_posting({"key": "greenhouse:acme:1", "run_id": run, "company": "Acme", "ats_type": "greenhouse",
                       "ats_job_id": "1", "title": "Principal Solutions Architect", "location": "Philadelphia, PA",
                       "lane": "local", "status": "shortlisted", "fingerprint": "fpa", "combined": 88,
                       "description": "jd", "apply_url": "https://x"})
    db.save_draft("greenhouse:acme:1", run, "# Miguel Chavez\nSA\nPA\n\n## Summary\nArchitect with 15+ years.", [], {}, "pass", [])
    c = TestClient(create_app())
    html = c.get("/").text
    assert "Philadelphia" in html and "Principal Solutions Architect" in html and '"place": "Philadelphia"' in html
    j = c.post("/api/draft/greenhouse%3Aacme%3A1", json={"markdown": "# Miguel Chavez\nSA\nPA\n\n## Summary\nArchitect with 99+ years — great."}).json()
    assert j["edited"] and j["status"] == "flagged" and any("99" in f for f in j["findings"])
    assert not j["pdf_ready"]
    j = c.post("/api/draft/greenhouse%3Aacme%3A1", json={"markdown": "# Miguel Chavez\nSA\nPA\n\n## Summary\nArchitect with 15+ years in billing."}).json()
    assert j["status"] == "clean" and j["pdf_ready"] and "billing" in j["markdown"]
    assert "Miguel Chavez" in c.post("/api/preview", json={"key": "greenhouse:acme:1", "markdown": j["markdown"]}).json()["html"]
    j = c.post("/api/draft/greenhouse%3Aacme%3A1/revert").json()
    assert not j["edited"] and j["status"] == "pass" and "15+ years." in j["markdown"]
