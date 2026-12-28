"""The weekly pipeline, split into two sessions to stay inside Claude Pro limits.

discover: fetch, validate (gates 1 to 8), ATS score, recruiter review, pick the shortlist with
          gate 5 (apply link). Duplicates are decided by job ID only.
draft:    revalidate (gate 9), write tailored resumes, run the accuracy guard, email the review link.
pdf:      render PDFs for the resumes you ticked on the review page, after revalidating each posting."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import hashlib

from . import ats_agent, ats_score, discovery, levels, notify, pdf, recruiter, sources, validate, writer
from . import profile as profile_mod
from .sources import _cache as detail_cache
from .config import Settings
from . import db as db_mod
from .db import DB
from . import llm
from .llm import LLMError
from .models import Posting
from .text import parse_date

log = logging.getLogger(__name__)


def model_for(cfg: Settings, task: str) -> str:
    """Model per task (claude.models in config.yaml), falling back to claude.model."""
    return (cfg["claude"].get("models") or {}).get(task) or cfg["claude"]["model"]


def _profile(cfg: Settings, master: str) -> dict:
    saved = dict(llm.CONTEXT)
    llm.CONTEXT.update(stage="setup")
    llm.CONTEXT.pop("role", None)
    try:
        return _profile_build(cfg, master)
    finally:
        llm.CONTEXT.clear()
        llm.CONTEXT.update(saved)


def _profile_build(cfg: Settings, master: str) -> dict:
    return profile_mod.load_or_build(master, cfg.db_path.parent, cfg.skills, model_for(cfg, "profile"),
                                     cfg["claude"]["timeout_seconds"])


def _master(cfg: Settings) -> str:
    path = Path(cfg["profile"]["master_resume"])
    if not path.exists():
        raise FileNotFoundError(f"Master resume not found at {path}. Check MASTER_RESUME_DIR in .env")
    return path.read_text(encoding="utf-8")


def _row(p: Posting, run_id: int, status: str, lane: str | None = None, **kw) -> dict:
    return {"key": p.key, "run_id": run_id, "company": p.company, "ats_type": p.ats_type, "ats_job_id": p.ats_job_id,
            "title": p.title, "location": p.location, "lane": lane, "apply_url": p.apply_url,
            "first_published": p.first_published.isoformat() if p.first_published else None,
            "requisition_id": p.requisition_id, "pay_min": p.pay_min, "pay_max": p.pay_max,
            "fingerprint": p.fingerprint, "description": p.description[:20000], "status": status,
            "source": getattr(p, "source", "ats") or "ats", "work_mode": p.work_mode,
            "failed_gate": None, "reason": None, **kw}   # cleared unless this run sets them


def discover(cfg: Settings, db: DB, use_browser: bool = True) -> int:
    run_id = db.start_run("discover")
    llm.CONTEXT.clear()
    llm.CONTEXT.update(stage="discover", run_id=run_id)
    master = _master(cfg)
    prof = _profile(cfg, master)        # compact views; the full master is not sent to scoring or the recruiter
    card = profile_mod.card_text(prof)
    detail_cache.use(db, cfg["scoring"].get("detail_cache_days", 14))
    found: dict[str, Posting] = {}
    errors = []
    total = len(cfg["companies"])
    for n, company in enumerate(cfg["companies"], 1):
        t0 = time.monotonic()
        try:
            got = sources.fetch_company(company, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
            for p in got:
                found.setdefault(p.key, p)
            log.info("[%d/%d] %s: %d postings in %.0fs", n, total, company["name"], len(got), time.monotonic() - t0)
        except Exception as e:  # one broken board must not stop the run
            log.warning("[%d/%d] %s failed: %s", n, total, company["name"], e)
            errors.append(f"{company['name']}: {e}")
    disc = cfg.get("discovery", {}) or {}
    leads, serp = discovery.serpapi_leads([] if disc.get("serpapi_paused") else disc.get("serpapi_queries", []))
    serp["paused"] = bool(disc.get("serpapi_paused"))
    serp["new"] = serp["already_crawled"] = 0
    for p in leads:
        if p.key in found:          # the company crawl already had it; Google Jobs confirms it
            found[p.key].source = "both"
            serp["already_crawled"] += 1
        else:                       # only Google Jobs found it: a company outside the configured list, or a missed role
            found[p.key] = p
            serp["new"] += 1
    if serp["enabled"]:
        log.info("SerpApi: %d new roles, %d already found by the company crawl", serp["new"], serp["already_crawled"])

    relevant = [p for p in found.values() if validate.relevant(p, cfg.raw)]
    log.info("Found %d postings, %d with target titles", len(found), len(relevant))
    decided = db.decided_keys()
    seen: set[str] = set()
    candidates: list[tuple[Posting, str, list]] = []
    known_companies = db.companies_seen()
    # Location first, before anything is saved: roles abroad or elsewhere in the US are counted, not stored.
    # Special cases (remote but not open to the home state, remote with no US location) are still stored with
    # their reason by gate 6 below.
    skipped = {"total": 0, "non_us": 0, "out_of_area": 0, "old_unread": 0, "by_company": {}}
    kept = []
    for p in relevant:
        kind = location_skip(p, cfg.raw)
        if kind:
            skipped["total"] += 1
            skipped[kind] += 1
            skipped["by_company"][p.company] = skipped["by_company"].get(p.company, 0) + 1
            continue
        kept.append(p)
    db.cache_put(f"run:{run_id}:location_skipped", skipped)
    top = sorted(skipped["by_company"].items(), key=lambda x: -x[1])[:8]
    log.info("Location: %d roles skipped before saving (%d outside the US, %d elsewhere in the US, %d older than 30 "
             "days and not read); most from %s", skipped["total"], skipped["non_us"], skipped["out_of_area"],
             skipped["old_unread"], ", ".join(f"{c} {n}" for c, n in top) or "none")
    for p in kept:
        first_seen, baseline = db.note_seen(p.key, p.company, baseline=p.company not in known_companies)
        if not p.first_published:
            # The site shows no posting date. Use the day the agent first saw the job. Jobs already listed on the
            # first crawl of a company have an unknown age, so they are recorded as a baseline and never shown.
            if baseline:
                db.upsert_posting(_row(p, run_id, "filtered", failed_gate="3 freshness",
                                       reason="Already listed when the agent first crawled this site, which shows no "
                                              "posting dates, so its age is unknown. New roles show from the next run."))
                continue
            p.first_published = parse_date(first_seen)
            p.extra["date_source"] = "first_seen"
        reposts = db.note_requisition(p.company, p.requisition_id, p.ats_job_id) if validate.real_requisition(p.requisition_id) else 1
        results, lane = validate.local_gates(p, cfg.raw, reposts, decided, seen)
        last = results[-1]
        if not last.passed:
            db.upsert_posting(_row(p, run_id, "filtered", failed_gate=last.gate, reason=last.reason, evidence=last.evidence))
            continue
        seen.add(p.key)
        candidates.append((p, lane, results))
    log.info("Job details: %d reused from cache, %d fetched", detail_cache.stats["hit"], detail_cache.stats["miss"])

    # ATS score (free, rule based, against the skills index) before the live open check, so the slower
    # check and the recruiter only run for roles above the floor.
    scored = []
    for p, lane, results in candidates:
        a = ats_score.score(p.description, p.title, master, cfg.skills, cfg["search"]["target_titles"],
                            cfg["profile"]["years_experience"], index=prof)
        scored.append((a.score, p, lane, results, a))
    scored.sort(key=lambda x: x[0], reverse=True)
    top_n = int(cfg["scoring"].get("recruiter_top_n", 0) or 0)   # 0 = review every role that reaches this point
    fit_floor = float(cfg["scoring"].get("fit_floor", 0) or 0)
    w = cfg["scoring"]["weights"]
    ranked = []
    reviewed = 0
    for ats, p, lane, results, a in scored:
        detail = {"matched": a.matched, "missing": a.missing, "parts": a.parts}
        if ats < cfg["scoring"]["ats_floor"]:
            db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate="score", reason=f"ATS score {ats} below floor",
                                   ats_score=ats, ats_detail=detail))
            continue
        r2 = validate.g2_open(p, use_browser=use_browser)
        if not r2.passed:
            db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate=r2.gate, reason=r2.reason,
                                   ats_score=ats, ats_detail=detail))
            continue
        results = [*results, r2]
        rec, rec_detail, keywords = None, None, None
        if not top_n or reviewed < top_n:
            reviewed += 1
            llm.CONTEXT["role"] = f"{p.company} · {p.title}"
            try:
                rec, rec_detail = review_cached(cfg, db, p, card, prof["hash"])
                keywords = ats_agent.annotate(rec_detail.get("ats_keywords") or [], prof) or None
            except LLMError as e:
                log.warning("Recruiter review failed for %s: %s", p.key, e)
        if rec_detail and rec_detail.get("dealbreaker"):
            db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate="recruiter dealbreaker",
                                   reason=rec_detail.get("dealbreaker_reason", ""), ats_score=ats, ats_detail=detail,
                                   recruiter_score=rec, recruiter_detail=rec_detail))
            continue
        p.extra["ats_keywords"] = keywords
        fit = keyword_fit(p.title, keywords, master)
        if fit is not None:
            # The posting's own keywords are known: score against them (what a real ATS does), not the fixed
            # vocabulary. This is the honest ceiling the resume loop can reach without inventing anything.
            detail = {**detail, "rule_score": ats, "keyword_fit": fit["score"], "kw_matched": fit["matched"],
                      "kw_missing": fit["missing"]}
            ats = fit["score"]
        if fit_floor:
            # Only roles with an honest, keyword based fit can be shortlisted. The rule score alone runs high
            # (it only checks which of the candidate's skills appear), so a role without the posting's own
            # keywords would outrank properly checked roles.
            if fit is None:
                db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate="fit check",
                                       reason="No keyword based fit check (recruiter review missing or failed)",
                                       ats_score=ats, ats_detail=detail, recruiter_score=rec, recruiter_detail=rec_detail))
                continue
            if fit["score"] < fit_floor:
                db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate="fit floor",
                                       reason=f"Keyword fit {fit['score']}% is below the {fit_floor:g}% floor",
                                       ats_score=ats, ats_detail=detail, recruiter_score=rec, recruiter_detail=rec_detail,
                                       ats_keywords=keywords))
                continue
        combined = round(w["ats"] * ats + w["recruiter"] * (rec if rec is not None else ats * 0.9), 1)
        ranked.append((combined, p, lane, results, ats, detail, rec, rec_detail))
    ranked.sort(key=lambda x: x[0], reverse=True)

    # Shortlist: walk the ranking, gate 5 on each pick. Every job ID competes on score; duplicates were already
    # removed by job ID at gate 8, so several roles from the same company can make a list.
    # scoring.max_per_company (0 = no limit) can still cap a company if a list ever fills with one employer.
    picked = {lane: [] for lane in cfg["search"]["lanes"]}
    companies = {lane: {} for lane in cfg["search"]["lanes"]}
    per_company = int(cfg["scoring"].get("max_per_company", 0) or 0)
    for combined, p, lane, results, ats, detail, rec, rec_detail in ranked:
        size = cfg["search"]["lanes"][lane]["size"]
        base = dict(ats_score=ats, ats_detail=detail, recruiter_score=rec, recruiter_detail=rec_detail, combined=combined,
                    ats_keywords=p.extra.get("ats_keywords"))
        if len(picked[lane]) >= size:
            db.upsert_posting(_row(p, run_id, "passed", lane, **base))
            continue
        if per_company and companies[lane].get(p.company, 0) >= per_company:
            db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate="8 dedup",
                                   reason=f"Company limit of {per_company} reached at {p.company} in this lane", **base))
            continue
        r5 = validate.g5_apply_link(p, use_browser=use_browser)
        if not r5.passed:
            db.upsert_posting(_row(p, run_id, "filtered", lane, failed_gate=r5.gate, reason=r5.reason, **base))
            continue
        evidence = [{"gate": r.gate, "evidence": r.evidence} for r in [*results, r5]]
        verified_via = next((r.evidence.split(":")[0] for r in results if r.gate.startswith("2")), "")
        db.upsert_posting(_row(p, run_id, "shortlisted", lane, evidence=evidence, verified_via=verified_via,
                               verified_at=db_now(), **base))
        picked[lane].append(p)
        companies[lane][p.company] = companies[lane].get(p.company, 0) + 1
    total = sum(len(v) for v in picked.values())
    fill_pay_estimates(cfg, db, run_id)
    db.finish_run(run_id, "done", found=len(found), passed=total, note="; ".join(errors), serpapi=serp)
    log.info("Shortlisted %s", {k: len(v) for k, v in picked.items()})
    return run_id


def fill_pay_estimates(cfg: Settings, db: DB, run_id: int) -> int:
    """Levels.fyi pay estimate for each shortlisted role: additional information only, after all gates and scores."""
    if not cfg.get("levels", {}).get("enabled", True):
        return 0
    by_name = {c["name"]: c for c in cfg.get("companies_all") or cfg["companies"]}
    n = 0
    for r in db.postings(run_id, "shortlisted"):
        est = levels.estimate(db, r["company"], r["title"], by_name.get(r["company"]))
        db.set_pay_estimate(r["key"], est)
        n += est["status"] == "ok"
    log.info("Levels.fyi pay estimates: %d roles with data", n)
    return n


def keyword_fit(title: str, keywords: list[dict] | None, master: str) -> dict | None:
    """Best honest ATS match for a posting: its own keywords (from the recruiter review) that the skills index
    supports, plus title alignment from the master resume. None when the posting has no keywords yet."""
    if not keywords:
        return None
    chk = ats_agent.score("", title, keywords, master)
    supported = [k["term"] for k in keywords if k.get("supported")]
    return {"score": chk.ceiling, "matched": supported,
            "missing": [k["term"] for k in keywords if not k.get("supported")]}


def review_cached(cfg: Settings, db: DB, p: Posting, card: str, profile_hash: str) -> tuple[float, dict]:
    """Recruiter review, reused while the job text, the profile and the model are unchanged."""
    model = model_for(cfg, "recruiter")
    key = "recruiter:" + hashlib.sha256("|".join([model, profile_hash, p.title, p.company, p.description]).encode()).hexdigest()[:24]
    hit = db.cache_get(key)
    if hit:
        return hit["score"], hit["detail"]
    score, detail = recruiter.review(p.title, p.company, p.description, card, model, cfg["claude"]["timeout_seconds"])
    db.cache_put(key, {"score": score, "detail": detail})
    return score, detail


def db_now() -> str:
    from .db import now
    return now()


def _posting_from_row(row) -> Posting:
    from .text import parse_date
    extra = {}
    if row["ats_type"] in ("greenhouse", "lever", "ashby"):
        extra["slug"] = _slug_for(row)
    p = Posting(company=row["company"], ats_type=row["ats_type"], ats_job_id=row["ats_job_id"], title=row["title"],
                location=row["location"], description=row["description"] or "", apply_url=row["apply_url"],
                first_published=parse_date(row["first_published"]), requisition_id=row["requisition_id"], extra=extra)
    return p


def _slug_for(row) -> str:
    import re
    m = re.search(r"for=([^&]+)|lever\.co/([^/]+)|ashbyhq\.com/([^/]+)", row["apply_url"] or "")
    return next((g for g in (m.groups() if m else []) if g), "")


def with_gate9(row, evidence: str) -> list[dict]:
    """The posting's stored gate evidence with the gate 9 result (re-check before drafting) added or replaced."""
    try:
        ev = json.loads(row["evidence"] or "[]")
    except (TypeError, ValueError):
        ev = []
    ev = [e for e in ev if isinstance(e, dict) and not str(e.get("gate", "")).startswith("9")]
    return [*ev, {"gate": "9 revalidation", "evidence": evidence or "still open"}]


def revalidate(row, cfg: Settings, use_browser: bool = True) -> tuple[bool, str]:
    """Gate 9: re-run gates 2 and 5 right before publishing and before any PDF."""
    if row["ats_type"] == "workday":
        good, ev = validate.browser.page_check(row["apply_url"], row["title"], row["requisition_id"]) if use_browser \
            else (True, "browser check skipped")
        return good, ev
    p = _posting_from_row(row)
    r2 = validate.g2_open(p, use_browser=use_browser)
    if not r2.passed:
        return False, r2.reason
    r5 = validate.g5_apply_link(p, use_browser=use_browser)  # reuses the gate 2 browser load for career sites
    return r5.passed, (r5.evidence or r5.reason)


def recheck(cfg: Settings, db: DB, run_id: int | None = None, use_browser: bool = True,
            retry_wait: float = 20.0) -> tuple[int, list[dict]]:
    """Daily check that the latest shortlist is still open (gate 9 again; no Claude usage). A role is only marked
    closed when two checks a short while apart both fail, so a slow page or a blip does not hide a live role.
    Returns (roles checked, roles marked closed)."""
    run = db.last_run("discover") if run_id is None else None
    run_id = run_id or (run["id"] if run else None)
    if not run_id:
        return 0, []
    rows = db.postings(run_id, "shortlisted")
    closed = []
    for row in rows:
        try:
            good, ev = revalidate(row, cfg, use_browser)
            if not good:
                time.sleep(retry_wait)
                good, ev = revalidate(row, cfg, use_browser)
        except Exception as e:  # network or browser trouble: unknown, leave the role as it is
            log.warning("Recheck could not check %s, %s: %s", row["company"], row["title"], e)
            continue
        if good:
            db.update_posting(row["key"], verified_at=db_now())
            log.info("Still open: %s, %s", row["company"], row["title"])
        else:
            day = db_now()[:10]
            db.update_posting(row["key"], status="filtered", failed_gate="closed after shortlist",
                              reason=f"Closed or removed, found by the daily recheck on {day}: {ev}")
            log.info("Closed: %s, %s (%s)", row["company"], row["title"], ev)
            closed.append({"company": row["company"], "title": row["title"], "reason": ev})
    return len(rows), closed


def predraft_reason(cfg: Settings, db: DB, row) -> str | None:
    """Why the scheduled draft stage leaves this role for later (None means draft it now). Drafting is most of the
    Claude spend, so only roles the recruiter would send and that score at or above draft_min_score are drafted
    ahead of time; the rest are drafted when you approve them. Skip roles are never drafted unless approved."""
    dec = db.decision(row["fingerprint"])
    decision = dec["decision"] if dec else None
    if decision == "approved":
        return None
    if decision in ("reject", "not_applicable", "applied", "later"):
        return f"marked {decision.replace('_', ' ')}"
    threshold = float(cfg["scoring"].get("draft_min_score", 70) or 0)
    try:
        rec = json.loads(row["recruiter_detail"] or "null") or {}
    except (TypeError, ValueError):
        rec = {}
    v = recruiter.verdict(rec, row["recruiter_score"])
    if v in ("skip", "borderline"):          # no review at all (unknown) goes by the score alone
        return f"recruiter verdict {v}; drafted when you approve it"
    if (row["combined"] or 0) < threshold:
        return f"score {row['combined'] or 0:.0f} is under {threshold:g}; drafted when you approve it"
    return None


def fit_floor_reason(cfg: Settings, row) -> str | None:
    """Safety net for the discover fit floor: never spend Claude usage on a role whose honest keyword fit is unknown
    or below the floor."""
    fit_floor = float(cfg["scoring"].get("fit_floor", 0) or 0)
    if not fit_floor:
        return None
    fit = _keyword_fit_of(row)
    if fit is None or fit < fit_floor:
        return ("No keyword based fit check; not drafted" if fit is None
                else f"Keyword fit {fit}% is below the {fit_floor:g}% floor; not drafted")
    return None


def draft_role(cfg: Settings, db: DB, row, run_id: int, master: str, prof: dict, use_browser: bool = True) -> dict:
    """Tailors, checks and saves one resume. Returns {"ok", "status", "findings", "reason"}."""
    key = row["key"]
    reason = fit_floor_reason(cfg, row)
    if reason:
        db.update_posting(key, status="filtered", failed_gate="fit floor", reason=reason)
        return {"ok": False, "reason": reason, "status": None, "findings": []}
    llm.CONTEXT["role"] = f"{row['company']} · {row['title']}"
    good, ev = revalidate(row, cfg, use_browser)
    if not good:
        db.update_posting(key, status="filtered", failed_gate="9 revalidation", reason=ev)
        return {"ok": False, "reason": f"The posting looks closed now ({ev})", "status": None, "findings": []}
    db.update_posting(key, verified_at=db_now(), evidence=with_gate9(row, ev))
    ats = None
    try:
        one_page = pdf.pick_template(row["company"], cfg.raw) != "executive_two_page"
        d, ats = tailor(cfg, row, master, one_page, prof)
        status, findings = writer.guard(d["markdown"], master, model_for(cfg, "guard"), cfg["claude"]["timeout_seconds"])
        if status == "fail" and cfg["scoring"].get("guard_repair", True):
            # One repair pass: rewrite only the flagged lines in the master's words, then check again.
            log.info("    Accuracy guard flagged %d lines; repairing once", len(findings))
            fixed = writer.fix_unsupported(d, findings, master, model_for(cfg, "writer"),
                                           cfg["claude"]["timeout_seconds"], one_page)
            status2, findings2 = writer.guard(fixed["markdown"], master, model_for(cfg, "guard"),
                                              cfg["claude"]["timeout_seconds"])
            if len(findings2) < len(findings):
                d, status, findings = {**d, **fixed}, status2, findings2
                if ats is not None:
                    chk = ats_agent.score(d["markdown"], row["title"], ats.get("keywords", []), master)
                    ats.update(final=chk.score, matched=chk.matched, repaired=True)
    except LLMError as e:
        log.warning("Draft failed for %s: %s", key, e)
        d, status, findings = {"markdown": "", "highlights": [], "gap": {}}, "fail", [str(e)]
    db.save_draft(key, run_id, d["markdown"], d.get("highlights", []), d.get("gap", {}), status, findings,
                  ats_score=ats["final"] if ats else None, ats_detail=ats)
    try:                                   # remember which master version this resume was drafted from
        from . import master_store
        vid = master_store.current_version(db, Path(cfg["profile"]["master_resume"]), master)
        with db.conn() as c:
            c.execute("UPDATE draft SET master_version=? WHERE key=?", (vid, key))
    except Exception:
        log.exception("Could not record the master version for %s", key)
    ok = bool(d["markdown"])
    return {"ok": ok, "status": status, "findings": findings, "ats": ats["final"] if ats else None,
            "reason": None if ok else (findings[0] if findings else "The draft failed")}


def draft_one(cfg: Settings, db: DB, key: str, use_browser: bool = True) -> dict:
    """Drafts one role on demand (when you approve a role that was not drafted ahead of time)."""
    row = db.posting(key)
    if not row:
        return {"ok": False, "reason": "Unknown role"}
    saved = dict(llm.CONTEXT)
    llm.CONTEXT.clear()
    llm.CONTEXT.update(stage="draft", run_id=row["run_id"])
    try:
        master = _master(cfg)
        return draft_role(cfg, db, row, row["run_id"], master, _profile(cfg, master), use_browser)
    finally:
        llm.CONTEXT.clear()
        llm.CONTEXT.update(saved)


def draft(cfg: Settings, db: DB, run_id: int | None = None, use_browser: bool = True, send_email: bool = True) -> int:
    run = db.last_run("discover") if run_id is None else None
    run_id = run_id or (run["id"] if run else None)
    if not run_id:
        raise RuntimeError("No discover run found. Run `discover` first.")
    llm.CONTEXT.clear()
    llm.CONTEXT.update(stage="draft", run_id=run_id)
    master = _master(cfg)
    prof = _profile(cfg, master)
    rows = db.postings(run_id, "shortlisted")
    reuse = cfg["scoring"].get("reuse_drafts", True)
    kept = waiting = 0
    for n, row in enumerate(rows, 1):
        done = db.draft(row["key"])
        if done and done["markdown"] and done["guard_status"] == "pass" and (done["run_id"] == run_id or reuse):
            # A resume already tailored for this exact posting (same job ID) that passed the accuracy check is
            # reused, so a role shortlisted again next week costs no Claude usage. Your edits are kept too.
            if done["run_id"] != run_id:
                with db.conn() as c:
                    c.execute("UPDATE draft SET run_id=? WHERE key=?", (run_id, row["key"]))
                log.info("[%d/%d] %s, %s: reusing the draft from run %s", n, len(rows), row["company"], row["title"], done["run_id"])
            else:
                log.info("[%d/%d] %s, %s: already drafted and passed, skipping", n, len(rows), row["company"], row["title"])
            kept += 1
            continue
        floor = fit_floor_reason(cfg, row)
        if floor:
            log.info("[%d/%d] %s, %s: skipped, %s", n, len(rows), row["company"], row["title"], floor)
            db.update_posting(row["key"], status="filtered", failed_gate="fit floor", reason=floor)
            continue
        why = predraft_reason(cfg, db, row)
        if why:
            log.info("[%d/%d] %s, %s: not drafted now (%s)", n, len(rows), row["company"], row["title"], why)
            waiting += 1
            continue
        t0 = time.monotonic()
        log.info("[%d/%d] Drafting %s, %s", n, len(rows), row["company"], row["title"])
        res = draft_role(cfg, db, row, run_id, master, prof, use_browser)
        if res["status"] is None:
            log.info("[%d/%d] %s, %s: skipped, %s", n, len(rows), row["company"], row["title"], res["reason"])
            continue
        log.info("[%d/%d] Done in %.1f min: ATS %s, accuracy guard %s", n, len(rows), (time.monotonic() - t0) / 60,
                 f"{res['ats']:.0f}%" if res.get("ats") is not None else "n/a", res["status"])
        kept += 1
        if any("usage limit" in f for f in res["findings"]):
            log.warning("Stopping: Claude usage limit reached. Run draft again later; finished roles are kept.")
            return kept
    if waiting:
        log.info("%d roles wait for your decision; approving one drafts it on the review page", waiting)
    if send_email:
        notify.send_ready(cfg, db, run_id)
    return kept


def location_skip(p: Posting, cfg: dict) -> str | None:
    """'non_us' or 'out_of_area' when the role is clearly outside every lane, 'old_unread' for Workday listings
    already 30+ days old (details never loaded), else None (the role goes through all gates and is saved)."""
    if p.extra.get("skipped_detail"):
        return "old_unread"
    r6, _ = validate.g6_location(p, cfg)
    if r6.passed:
        return None
    if r6.reason.startswith("Outside the United States"):
        return "non_us"
    if r6.reason.startswith("Outside the search area"):
        return "out_of_area"
    return None


def _keyword_fit_of(row) -> float | None:
    """The honest keyword fit stored at discover time, or None when the role never got the keyword check."""
    try:
        detail = json.loads(row["ats_detail"]) if row["ats_detail"] else {}
    except (TypeError, ValueError):
        return None
    fit = detail.get("keyword_fit") if isinstance(detail, dict) else None
    return float(fit) if fit is not None else None


def tailor(cfg: Settings, row, master: str, one_page: bool, prof: dict | None = None) -> tuple[dict, dict]:
    """Writer and ATS agent loop: draft, score against the job's ATS keywords, revise until the target is met,
    the best honest score (ceiling) is reached, or the revision budget runs out."""
    model, timeout = model_for(cfg, "writer"), cfg["claude"]["timeout_seconds"]
    target = float(cfg["scoring"].get("ats_target", 80))
    max_rev = min(int(cfg["scoring"].get("max_revisions", 2)), 2)      # never more than 3 rounds in all
    prof = prof or {"skills": [], "card": {}, "hash": ""}
    stored = json.loads(row["ats_keywords"]) if "ats_keywords" in row.keys() and row["ats_keywords"] else None
    # Keywords usually come from the discovery recruiter call; re-check support against the current index.
    keywords = (ats_agent.annotate(stored, prof) if stored
                else ats_agent.extract(row["title"], row["description"], prof, model_for(cfg, "ats"), timeout))
    supported = [k["term"] for k in keywords if k.get("supported")]
    # The four highlight boxes must prove the job's must haves: required keywords the master supports come first.
    musts = ([k["term"] for k in keywords if k.get("supported") and k.get("importance") == "required"]
             or supported)
    d = writer.draft(row["title"], row["company"], row["description"], master, model, timeout,
                     one_page=one_page, keywords=supported, must_haves=musts)
    rounds, best, stop = [], None, None
    for i in range(max_rev + 1):
        chk = ats_agent.score(d["markdown"], row["title"], keywords, master)
        layout = (writer.structure_findings(d["markdown"], one_page) + writer.style_findings(d["markdown"])
                  + writer.highlight_findings(d.get("highlights", []), row["title"], master))
        rounds.append({"round": i, "score": chk.score, "missing": chk.missing_supported, "layout": layout})
        log.info("    ATS round %d: %.0f%% (ceiling %.0f%%), %d supported keywords missing, %d layout notes",
                 i, chk.score, chk.ceiling, len(chk.missing_supported), len(layout))
        # Keep the best round: a draft with no layout problems first, then the highest score (earliest on a tie).
        rank = (not layout, chk.score)
        if best is None or rank > best[0]:
            best = (rank, i, d, chk, layout)
        goal = min(target, chk.ceiling)
        stop = ("target met" if chk.score >= goal and not layout and chk.score >= target else
                "best honest score reached" if chk.score >= goal and not layout else
                "no supported keywords left to add" if not chk.missing_supported and not layout else
                "the ceiling is below the target" if chk.ceiling < target and not layout else
                "the last round did not improve the score" if i and chk.score <= rounds[-2]["score"] and not layout else
                "round limit" if i == max_rev else None)
        if stop:
            break
        d = writer.revise(d, row["title"], row["company"], row["description"], master, model, timeout, one_page,
                          chk.missing_supported if chk.score < goal else [], layout, must_haves=musts)
    _, kept, d, chk, layout = best
    if kept != len(rounds) - 1:
        log.info("    Keeping round %d (%.0f%%), the best of %d rounds", kept, chk.score, len(rounds))
    d["highlights"] = writer.fix_highlights(d.get("highlights", []), row["title"], master)
    status = ("met" if chk.score >= target else "ceiling" if chk.score >= chk.ceiling - 2 else "below")
    return d, {"final": chk.score, "target": target, "ceiling": chk.ceiling, "status": status, "rounds": rounds, "kept": kept, "stopped": stop,
               "keywords": keywords,
               "matched": chk.matched, "missing_supported": chk.missing_supported,
               "missing_unsupported": chk.missing_unsupported, "layout": layout}


def build_pdf(cfg: Settings, db: DB, key: str, use_browser: bool = True) -> tuple[bool, str, str]:
    """Builds the PDF for one role: accuracy status, gate 9 re-check, render. Returns (ok, path or reason, hash of the
    resume version used). Records the result on the role's decision row."""
    row = db.posting(key)
    if not row:
        return False, "Unknown role", ""
    dr = db.draft(key)
    md, status, _ = db_mod.effective(dr)
    h = db_mod.md_hash(md, dr["highlights"] if dr else "")
    if not md:
        reason = "No tailored resume yet; run the draft stage"
        db.set_decision(row["fingerprint"], key, pdf_status=f"blocked: {reason}")
        return False, reason, h
    if not db_mod.pdf_ready(status):
        reason = "The accuracy check flagged this resume; fix it or run Recheck accuracy"
        db.set_decision(row["fingerprint"], key, pdf_status=f"blocked: {reason}")
        return False, reason, h
    good, ev = revalidate(row, cfg, use_browser)
    if not good:
        reason = f"The posting looks closed now ({ev})"
        db.set_decision(row["fingerprint"], key, pdf_status=f"blocked: {reason}")
        return False, reason, h
    template = pdf.pick_template(row["company"], cfg.raw)
    safe = "".join(ch for ch in f"{row['company']}_{row['title']}" if ch.isalnum() or ch in " _").replace(" ", "")
    path = cfg.output_dir / f"MiguelChavezLopez_{safe}.pdf"
    pages = pdf.render(md, path, template, json.loads(dr["highlights"] or "[]"))
    budget = pdf.PAGE_BUDGET.get(template, 2)
    if pages > budget:
        log.warning("%s runs %d pages, over the %d page budget for %s", path.name, pages, budget, template)
    db.set_decision(row["fingerprint"], key, pdf_status="built", pdf_path=str(path), pdf_hash=h)
    log.info("Built %s (%d pages, %s)", path.name, pages, template)
    return True, str(path), h


def make_pdfs(cfg: Settings, db: DB, use_browser: bool = True) -> list[str]:
    """Renders every ticked or approved resume whose PDF is not built yet (command line). Returns written paths."""
    with db.conn() as c:
        keys = [r["key"] for r in c.execute("SELECT key FROM decision WHERE (pdf = 1 OR decision = 'approved') "
                                              "AND (pdf_status IS NULL OR pdf_status != 'built')").fetchall()]
    out = []
    for key in keys:
        ok, result, _ = build_pdf(cfg, db, key, use_browser)
        if ok:
            out.append(result)
    return out
