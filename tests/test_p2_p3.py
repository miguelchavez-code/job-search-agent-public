"""P2 resume review (diff against the master, accept or reject, verify markers, add to master) and P3 background
PDF builds (queue, live status, retry, outdated, applied date)."""
import json
import threading
import time

from fastapi.testclient import TestClient

from agent import config as config_mod, pipeline, resume_diff as rd, web
from agent.config import load
from agent.db import DB

MASTER = """# Miguel Chavez

## Agent Rules (read first, never copy into a resume)
- Never copy this.

## Headline Options (pick one per role family)
- Solutions Architect: Solutions Architect | Billing, Order to Cash & Financial Systems Integration

## Summary Bank (choose and adapt one)
**Default.** Solutions Architect with 15+ years in telecom billing and revenue management for Fortune 50 enterprises.

## Experience
### Amdocs Inc. · Philadelphia, PA
**Solutions Architect / Business Analyst Specialist** · 05/2020 to Present
- Designed integration architecture connecting billing with the Vertex tax engine and Oracle Fusion Cloud ERP.
- Directed the cloud transformation of a legacy billing document platform to BriteBill, cutting cycle time by 30%.
- Ran current state assessments across quote, order and billing processes.

## Skills (master list)
**Integration:** REST and SOAP APIs • Kafka • Data mapping
"""

RESUME = """# Miguel Chavez
Solutions Architect | Billing, Order to Cash & Financial Systems Integration
Philadelphia, PA

## Summary
Solutions Architect with 15+ years in telecom billing, revenue management and order to cash for Fortune 50 clients.

## Experience
### Amdocs Inc. · Philadelphia, PA
**Solutions Architect / Business Analyst Specialist** · 05/2020 to Present
- Designed integration architecture connecting billing with the Vertex tax engine and Oracle Fusion Cloud ERP.
- Directed the cloud move of a legacy billing document platform to BriteBill, cutting cycle time by 45%.
- Built a quantum computing practice from scratch.

## Skills
**Integration:** REST and SOAP APIs • Kubernetes
"""


def changes(res):
    return [c for s in res["sections"] for c in s["changes"]]


def test_diff_marks_reworded_new_and_figures_to_verify():
    res = rd.compare(RESUME, MASTER)
    by_text = {c["text"][:30]: c for c in changes(res)}
    moved = by_text["Directed the cloud move of a l"]
    assert moved["kind"] == "reworded" and moved["master"].startswith("Directed the cloud transformation")
    assert ["del", "30%."] in moved["diff"] or any(op == "del" and "30%" in t for op, t in moved["diff"])
    assert moved["verify"] == ['Figure "45%" is not in your master resume']          # not literally in the master
    assert by_text["Built a quantum computing prac"]["kind"] == "new"
    assert by_text["Kubernetes"]["part"] == "skill" and by_text["Kubernetes"]["kind"] == "new"
    assert all(c["text"] != "Designed integration architecture connecting billing with the Vertex tax engine and Oracle Fusion Cloud ERP."
               for c in changes(res))                                                     # unchanged lines are hidden
    assert res["counts"]["verify"] == 1 and res["counts"]["unchanged"] >= 2
    amdocs = next(s for s in res["sections"] if s["key"].startswith("role:"))
    assert [u["text"] for u in amdocs["unused"]] == ["Ran current state assessments across quote, order and billing processes."]


def test_guard_findings_become_verify_markers():
    res = rd.compare(RESUME, MASTER, ['Unsupported: "- Built a quantum computing practice" (no quantum work in the master)'])
    c = next(c for c in changes(res) if c["text"].startswith("Built a quantum"))
    assert c["verify"] == ["no quantum work in the master"]


def test_reject_edit_and_add_back():
    res = rd.compare(RESUME, MASTER)
    moved = next(c for c in changes(res) if c["text"].startswith("Directed the cloud move"))
    md = rd.apply(RESUME, MASTER, "reject", moved["id"])
    assert "- Directed the cloud transformation of a legacy billing document platform to BriteBill, cutting cycle time by 30%." in md
    new = next(c for c in changes(res) if c["text"].startswith("Built a quantum"))
    assert "quantum" not in rd.apply(RESUME, MASTER, "reject", new["id"])
    k8s = next(c for c in changes(res) if c["text"] == "Kubernetes")
    assert "**Integration:** REST and SOAP APIs\n" in rd.apply(RESUME, MASTER, "reject", k8s["id"])
    assert "- Built a mobile billing practice." in rd.apply(RESUME, MASTER, "edit", new["id"], "Built a mobile billing practice.")
    amdocs = next(s for s in res["sections"] if s["unused"])
    md = rd.apply(RESUME, MASTER, "add_back", amdocs["unused"][0]["id"])
    lines = md.splitlines()
    i = lines.index("- Ran current state assessments across quote, order and billing processes.")
    assert lines[i - 1].startswith("- Built a quantum") and lines[i + 1] == ""                # end of that role's bullets


# ---------- the app ----------
def _setup(monkeypatch, tmp_path):
    cfg = load()
    master = tmp_path / "master.md"
    master.write_text(MASTER, encoding="utf-8")
    cfg.raw["profile"]["master_resume"] = str(master)
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    for i in range(3):
        db.upsert_posting({"key": f"k{i}", "run_id": run, "company": f"Co{i}", "ats_type": "greenhouse", "title": f"SA {i}",
                           "lane": "remote", "status": "shortlisted", "fingerprint": f"f{i}", "combined": 80, "apply_url": f"https://x/{i}"})
        with db.conn() as c:
            c.execute("INSERT INTO draft (key, run_id, markdown, highlights, gap, guard_status, guard_findings) VALUES (?,?,?,?,?,?,?)",
                      (f"k{i}", run, RESUME.replace("45%", "30%"), "[]", "{}", "pass", "[]"))
    db.finish_run(run, "done", found=3, passed=3)
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    return cfg, db


def _fake_build(delay=0.2, fail=()):
    lock = threading.Lock()
    running = {"now": 0, "max": 0}

    def build(cfg, db, key, use_browser=True):
        with lock:
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
        time.sleep(delay)
        with lock:
            running["now"] -= 1
        md, _, _ = __import__("agent.db", fromlist=["effective"]).effective(db.draft(key))
        from agent.db import md_hash
        h = md_hash(md, db.draft(key)["highlights"])
        if key in fail:
            return False, "The posting looks closed now (404)", h
        row = db.posting(key)
        path = cfg.output_dir / f"{key}.pdf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 test")
        db.set_decision(row["fingerprint"], key, pdf_status="built", pdf_path=str(path), pdf_hash=h)
        return True, str(path), h
    return build, running


def _wait(client, keys, states=("ready", "failed"), timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        st = client.get("/api/jobs").json()["states"]
        if all(st.get(k, {}).get("state") in states for k in keys):
            return st
        time.sleep(0.05)
    raise AssertionError(st)


def test_approve_builds_in_background_in_parallel(env, monkeypatch, tmp_path):
    cfg, db = _setup(monkeypatch, tmp_path)
    build, running = _fake_build(fail=("k2",))
    monkeypatch.setattr(pipeline, "build_pdf", build)
    client = TestClient(web.create_app())
    t0 = time.time()
    out = [client.post("/api/decision", json={"key": f"k{i}", "decision": "approved"}).json() for i in range(3)]
    assert time.time() - t0 < 0.5                                         # approving returns right away
    assert all(o["pdf_state"]["state"] in ("queued", "building") for o in out)
    st = _wait(client, ["k0", "k1", "k2"])
    assert st["k0"]["state"] == "ready" and st["k2"] == {"state": "failed", "job": st["k2"]["job"], "error": "The posting looks closed now (404)"}
    assert running["max"] == 2                                             # two builds at once
    job = client.get(f"/api/pdfs/{st['k0']['job']}").json()
    assert job["status"] == "ready" and job["pdf_path"].endswith("k0.pdf")
    assert client.get("/pdf/f0").status_code == 200
    # retry the failed one, now working
    monkeypatch.setattr(pipeline, "build_pdf", _fake_build()[0])
    r = client.post("/api/pdfs/k2").json()
    assert r["state"] in ("queued", "building")
    assert _wait(client, ["k2"])["k2"]["state"] == "ready"
    # an edit after the build marks the PDF outdated; Rebuild clears it
    client.post("/api/draft/k0", json={"markdown": RESUME.replace("45%", "30%") + "\n- One more line.\n"})
    row = web.role_data(cfg, db, db.posting("k0"))
    assert row["pdf_state"]["state"] == "outdated"
    client.post("/api/pdfs/k0")
    assert _wait(client, ["k0"])["k0"]["state"] == "ready"


def test_reload_picks_up_status_and_restart_marks_interrupted(env, monkeypatch, tmp_path):
    cfg, db = _setup(monkeypatch, tmp_path)
    job = db.create_job("pdf", "k1", "f1")
    db.update_job(job, status="building")
    row = web.role_data(cfg, db, db.posting("k1"))
    assert row["pdf_state"] == {"state": "building", "job": job}       # a reload shows the running build
    TestClient(web.create_app())                                        # app start after a restart
    assert db.job(job)["status"] == "failed" and "restart" in db.job(job)["error"]
    assert web.role_data(cfg, db, db.posting("k1"))["pdf_state"]["state"] == "failed"


def test_verify_markers_block_approval_until_cleared(env, monkeypatch, tmp_path):
    cfg, db = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(pipeline, "build_pdf", _fake_build()[0])
    client = TestClient(web.create_app())
    client.post("/api/draft/k1", json={"markdown": RESUME})             # 45% is not in the master
    data = web.role_data(cfg, db, db.posting("k1"))
    flagged = [c for s in data["review"]["sections"] for c in s["changes"] if c["verify"]]
    assert data["review"]["counts"]["verify"] == 1
    r = client.post("/api/decision", json={"key": "k1", "decision": "approved"})
    assert r.status_code == 409 and "verify marker" in r.json()["detail"]
    data = client.post("/api/draft/k1/change", json={"action": "verify", "id": flagged[0]["id"]}).json()
    assert data["review"]["counts"]["verify"] == 0
    assert client.post("/api/decision", json={"key": "k1", "decision": "approved"}).status_code == 200


def test_change_actions_and_accept_all(env, monkeypatch, tmp_path):
    cfg, db = _setup(monkeypatch, tmp_path)
    client = TestClient(web.create_app())
    data = web.role_data(cfg, db, db.posting("k0"))
    todo = data["review"]["counts"]["to_review"]
    cid = next(c["id"] for s in data["review"]["sections"] for c in s["changes"] if c["text"].startswith("Built a quantum"))
    data = client.post("/api/draft/k0/change", json={"action": "accept", "id": cid}).json()
    assert data["review"]["counts"]["to_review"] == todo - 1
    data = client.post("/api/draft/k0/change", json={"action": "reject", "id": cid}).json()
    assert "quantum" not in data["markdown"] and data["edited"]
    data = client.post("/api/draft/k0/change", json={"action": "accept_all"}).json()
    assert data["review"]["counts"]["to_review"] == 0
    assert client.post("/api/draft/k0/change", json={"action": "accept", "id": "nope"}).status_code == 404
    assert client.post("/api/draft/k0/change", json={"action": "explode"}).status_code == 400


def test_applied_date_and_master_queue(env, monkeypatch, tmp_path):
    cfg, db = _setup(monkeypatch, tmp_path)
    client = TestClient(web.create_app())
    client.post("/api/decision", json={"key": "k0", "decision": "applied"})
    first = db.decision("f0")["applied_at"]
    assert first and web.role_data(cfg, db, db.posting("k0"))["applied_at"] == first[:10]
    client.post("/api/decision", json={"key": "k0", "decision": "applied"})
    assert db.decision("f0")["applied_at"] == first                      # re-marking keeps the original date
    client.post("/api/decision", json={"key": "k0", "decision": "later"})
    assert db.decision("f0")["applied_at"] is None
    assert client.post("/api/master-queue", json={"term": "Kubernetes", "key": "k0"}).json()["terms"] == ["Kubernetes"]
    page = client.get("/settings/keywords").text
    assert "1 waiting" in page and "<b>Kubernetes</b> (Co0)" in page
    assert MASTER == open(cfg["profile"]["master_resume"]).read()          # the master file is never edited
    assert client.post("/api/master-queue", json={"term": "Kubernetes", "remove": True}).json()["terms"] == []
