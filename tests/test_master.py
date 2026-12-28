"""Master resume screens: exact section edits, versions, older-master drafts, quick update, redraft, applied copy."""
import json

from fastapi.testclient import TestClient

from agent import config as config_mod, master_store as ms, web
from agent.config import load
from agent.db import DB

MASTER = """# Miguel Chavez

## Agent Rules (read first, never copy into a resume)

- Use only facts in this file.

## Key Figures (all verified)

| Figure | What it measures |
|---|---|
| 15+ years | Total experience |

## Skills (master list)

**Payments:** ACH • Payment gateway integration
**AI:** Agentic AI architecture

## Certifications & Courses (list all)

- AWS Certified Cloud Practitioner, Amazon Web Services
- Microsoft Certified: Azure AI Fundamentals (AI-900), Microsoft (earned Aug 2024)
- Revenue Management Portfolio (Amdocs training, LinkedIn listed)
- Lapsed, do not list as active: Project Management Professional (PMP), PMI, granted 03/2013, expired 03/2022
- In progress, list only once earned: Claude certification track

## Education

- **MBA**, Imperial College Business School · Graduated with Merit

## Languages

English (fluent) • Spanish (native)

## Known Gaps (use in gap analysis; do not claim)

- No formal people management.
"""

RESUME = """# Miguel Chavez
Solutions Architect

## Summary
Text.

## Certifications
- AWS Certified Cloud Practitioner · Microsoft Certified: Azure AI Fundamentals (AI-900)
- Revenue Management Portfolio (Amdocs training)

## Education
- MBA, Imperial College
"""


def test_every_section_round_trips_exactly():
    for k in ("certifications", "skills", "education", "languages", "figures", "gaps"):
        assert ms.write_section(MASTER, k, ms.read_section(MASTER, k)) == MASTER, k
    c = ms.certs(MASTER)
    assert [x["status"] for x in c] == ["active", "active", "active", "lapsed", "in_progress"]
    assert c[1]["name"] == "Microsoft Certified: Azure AI Fundamentals (AI-900)" and c[1]["issuer"] == "Microsoft" and c[1]["date"] == "Aug 2024"
    assert c[2]["issuer"] == "" and c[2]["name"].startswith("Revenue Management Portfolio (Amdocs training, LinkedIn")


def test_editing_a_section_changes_only_that_section():
    c = ms.certs(MASTER)
    c[4] = {"name": "Claude Certified Architect, Foundations", "issuer": "Anthropic", "date": "", "status": "in_progress"}
    c.insert(0, {"name": "AWS Certified AI Business Strategist", "issuer": "Amazon Web Services", "date": "Nov 2026", "status": "active"})
    new = ms.write_section(MASTER, "certifications", c)
    assert "- AWS Certified AI Business Strategist, Amazon Web Services (Nov 2026)\n- AWS Certified Cloud Practitioner" in new
    assert "- In progress, list only once earned: Claude Certified Architect, Foundations, Anthropic" in new
    assert "- Microsoft Certified: Azure AI Fundamentals (AI-900), Microsoft (earned Aug 2024)" in new     # untouched text kept
    a, b = ms.section_hashes(MASTER), ms.section_hashes(new)
    assert [t for t in a if a[t] != b[t]] == ["certifications & courses (list all)"]
    sk = ms.skills(MASTER) + [{"name": "Network", "items": ["SD-WAN", "SASE"]}]
    assert "**Network:** SD-WAN • SASE\n\n## Certifications" in ms.write_section(MASTER, "skills", sk)
    assert "English (fluent) • Spanish (native) • French (intermediate)" in ms.write_section(MASTER, "languages", ["English (fluent)", "Spanish (native)", "French (intermediate)"])
    assert "| 120% | Annual quota |" in ms.write_section(MASTER, "figures", ms.figures(MASTER) + [{"figure": "120%", "what": "Annual quota"}])


def test_quick_update_adds_and_removes_certifications():
    new_master = ms.write_section(MASTER, "certifications", ms.certs(MASTER)[:1] + [
        {"name": "AWS Certified AI Business Strategist", "issuer": "Amazon Web Services", "date": "Nov 2026", "status": "active"}] + ms.certs(MASTER)[2:])
    out, notes = ms.quick_update(RESUME, MASTER, new_master)
    assert "- AWS Certified Cloud Practitioner\n- Revenue Management Portfolio (Amdocs training)\n- AWS Certified AI Business Strategist, Amazon Web Services\n" in out
    dated, _ = ms.quick_update(RESUME.replace("(AI-900)", "(AI-900) (Aug 2024)"), MASTER, new_master)
    assert "- AWS Certified AI Business Strategist, Amazon Web Services (Nov 2026)" in dated       # matches a dated list
    assert "Azure" not in out and notes == ["removed Microsoft Certified: Azure AI Fundamentals (AI-900)", "added AWS Certified AI Business Strategist"]
    assert out.split("## Education")[1] == RESUME.split("## Education")[1]                # nothing else touched


def _setup(monkeypatch, tmp_path):
    cfg = load()
    path = tmp_path / "resume" / "master_resume.md"
    path.parent.mkdir()
    path.write_text(MASTER, encoding="utf-8")
    cfg.raw["profile"]["master_resume"] = str(path)
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    for k in ("a", "b"):
        db.upsert_posting({"key": k, "run_id": run, "company": "Co" + k, "ats_type": "greenhouse", "title": "SA", "lane": "remote",
                           "status": "shortlisted", "fingerprint": "f" + k, "combined": 80, "apply_url": "u"})
        db.save_draft(k, run, RESUME, [], {}, "pass", [])
    db.finish_run(run, "done", found=2, passed=2)
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    return cfg, db, path, TestClient(web.create_app())


def _certs_body(extra_status="active"):
    c = ms.certs(MASTER) + [{"name": "AWS Certified AI Business Strategist", "issuer": "Amazon Web Services", "date": "Nov 2026", "status": extra_status}]
    return {"section": "certifications", "data": c}


def test_save_creates_a_version_and_flags_older_drafts(env, monkeypatch, tmp_path):
    cfg, db, path, client = _setup(monkeypatch, tmp_path)
    page = client.get("/settings/certifications")
    assert page.status_code == 200 and "Review and save" in page.text
    base = ms.fingerprint(MASTER)
    pv = client.post("/api/master/preview", json=_certs_body()).json()
    assert ["add", "AWS Certified AI Business Strategist, Amazon Web Services (Nov 2026)"] in [[op, t.lstrip("- ")] for op, t in pv["diff"]]
    assert pv["summary"] == "Certifications & courses: added AWS Certified AI Business Strategist"
    assert client.post("/api/master/save", json={**_certs_body(), "base": "stale"}).status_code == 409   # changed meanwhile
    r = client.post("/api/master/save", json={**_certs_body(), "base": base, "note": "passed"}).json()
    assert r["saved"] and r["affected"] == 2 and r["quick"] == 2
    assert "AWS Certified AI Business Strategist" in path.read_text()
    files = sorted((path.parent / "versions").iterdir())
    assert len(files) == 2 and files[0].read_text() == MASTER                       # the version before, and this one
    st = web.role_data(cfg, db, db.posting("a"))["master"]
    assert st == {"stale": ["Certifications & Courses"], "quick": True}
    q = client.post("/api/master/quick-update", json={}).json()
    assert len(q["updated"]) == 2 and "added AWS Certified AI Business Strategist" in q["updated"][0]["notes"]
    assert "- AWS Certified AI Business Strategist, Amazon Web Services" in db.draft("a")["markdown"]
    assert web.role_data(cfg, db, db.posting("a"))["master"]["stale"] == []
    vers = client.get("/settings/versions").text
    assert "Certifications & courses: added AWS Certified AI Business Strategist · passed" in vers
    v = ms.latest(db)["id"]
    assert ["add", "- AWS Certified AI Business Strategist, Amazon Web Services (Nov 2026)"] in client.get(f"/api/master/version/{v}").json()["diff"]
    client.post("/api/master/restore", json={"id": v - 1})
    assert path.read_text() == MASTER and ms.latest(db)["note"] == f"Restored version {v - 1}"


def test_known_gaps_do_not_flag_drafts_and_outside_edits_are_versioned(env, monkeypatch, tmp_path):
    cfg, db, path, client = _setup(monkeypatch, tmp_path)
    web.role_data(cfg, db, db.posting("a"))                                          # records v1 as imported
    r = client.post("/api/master/save", json={"section": "gaps", "data": ["No formal people management.", "No Kubernetes."],
                                               "base": ms.fingerprint(MASTER)}).json()
    assert r["saved"] and r["affected"] == 0 and r["gaps_only"]
    path.write_text(path.read_text().replace("Spanish (native)", "Spanish (native) • Russian (elementary)"))
    client.get("/settings/versions")
    assert ms.latest(db)["note"] == "Edited outside the app" and json.loads(ms.latest(db)["changed"]) == ["languages"]
    st = web.role_data(cfg, db, db.posting("a"))["master"]
    assert st == {"stale": ["Languages"], "quick": False}                            # languages need a redraft


def test_read_only_folder_explains_the_fix(env, monkeypatch, tmp_path):
    cfg, db, path, client = _setup(monkeypatch, tmp_path)

    def ro(*a, **k):
        raise PermissionError("read only")
    monkeypatch.setattr(ms, "save", ro)
    r = client.post("/api/master/save", json={**_certs_body(), "base": ms.fingerprint(MASTER)})
    assert r.status_code == 409 and ":ro" in r.json()["detail"]


def test_redraft_respects_your_edits_and_applied_copy_is_frozen(env, monkeypatch, tmp_path):
    cfg, db, path, client = _setup(monkeypatch, tmp_path)
    from agent import pipeline
    monkeypatch.setattr(pipeline, "draft_one", lambda *a, **k: {"ok": True})
    db.save_edit("a", RESUME + "\nMine.\n", "clean", [])
    r = client.post("/api/redraft", json={"keys": ["a", "b"]}).json()
    assert r == {"started": ["b"], "blocked": ["a"]}
    r = client.post("/api/redraft", json={"keys": ["a"], "discard_edits": True}).json()
    assert r["started"] == ["a"] and not db.draft("a")["edited_markdown"]
    pdf = cfg.output_dir / "a.pdf"
    pdf.write_bytes(b"%PDF sent")
    db.set_decision("fa", "a", pdf_status="built", pdf_path=str(pdf))
    client.post("/api/decision", json={"key": "a", "decision": "applied"})
    copy = db.decision("fa")["applied_copy"]
    assert copy and "applied" in copy and open(copy, "rb").read() == b"%PDF sent"
    pdf.write_bytes(b"%PDF rebuilt later")
    assert client.get("/pdf/fa/applied").content == b"%PDF sent"
