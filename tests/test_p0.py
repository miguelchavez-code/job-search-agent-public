"""P0 fixes: work mode, pay status, gates 1 to 9 in order, best ATS round, company stats scope, Levels.fyi link."""
import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from agent import ats_agent, config as config_mod, pipeline, validate, web, writer
from agent.config import load
from agent.db import DB
from agent.models import Posting
from agent.text import pay_status, work_mode

GP_TEXT = ("Lead the Genius AI platform roadmap. Does this sound like you? Apply now to take your career global! "
           "#LI-JS1 #LI-Hybrid EEOC Statement Global Payments is an equal opportunity employer.")


def P(**kw):
    base = dict(company="Global Payments", ats_type="workday", ats_job_id="R0077282",
                title="Lead Product Manager - Genius AI Platform", location="CHARLOTTE, NORTH CAROLINA",
                description=GP_TEXT, apply_url="https://x", first_published=datetime.now(timezone.utc) - timedelta(days=1))
    base.update(kw)
    return Posting(**base)


def test_work_mode_signals():
    assert work_mode("CHARLOTTE, NORTH CAROLINA", GP_TEXT, "", True) == "hybrid"       # the tag beats the remote flag
    assert work_mode("Austin, TX", "Join us. #LI-Onsite") == "onsite"
    assert work_mode("Remote - US", "Build billing APIs.") == "remote"
    assert work_mode("New York, NY", "This is a hybrid role, in office 3 days a week.") == "hybrid"
    assert work_mode("Boston, MA", "You will work 3 days per week in the office.") == "hybrid"
    assert work_mode("Boston, MA", "On-site 5 days a week.") == "onsite"
    assert work_mode("Denver, CO", "Design hybrid cloud architectures.", "", True) == "remote"   # hybrid cloud is tech
    assert work_mode("Denver, CO", "Design hybrid cloud architectures.") == "onsite"            # single city, no remote
    assert work_mode("Boston, MA; Chicago, IL", "Billing.") == "unknown"
    assert work_mode("Austin, TX", "", "Hybrid") == "hybrid"                                   # Workday remoteType
    assert work_mode("United States", "We are a fully remote company.") == "remote"


def test_gate6_hybrid_is_not_remote(env):
    cfg = load().raw
    r, lane = validate.g6_location(P(is_remote=True), cfg)
    assert not r.passed and lane is None and "hybrid" in r.reason
    r, lane = validate.g6_location(P(location="Remote - US", description="Billing APIs.", is_remote=True), cfg)
    assert r.passed and lane == "remote" and "remote, remote" in r.evidence
    r, lane = validate.g6_location(P(location="King of Prussia, PA"), cfg)
    assert r.passed and lane == "local" and "hybrid" in r.evidence


def test_pay_status():
    assert pay_status(170000, 210000, 160000) == "meets"
    assert pay_status(140000, 160000, 160000) == "partial"
    assert pay_status(78750, 202900, 160000) == "partial"
    assert pay_status(100000, 150000, 160000) == "below"
    assert pay_status(None, None, 160000) == "unknown"
    assert pay_status(165000, None, 160000) == "meets"


def test_evidence_lists_nine_gates_in_order(env):
    row = {"evidence": json.dumps([{"gate": g, "evidence": "e" + g[0]} for g in
                                   ["1 source of record", "6 location", "3 freshness", "4 not evergreen", "7 hard filters",
                                    "8 dedup", "2 open in ATS", "5 apply link"]]), "verified_at": None}
    ev = web.evidence_view(row, drafted=False)
    assert [e["gate"].split()[0] for e in ev] == [str(n) for n in range(1, 10)]
    assert ev[8]["status"] == "skipped" and all(e["status"] == "passed" for e in ev[:8])
    with_9 = pipeline.with_gate9(row, "Workday lists the job")
    ev = web.evidence_view({"evidence": json.dumps(with_9), "verified_at": None}, drafted=True)
    assert ev[8] == {"gate": "9 revalidation", "evidence": "Workday lists the job", "status": "passed"}


def test_tailor_keeps_the_best_round(env, monkeypatch):
    from tests.test_ats_loop import GOOD, KW, MASTER
    cfg = load()
    cfg.raw["scoring"].update(ats_target=95, max_revisions=2)
    monkeypatch.setattr(ats_agent, "extract", lambda *a, **k: KW[:2] + KW[3:])
    weak = GOOD.replace("order to cash", "billing").replace("Oracle Fusion", "ERP")
    middle = GOOD.replace("Oracle Fusion", "ERP")
    versions = iter([middle, weak])          # round 1 improves, round 2 gets worse again (52 → 56 → 52)
    monkeypatch.setattr(writer, "draft", lambda *a, **k: {"markdown": weak, "highlights": [], "gap": {}})
    monkeypatch.setattr(writer, "revise", lambda current, *a, **k: {**current, "markdown": next(versions)})
    row = {"title": "Billing Solutions Architect", "company": "Acme", "description": "jd"}
    d, ats = pipeline.tailor(cfg, row, MASTER, one_page=False)
    scores = [r["score"] for r in ats["rounds"]]
    assert len(scores) == 3 and scores[1] > scores[0] == scores[2]
    assert ats["kept"] == 1 and d["markdown"] == middle and ats["final"] == scores[1]


def test_company_stats_label_scope_and_page(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    old = db.start_run("discover")
    db.upsert_posting({"key": "a", "run_id": old, "company": "Capgemini", "ats_type": "web", "title": "SA",
                       "status": "shortlisted", "fingerprint": "fa", "apply_url": "u"})
    new = db.start_run("discover")
    db.upsert_posting({"key": "b", "run_id": new, "company": "Capgemini", "ats_type": "web", "title": "SA 2",
                       "status": "filtered", "fingerprint": "fb", "apply_url": "u",
                       "ats_detail": json.dumps({"keyword_fit": 70})})
    st = db.company_stats(55, new)["Capgemini"]
    assert (st["shortlisted"], st["good"], st["run_shortlisted"], st["run_good"], st["run_stored"]) == (1, 1, 0, 1, 1)
    db.finish_run(new, "done", found=1, passed=0)
    monkeypatch.setattr(config_mod, "load", lambda: cfg)
    client = TestClient(web.create_app())
    html = client.get("/report").text + client.get("/settings").text
    assert "Shortlisted (all runs)" in html and "This run: good fits" in html


def test_role_shows_pay_mode_and_levels_link_only(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    run = db.start_run("discover")
    db.upsert_posting({"key": "gp", "run_id": run, "company": "Global Payments", "ats_type": "workday",
                       "title": "Lead Product Manager - Genius AI Platform", "location": "CHARLOTTE, NORTH CAROLINA",
                       "lane": "remote", "status": "shortlisted", "fingerprint": "fg", "combined": 80, "apply_url": "u",
                       "pay_min": 140000, "pay_max": 160000, "description": GP_TEXT})
    row = db.postings(run, "shortlisted")[0]
    data = web.role_data(cfg, db, row)
    assert data["pay_status"] == "partial" and data["work_mode"] == "hybrid"     # old row without a stored work mode
    assert data["levels_url"] and data["levels_url"].startswith("https://www.levels.fyi/companies/")
    assert not cfg["levels"]["enabled"]
    called = []
    monkeypatch.setattr(pipeline.levels, "estimate", lambda *a, **k: called.append(1) or {})
    assert pipeline.fill_pay_estimates(cfg, db, run) == 0 and not called
