"""Skills index, profile card, recency weighted scoring, and the caches."""
import json

from agent import ats_agent, ats_score, http, pipeline, profile, recruiter, validate
from agent.config import load
from agent.db import DB
from agent.models import Posting
from agent.sources import _cache, workday

MASTER = """# Miguel Chavez
Solutions Architect | Billing
## Experience
### Amdocs · Philadelphia, PA
- Designed REST API integrations between billing and Oracle Fusion Cloud ERP for Comcast Business.
### Huawei · Quito
- Led presales for IPTV platforms and closed $60M+ in contracts.
## Known Gaps
- No hands on Kubernetes.
"""

INDEX = {"hash": "x", "card": {}, "skills": [
    {"term": "REST API", "synonyms": ["REST APIs"], "kind": "skill", "recency": "current", "depth": "hands_on",
     "evidence": "Designed REST API integrations"},
    {"term": "presales", "synonyms": ["pre sales"], "kind": "skill", "recency": "older", "depth": "led",
     "evidence": "Led presales for IPTV platforms"},
]}


def test_index_drops_entries_without_master_evidence(env, monkeypatch):
    cfg = load()
    built = {"skills": INDEX["skills"] + [{"term": "Kubernetes", "synonyms": [], "kind": "tool", "recency": "current",
                                           "depth": "hands_on", "evidence": "Ran Kubernetes clusters in production"}],
             "card": {"headline": "SA", "years_total": 15, "role_families": [], "domains": [], "top_achievements": [],
                      "certifications": [], "education": [], "gaps": ["No hands on Kubernetes"]}}
    calls = []
    monkeypatch.setattr(profile, "ask_json", lambda *a, **k: calls.append(1) or built)
    p = profile.load_or_build(MASTER, env, cfg.skills, "sonnet", 60)
    assert [s["term"] for s in p["skills"]] == ["REST API", "presales"]
    assert [s["term"] for s in p["dropped"]] == ["Kubernetes"]
    assert (env / "skills_index.md").exists()
    profile.load_or_build(MASTER, env, cfg.skills, "sonnet", 60)          # same master: cached
    profile.load_or_build(MASTER + "\n- New line", env, cfg.skills, "sonnet", 60)  # changed: rebuilt
    assert len(calls) == 2


def test_supports_uses_index_not_raw_master():
    assert profile.supports("REST APIs", [], INDEX)
    assert not profile.supports("Kubernetes", [], INDEX)   # in the master, but only under Known Gaps
    kws = ats_agent.annotate([{"term": "REST API", "synonyms": [], "importance": "required"},
                              {"term": "rest api", "synonyms": [], "importance": "required"},
                              {"term": "Kubernetes", "synonyms": ["k8s"], "importance": "preferred"}], INDEX)
    assert [(k["term"], k["supported"]) for k in kws] == [("REST API", True), ("Kubernetes", False)]


def test_recency_weights_lower_old_skills(env):
    cfg = load()
    jd = "Requirements:\n- REST APIs and presales experience.\n"
    with_index = ats_score.score(jd, "Solutions Architect", MASTER, cfg.skills, cfg["search"]["target_titles"], 15,
                                 index=INDEX)
    raw = ats_score.score(jd, "Solutions Architect", MASTER, cfg.skills, cfg["search"]["target_titles"], 15)
    assert with_index.parts["required"] < raw.parts["required"]   # presales was 10+ years ago


def test_recruiter_review_is_cached(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    calls = []

    def fake_review(*a, **k):
        calls.append(1)
        return 80.0, {"summary": "ok", "dealbreaker": False, "ats_keywords": []}

    monkeypatch.setattr(recruiter, "review", fake_review)
    p = Posting(company="Acme", ats_type="greenhouse", ats_job_id="1", title="SA", location="Remote",
                description="jd", apply_url="u")
    assert pipeline.review_cached(cfg, db, p, "card", "h1")[0] == 80.0
    pipeline.review_cached(cfg, db, p, "card", "h1")
    assert len(calls) == 1
    pipeline.review_cached(cfg, db, p, "card", "h2")   # profile changed
    assert len(calls) == 2


class Resp:
    def __init__(self, status, payload=None):
        self.status_code, self._p = status, payload

    def json(self):
        return self._p

    def raise_for_status(self):
        pass


def test_workday_details_come_from_cache_on_the_next_run(env, monkeypatch):
    cfg = load()
    db = DB(cfg.db_path)
    gets = []
    monkeypatch.setattr(http, "post", lambda url, **k: Resp(200, {"total": 1, "jobPostings": [
        {"title": "Solution Architect", "externalPath": "/job/PA/SA_R1", "postedOn": "Posted Today"}]}))
    monkeypatch.setattr(http, "get", lambda url, **k: gets.append(url) or Resp(200, {"jobPostingInfo": {
        "title": "Solution Architect", "jobReqId": "R1", "location": "Philadelphia, PA", "jobDescription": "x"}}))
    c = {"name": "Acme", "host": "acme.wd1.myworkdayjobs.com", "tenant": "acme", "site": "Careers", "search": ["sa"]}
    _cache.use(db)
    workday.list_postings(c)
    workday.list_postings(c)
    assert len(gets) == 1 and _cache.stats == {"hit": 1, "miss": 1}
    _cache.use(None)


def test_gate5_reuses_the_gate2_browser_check():
    p = Posting(company="Acme", ats_type="web", ats_job_id="1", title="SA", location="", description="",
                apply_url="https://x", extra={"browser_ok": "Browser found the job and an apply action"})
    r = validate.g5_apply_link(p, use_browser=False)
    assert r.passed and "Same browser check" in r.evidence


def test_tailor_uses_keywords_stored_at_discovery(env, monkeypatch):
    cfg = load()
    monkeypatch.setattr(ats_agent, "extract", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    monkeypatch.setattr(pipeline.writer, "draft", lambda *a, **k: {"markdown": MASTER, "highlights": [], "gap": {}})
    monkeypatch.setattr(pipeline.writer, "revise", lambda current, *a, **k: current)
    row = {"title": "Solutions Architect", "company": "Acme", "description": "jd",
           "ats_keywords": json.dumps([{"term": "REST API", "synonyms": [], "importance": "required"}])}
    d, ats = pipeline.tailor(cfg, row, MASTER, False, INDEX)
    assert ats["matched"] == ["REST API"]


def test_support_match_is_not_loose():
    idx = {"skills": [{"term": "Oracle Fusion", "synonyms": [], "kind": "tool", "recency": "current", "depth": "hands_on",
                       "evidence": "x"},
                      {"term": "payments", "synonyms": ["pay"], "kind": "domain", "recency": "current",
                       "depth": "hands_on", "evidence": "x"},
                      {"term": "AI", "synonyms": [], "kind": "skill", "recency": "current", "depth": "hands_on",
                       "evidence": "x"}]}
    assert profile.supports("Oracle Fusion Cloud", [], idx)
    assert not profile.supports("Bill Pay", [], idx)
    assert not profile.supports("AI readiness assessments", [], idx)
    assert profile.supports("Payments", [], idx)


def test_meaning_changing_qualifiers_are_not_supported():
    idx = {"skills": [{"term": "network services", "synonyms": ["SD-WAN", "SASE"], "kind": "domain", "recency": "current",
                       "depth": "hands_on", "evidence": "x"},
                      {"term": "REST API", "synonyms": [], "kind": "skill", "recency": "current", "depth": "hands_on",
                       "evidence": "x"}]}
    assert not profile.supports("managed network services", [], idx)
    assert not profile.supports("IT applications management", [], idx)
    assert profile.supports("REST API integration", [], idx)
    assert profile.supports("SASE", [], idx)


def test_guard_repair_pass(env, monkeypatch):
    from agent import writer
    cfg = load()
    db = DB(cfg.db_path)
    calls = {"guard": 0}

    def guard(md, *a):
        calls["guard"] += 1
        return ("fail", ['Unsupported: "Managed network services"']) if "Managed" in md else ("pass", [])

    monkeypatch.setattr(writer, "guard", guard)
    monkeypatch.setattr(writer, "fix_unsupported", lambda d, *a: {**d, "markdown": d["markdown"].replace("Managed ", "")})
    monkeypatch.setattr(pipeline, "tailor", lambda *a, **k: ({"markdown": "# M\nManaged network services", "highlights": [],
                                                             "gap": {}}, {"final": 70.0, "keywords": []}))
    monkeypatch.setattr(pipeline, "revalidate", lambda *a, **k: (True, "ok"))
    run = db.start_run("discover")
    db.upsert_posting({"key": "k1", "run_id": run, "company": "Acme", "ats_type": "greenhouse", "title": "SA",
                       "status": "shortlisted", "fingerprint": "f1", "description": "jd", "apply_url": "u",
                       "ats_detail": {"keyword_fit": 70.0}})   # above the fit floor, so the draft stage drafts it
    cfg.raw["scoring"]["draft_min_score"] = 0          # pre-draft every role in this test
    pipeline.draft(cfg, db, run_id=run, use_browser=False, send_email=False)
    d = db.draft("k1")
    assert d["guard_status"] == "pass" and "Managed" not in d["markdown"] and calls["guard"] == 2


def test_evidence_may_skip_a_word_but_not_invent():
    master = "Senior analyst with 15+ years in telecom BSS/OSS transformation, billing and revenue management."
    ok = {"term": "Revenue management", "evidence": "15+ years in telecom BSS/OSS, billing and revenue management"}
    invented = {"term": "Kubernetes", "evidence": "15+ years in telecom Kubernetes, billing and revenue management"}
    reordered = {"term": "Billing", "evidence": "billing and revenue management in telecom BSS/OSS"}
    keep, dropped = profile._verified([ok, invented, reordered], master)
    assert [s["term"] for s in keep] == ["Revenue management"]
    assert [s["term"] for s in dropped] == ["Kubernetes", "Billing"]
