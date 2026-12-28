"""Local review page at http://localhost:8787 (bound to your Mac only)."""
from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import markdown
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import config as config_mod
from . import db as db_mod
from . import levels, pdf, pipeline, recruiter, resume_diff, validate, writer
from .jobs import PdfQueue
from . import linkedin, master_store, user_settings
from .text import US_STATES, mentions_state, pay_status, work_mode
from .db import DB

log = logging.getLogger(__name__)
_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=select_autoescape(["html"]))
_master_cache: dict = {}


def master_path(cfg) -> Path:
    return Path(cfg["profile"]["master_resume"])


def master_state(cfg, db: DB, d) -> dict:
    """Whether a draft was made from an older master: the changed sections, and whether a quick update covers them."""
    if not d or not (d["markdown"] or ("edited_markdown" in d.keys() and d["edited_markdown"])):
        return {"stale": [], "quick": False}
    titles = master_store.stale_sections(db, d["master_version"] if "master_version" in d.keys() else None)
    labels = sorted({t.split("(")[0].strip().title() for t in titles})
    return {"stale": labels, "quick": master_store.is_quick(titles)}


def master_text(cfg) -> str:
    """The master resume, re-read when the file changes."""
    path = Path(cfg["profile"]["master_resume"])
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return ""
    if _master_cache.get("mtime") != mtime:
        _master_cache.update(mtime=mtime, text=path.read_text(encoding="utf-8"))
    return _master_cache["text"]


def pdf_state(db: DB, key: str, dec, md: str, highlights: str | None) -> dict:
    """none, queued, building, ready, outdated or failed, for the PDF of one role."""
    job = db.latest_job(key)
    if job and job["status"] in ("queued", "building"):
        return {"state": job["status"], "job": job["id"]}
    built = dec and dec["pdf_status"] == "built" and dec["pdf_path"] and Path(dec["pdf_path"]).exists()
    if job and job["status"] == "failed":
        return {"state": "failed", "job": job["id"], "error": job["error"] or "The build failed"}
    if built:
        h = dec["pdf_hash"] if "pdf_hash" in dec.keys() else None
        outdated = bool(h) and h != db_mod.md_hash(md, highlights)
        return {"state": "outdated" if outdated else "ready", "job": job["id"] if job else None}
    if dec and (dec["pdf_status"] or "").startswith("blocked"):
        return {"state": "failed", "error": dec["pdf_status"].split(":", 1)[-1].strip()}
    return {"state": "none"}


def draft_state(db: DB, key: str, has_draft: bool) -> dict:
    """none, queued, drafting or failed, for an on demand draft."""
    job = db.latest_job(key, "draft")
    if job and job["status"] in ("queued", "building"):
        return {"state": "drafting" if job["status"] == "building" else "queued", "job": job["id"]}
    if job and job["status"] == "failed" and not has_draft:
        return {"state": "failed", "job": job["id"], "error": job["error"] or "The draft failed"}
    return {"state": "none"}


def run_health(cfg, run) -> list[dict]:
    """Warnings for the Review page: a stage of this run where over 10% of Claude calls failed, or calls returned no
    tokens at all (for example run 11 Discover: 60 calls, 0 tokens)."""
    if not run:
        return []
    from . import usage
    rows = [e for e in usage.load(config_mod.DATA_DIR / "llm_usage.jsonl", 60) if e.get("run_id") == run["id"]]
    out = []
    for stage in sorted({usage._stage(e) for e in rows}):
        es = [e for e in rows if usage._stage(e) == stage]
        failed = sum(1 for e in es if not e.get("ok", True))
        tokens = sum(e.get("input_tokens", 0) + e.get("output_tokens", 0) + e.get("cache_read_tokens", 0) for e in es)
        if es and (failed / len(es) > 0.10 or tokens == 0):
            out.append({"stage": stage.title(), "calls": len(es), "failed": failed, "tokens": tokens,
                        "pct": round(failed / len(es) * 100)})
    return out


def serpapi_streak(db: DB, runs: int = 3) -> bool:
    """True when SerpApi was on and produced no usable (readable) leads in each of the last three discover runs."""
    with db.conn() as c:
        rows = c.execute("SELECT serpapi FROM run WHERE stage='discover' AND serpapi IS NOT NULL ORDER BY id DESC LIMIT ?",
                         (runs,)).fetchall()
    reps = []
    for r in rows:
        try:
            reps.append(json.loads(r["serpapi"]))
        except (TypeError, ValueError):
            return False
    return len(reps) == runs and all(x.get("enabled") and not x.get("paused") and not x.get("readable") for x in reps)


def review_of(cfg, db: DB, key: str, md: str, findings: list) -> dict:
    if not md:
        return {"sections": [], "counts": {"changes": 0, "to_review": 0, "verify": 0, "unchanged": 0}}
    return resume_diff.compare(md, master_text(cfg), findings, db.review_state(key))


def place_of(row, cfg) -> str:
    """Group name for the tree: the configured place the posting is in, else the first city in its location."""
    loc = row["location"] or ""
    low = loc.lower()
    lanes = cfg["search"]["lanes"]
    for pl in lanes["local"]["places"]:
        if pl.lower() in low:
            return pl
    if row["lane"] == "remote":
        return "Remote, United States"
    spec = validate.far_spec(cfg)
    for pl in validate.far_places(spec):
        if pl.lower() in low:
            return "New York City" if pl.lower() in ("new york", "manhattan", "brooklyn") else pl
    for st in spec.get("states") or spec.get("far_states") or []:
        if mentions_state(loc, st):
            return US_STATES.get(st, st).title()
    first = loc.split(";")[0].split(",")[0].strip()
    return first or "Location not listed"


GATES = {1: "1 source of record", 2: "2 open in ATS", 3: "3 freshness", 4: "4 not evergreen", 5: "5 apply link",
         6: "6 location", 7: "7 hard filters", 8: "8 dedup", 9: "9 revalidation"}


def evidence_view(r, drafted: bool) -> list[dict]:
    """All nine gates in numeric order. A gate with no stored result says skipped and why."""
    try:
        stored = json.loads(r["evidence"] or "[]")
    except (TypeError, ValueError):
        stored = []
    by_num = {}
    for e in stored if isinstance(stored, list) else []:
        g = str(e.get("gate", "")) if isinstance(e, dict) else ""
        num = g.split(" ", 1)[0]
        if num.isdigit():
            by_num[int(num)] = {"gate": g, "evidence": e.get("evidence") or "", "status": "passed"}
    out = []
    for n, name in GATES.items():
        if n in by_num:
            out.append(by_num[n])
            continue
        if n == 9:
            why = (f"re-checked on {(r['verified_at'] or '')[:10]} before drafting; details are only kept from now on"
                   if drafted and r["verified_at"] else "runs right before the resume is drafted and before each PDF")
            out.append({"gate": name, "evidence": why, "status": "passed" if drafted else "skipped"})
        else:
            out.append({"gate": name, "evidence": "not recorded for this role", "status": "skipped"})
    return out


def mode_of(r) -> str:
    """Stored work mode, or worked out from the stored text for roles saved before work mode existed."""
    stored = r["work_mode"] if "work_mode" in r.keys() else None
    return stored or work_mode(r["location"] or "", r["description"] or "", "", r["lane"] == "remote")


def levels_link(cfg, company: str, title: str) -> str | None:
    """Levels.fyi page for the role's job family, or None when the title maps to no family."""
    fam = levels.family_for(title)
    if not fam:
        return None
    co = next((c for c in cfg.get("companies_all", cfg.get("companies", [])) if c.get("name") == company), None)
    return f"{levels.BASE}/companies/{levels.company_slug(company, co)}/salaries/{fam[0]}/locations/united-states"


def verdict_of(rec: dict, recruiter_score) -> str:
    return recruiter.verdict(rec, recruiter_score)


def first_sentence(text: str) -> str:
    text = (text or "").strip()
    m = re.match(r"(.+?[.!?])(?:\s|$)", text, re.S)
    return (m.group(1) if m else text).strip()


DECISIONS = ("approved", "applied", "later", "reject", "not_applicable")


def nav_counts(cfg, db: DB, run=None) -> dict:
    """Badges for the navigation rail: roles in the latest run still waiting for a decision."""
    run = run or db.last_run("discover")
    if not run:
        return {"review": 0, "roles": 0}
    rows = db.postings(run["id"], "shortlisted")
    todo = 0
    for r in rows:
        dec = db.decision(r["fingerprint"])
        todo += not (dec and dec["decision"])
    return {"review": todo, "roles": len(rows)}


def role_data(cfg, db: DB, r) -> dict:
    d = db.draft(r["key"])
    dec = db.decision(r["fingerprint"])
    md, status, findings = db_mod.effective(d)
    loop = json.loads(d["ats_detail"] or "{}") if d and "ats_detail" in d.keys() else {}
    loop.pop("keywords", None)
    template = pdf.pick_template(r["company"], cfg.raw)
    return {
        "key": r["key"], "fingerprint": r["fingerprint"], "lane": r["lane"], "place": place_of(r, cfg),
        "company": r["company"], "title": r["title"], "location": r["location"], "apply_url": r["apply_url"],
        "combined": r["combined"], "ats": r["ats_score"], "recruiter": r["recruiter_score"],
        "posted": (r["first_published"] or "")[:10], "verified": (r["verified_at"] or "")[:16].replace("T", " "),
        "verified_via": r["verified_via"] or r["ats_type"],
        "pay": f"${r['pay_min']:,} to ${r['pay_max']:,}" if r["pay_max"] else None,
        "pay_status": pay_status(r["pay_min"], r["pay_max"], cfg["validation"].get("min_base_pay", 0)),
        "pay_target": cfg["validation"].get("min_base_pay", 0),
        "work_mode": mode_of(r), "levels_url": levels_link(cfg, r["company"], r["title"]),
        "rec": (rec := json.loads(r["recruiter_detail"] or "null") or {}),
        "verdict": verdict_of(rec, r["recruiter_score"]), "verdict_line": first_sentence(rec.get("summary", "")),
        "evidence": evidence_view(r, bool(md)),
        "gap": json.loads(d["gap"]) if d and d["gap"] else {}, "loop": loop,
        "markdown": md, "status": status, "findings": findings,
        "edited": bool(d and "edited_markdown" in d.keys() and d["edited_markdown"]),
        "edited_at": (d["edited_at"] or "")[:16].replace("T", " ") if d and "edited_at" in d.keys() else "",
        "preview": pdf.html_for(md, template, json.loads(d["highlights"] or "[]")) if md else "",
        "template": template, "pdf_ready": db_mod.pdf_ready(status),
        "decision": dec["decision"] if dec else None, "pdf": bool(dec["pdf"]) if dec else False,
        "pdf_status": dec["pdf_status"] if dec else None,
        "pdf_state": pdf_state(db, r["key"], dec, md, d["highlights"] if d else ""),
        "draft_state": draft_state(db, r["key"], bool(md)),
        "master": master_state(cfg, db, d),
        "applied_copy": bool(dec and "applied_copy" in dec.keys() and dec["applied_copy"]),
        "applied_at": (dec["applied_at"] or "")[:10] if dec and "applied_at" in dec.keys() else "",
        "review": review_of(cfg, db, r["key"], md, findings),
        "queued_terms": sorted(t["term"] for t in db.master_queue()),
        "source": r["source"] if "source" in r.keys() else None,
        "estimate": json.loads(r["pay_estimate"]) if "pay_estimate" in r.keys() and r["pay_estimate"] else None,   # None: run from before sources were recorded
        "description": r["description"] or "",
        "keywords": job_keywords(r),
    }


def job_keywords(r) -> list[dict]:
    """The posting's own keywords (from the fit check), marked with whether the master resume supports them."""
    try:
        kws = json.loads(r["ats_keywords"]) if "ats_keywords" in r.keys() and r["ats_keywords"] else []
    except (TypeError, ValueError):
        return []
    return [{"term": k.get("term", ""), "importance": k.get("importance", ""), "supported": bool(k.get("supported"))}
            for k in kws if isinstance(k, dict) and k.get("term")]


def serpapi_view(db: DB, run) -> dict | None:
    """What Google Jobs (SerpApi) contributed to a discover run, for the panel on the shortlist page."""
    if not run or "serpapi" not in run.keys() or not run["serpapi"]:
        return None
    rep = json.loads(run["serpapi"])
    with db.conn() as c:
        rows = c.execute("SELECT status, failed_gate, source, count(*) n FROM posting WHERE run_id=? AND source IN "
                         "('serpapi','both') GROUP BY 1,2,3", (run["id"],)).fetchall()
    only = [r for r in rows if r["source"] == "serpapi"]
    gates: dict[str, int] = {}
    for r in only:
        if r["status"] == "filtered":
            gates[r["failed_gate"] or "other"] = gates.get(r["failed_gate"] or "other", 0) + r["n"]
    rep["funnel"] = {
        "target_titles": sum(r["n"] for r in only),
        "shortlisted": sum(r["n"] for r in only if r["status"] == "shortlisted"),
        "passed": sum(r["n"] for r in only if r["status"] in ("passed", "shortlisted")),
        "gates": sorted(gates.items(), key=lambda kv: -kv[1]),
        "both_shortlisted": sum(r["n"] for r in rows if r["source"] == "both" and r["status"] == "shortlisted"),
    }
    return rep


def summary(roles: list[dict]) -> dict:
    scores = [r["combined"] for r in roles if r["combined"] is not None]
    return {"roles": len(roles), "places": len({r["place"] for r in roles}), "companies": len({r["company"] for r in roles}),
            "avg": round(sum(scores) / len(scores)) if scores else 0,
            "ready": sum(1 for r in roles if r["markdown"] and r["pdf_ready"]),
            "built": sum(1 for r in roles if r["pdf_status"] == "built"),
            "applied": sum(1 for r in roles if r["decision"] == "applied"),
            "serpapi": sum(1 for r in roles if r["source"] in ("serpapi", "both")),
            "source_known": any(r["source"] for r in roles)}


def company_rows(cfg, db: DB, fit_floor: float, run_id: int | None = None) -> list[dict]:
    """Every company in config.yaml with its on/off state, its results in the latest run and across all runs."""
    stats = db.company_stats(fit_floor, run_id)
    paused = config_mod.paused_companies()
    rows = []
    for c in cfg["companies_all"]:
        st = stats.get(c["name"], {})
        rows.append({"name": c["name"], "type": c.get("type", ""), "paused": c["name"] in paused,
                     "stored": st.get("stored") or 0, "checked": st.get("checked") or 0, "good": st.get("good") or 0,
                     "shortlisted": st.get("shortlisted") or 0, "run_stored": st.get("run_stored") or 0,
                     "run_checked": st.get("run_checked") or 0, "run_good": st.get("run_good") or 0,
                     "run_shortlisted": st.get("run_shortlisted") or 0})
    rows.sort(key=lambda r: (-r["run_good"], -r["good"], -r["shortlisted"], r["name"].lower()))
    return rows


SETTINGS_SECTIONS = {
    "overview": ("Overview", "home"), "titles": ("Job titles", "badge"), "locations": ("Locations", "location_on"),
    "filters": ("Filters", "filter_alt"), "companies": ("Companies", "domain"), "google-jobs": ("Google Jobs", "travel_explore"),
    "keywords": ("ATS keywords", "sell"), "versions": ("Versions", "history"),
    "certifications": ("Certifications & courses", "workspace_premium"), "skills": ("Skills", "category"),
    "education": ("Education & languages", "school"), "figures": ("Key figures", "query_stats"), "gaps": ("Known gaps", "report"),
    "experience": ("Experience", "work_history"), "roles": ("Role families", "badge"),
    "linkedin": ("LinkedIn", "share"), "advanced": ("Advanced", "settings")}
ADVANCED_SCORING = ("fit_floor", "ats_floor", "ats_target", "max_revisions", "max_per_company", "recruiter_top_n", "guard_repair",
                    "detail_cache_days", "weights")
MASTER_SECTIONS = ("certifications", "skills", "education", "figures", "gaps", "experience")
# Settings pages whose values live in data/settings.yaml, and the keys "Reset to default" removes.
RESETTABLE = {"titles": {"search": {"target_titles": None, "exclude_title_words": None, "qualified_targets": None},
                         "role_families": None},
              "locations": {"search": {"lanes": None}}, "filters": {"validation": None, "scoring": {"draft_min_score": None}},
              "google-jobs": {"discovery": None}, "keywords": {"skills": None}, "companies": {"companies": None},
              "advanced": {"scoring": {k: None for k in ADVANCED_SCORING}, "claude": None, "pdf": None, "notify": None}}


def _touched(settings: dict, patch: dict) -> bool:
    for k, v in patch.items():
        if k in settings and (v is None or (isinstance(v, dict) and isinstance(settings[k], dict) and _touched(settings[k], v))):
            return True
    return False


def customized() -> dict:
    s = user_settings.read()
    return {sec: _touched(s, patch) for sec, patch in RESETTABLE.items()}


def _tokens(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z]+", text.lower()) if len(w) > 1}


def guess_family(title: str, labels: list[str]) -> str | None:
    """The role family whose name shares the most words with a search title (fewer words wins a tie)."""
    best, score = None, (0, 0)
    for lab in labels:
        n = len(_tokens(title) & _tokens(lab))
        if n and (n, -len(_tokens(lab))) > score:
            best, score = lab, (n, -len(_tokens(lab)))
    return best


def _norm_label(t: str) -> str:
    return re.sub(r"\s*\(.*?\)", "", t or "").strip().lower()


def role_families(cfg, md: str) -> dict:
    """Role families: each headline option with its summary, its "what to lead with" line and its search titles."""
    heads = master_store.labeled(md, "headlines")
    sums = master_store.summaries(md)
    pos = master_store.labeled(md, "positioning")
    saved = user_settings.read().get("role_families") or {}
    titles = list(cfg.raw["search"].get("target_titles") or [])
    labels = [h["label"] for h in heads]
    fams, assigned = [], set()
    for h in heads:
        sv = saved.get(h["label"]) or {}
        summ = sv.get("summary") if "summary" in sv else next(
            (x["label"] for x in sums if _norm_label(x["label"]) == _norm_label(h["label"])
             or _norm_label(h["label"]).startswith(_norm_label(x["label"]))), None)
        if "titles" in sv:
            fam_titles = [t for t in sv["titles"] if t in titles]
        else:
            fam_titles = [t for t in titles if not saved and guess_family(t, labels) == h["label"]]
        assigned |= set(fam_titles)
        fams.append({"label": h["label"], "headline": h["text"], "summary": summ or "", "positioning": sv.get("positioning") or "",
                     "titles": fam_titles})
    return {"families": fams, "summaries": sums, "positioning": pos,
            "unassigned": [t for t in titles if t not in assigned], "guessed": not saved}


def _words(values, lower: bool = True) -> list[str]:
    """A clean list of short phrases: trimmed, no blanks, no repeats, in the order given."""
    out, seen = [], set()
    for v in values or []:
        t = re.sub(r"\s+", " ", str(v)).strip()
        t = t.lower() if lower else t
        if t and t not in seen and len(t) <= 120:
            seen.add(t)
            out.append(t)
    return out


def _diff_words(before: list, after: list) -> str:
    add = [x for x in after if x not in before]
    rem = [x for x in before if x not in after]
    parts = ([f"added {', '.join(add[:6])}{' and more' if len(add) > 6 else ''}"] if add else []) + \
            ([f"removed {', '.join(rem[:6])}{' and more' if len(rem) > 6 else ''}"] if rem else [])
    return "; ".join(parts)


def master_supports(master: str, term: str, synonyms: list[str]) -> bool:
    low = (master or "").lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w.lower()) + r"(?![a-z0-9])", low) for w in [term, *synonyms] if w)


def settings_data(cfg, db: DB, run, section: str) -> dict:
    """What one settings page needs, from the current settings (defaults plus your changes)."""
    raw = cfg.raw
    if section == "overview":
        disc = raw.get("discovery") or {}
        lanes = raw["search"]["lanes"]
        return {"titles": len(raw["search"].get("target_titles") or []), "exclude": len(raw["search"].get("exclude_title_words") or []),
                "lanes": len(lanes), "places": sum(len(l.get("places") or []) for l in lanes.values()),
                "companies": len(raw["companies_all"]), "paused": len(config_mod.paused_companies()),
                "queries": len(disc.get("serpapi_queries") or []), "serp_paused": bool(disc.get("serpapi_paused")),
                "terms": len(cfg.skills.get("terms") or []), "queued": len(db.master_queue()),
                "filters": {k: raw["validation"].get(k) for k in ("min_base_pay", "max_age_days", "max_travel_percent")},
                "draft_min": raw["scoring"].get("draft_min_score", 70)}
    if section == "titles":
        return {"target_titles": list(raw["search"].get("target_titles") or []),
                "exclude_title_words": list(raw["search"].get("exclude_title_words") or []),
                "qualified_targets": dict(raw["search"].get("qualified_targets") or {})}
    if section == "locations":
        return {"lanes": {k: {f: v.get(f) for f in user_settings.LANE_FIELDS if f in v} for k, v in raw["search"]["lanes"].items()}}
    if section == "filters":
        v = raw["validation"]
        return {"min_base_pay": v.get("min_base_pay"), "max_age_days": v.get("max_age_days"),
                "max_travel_percent": v.get("max_travel_percent"), "draft_min_score": raw["scoring"].get("draft_min_score", 70),
                "fit_floor": raw["scoring"].get("fit_floor"), "ats_target": raw["scoring"].get("ats_target")}
    if section == "companies":
        fit_floor = float(raw["scoring"].get("fit_floor", 55) or 55)
        added = {c["name"] for c in raw["companies_all"] if c.get("added_on_page")}
        rows = company_rows(cfg, db, fit_floor, run["id"] if run else None)
        for r in rows:
            r["added"] = r["name"] in added
        return {"rows": rows, "fit_floor": fit_floor, "types": sorted(user_settings.REQUIRED),
                "default_search": user_settings.DEFAULT_SEARCH}
    if section == "google-jobs":
        disc = raw.get("discovery") or {}
        with db.conn() as c:
            recent = [dict(r) for r in c.execute("SELECT id, started_at, serpapi FROM run WHERE stage='discover' "
                                                 "AND serpapi IS NOT NULL ORDER BY id DESC LIMIT 5").fetchall()]
        runs = []
        for r in recent:
            try:
                rep_ = json.loads(r["serpapi"])
            except (TypeError, ValueError):
                continue
            runs.append({"id": r["id"], "date": (r["started_at"] or "")[:10], "results": rep_.get("results", 0),
                         "readable": rep_.get("readable", 0), "new": rep_.get("new", 0), "paused": rep_.get("paused", False),
                         "enabled": rep_.get("enabled", False)})
        return {"paused": bool(disc.get("serpapi_paused")), "queries": list(disc.get("serpapi_queries") or []),
                "streak": serpapi_streak(db), "runs": runs, "key_set": bool(__import__("os").environ.get("SERPAPI_KEY"))}
    if section == "linkedin":
        md = master_text(cfg)
        rf = role_families(cfg, md) if md else {"families": [], "summaries": []}
        li_set = user_settings.read().get("linkedin") or {}
        labels = [f["label"] for f in rf["families"]]
        fam = next((f for f in rf["families"] if f["label"] == li_set.get("family")), rf["families"][0] if rf["families"] else None)
        summ = next((x["text"] for x in rf["summaries"] if fam and x["label"] == fam.get("summary")), None)
        prof = linkedin.profile(md, fam, summ) if md else {"items": []}
        copied = li_set.get("copied") or {}
        for it in prof["items"]:
            it["state"] = "new" if it["id"] not in copied else "changed" if copied[it["id"]] != it["hash"] else "copied"
        imp = None
        p = config_mod.DATA_DIR / "linkedin_import.json"
        if p.exists() and md:
            try:
                ex = json.loads(p.read_text(encoding="utf-8"))
                imp = {"at": ex.get("imported_at", ""), "found": ex.get("found", []),
                       "drift": linkedin.drift(ex, md, fam["headline"] if fam else "")}
            except (ValueError, KeyError):
                imp = None
        return {**prof, "families": labels, "family": fam["label"] if fam else "", "import": imp,
                "queue": [q["term"] for q in db.master_queue()]}
    if section == "advanced":
        sc, cl = raw.get("scoring") or {}, raw.get("claude") or {}
        return {"scoring": {k: sc.get(k) for k in ADVANCED_SCORING},
                "claude": {"model": cl.get("model"), "timeout_seconds": cl.get("timeout_seconds"), "models": dict(cl.get("models") or {})},
                "pdf": {k: (raw.get("pdf") or {}).get(k) for k in ("default_template", "consulting_template", "consulting_employers")},
                "notify": {k: (raw.get("notify") or {}).get(k) for k in ("to", "sender", "review_url")},
                "templates": sorted(pdf.PAGE_BUDGET)}
    if section == "roles":
        md = master_text(cfg)
        return {**role_families(cfg, md), "base": master_store.fingerprint(md), "found": bool(md)}
    if section in MASTER_SECTIONS:
        md = master_text(cfg)
        out = {"items": master_store.read_section(md, section), "base": master_store.fingerprint(md), "found": bool(md)}
        if section == "education":
            out["languages"] = master_store.languages(md)
        if section == "skills":
            out["queue"] = [dict(q) for q in db.master_queue()]
        return out
    if section == "versions":
        md = master_text(cfg)
        if md:
            master_store.current_version(db, master_path(cfg), md)
        rows = [dict(v) for v in master_store.all_versions(db)]
        for v in rows:
            v["changed"] = json.loads(v["changed"] or "[]")
        return {"master": rows}
    if section == "keywords":
        master = master_text(cfg)
        terms = [{"term": t.get("term", ""), "synonyms": list(t.get("synonyms") or []), "domain": bool(t.get("domain")),
                  "supported": master_supports(master, t.get("term", ""), list(t.get("synonyms") or []))}
                 for t in cfg.skills.get("terms") or []]
        return {"terms": terms, "queue": [dict(q) for q in db.master_queue()], "master": bool(master)}
    return {}


RO_HELP = ("The app cannot write to the master resume folder. In docker-compose.yml, remove ':ro' from the web "
           "service's resume line (the one ending :/resume:ro), then run: docker compose up -d --force-recreate web")


def master_change(md: str, section: str, body: dict) -> tuple[str, list[str], str]:
    """(new master text, changed section titles, a one line summary) for a save from a master settings page."""
    data = body.get("data")
    new = master_store.write_section(md, section, data)
    if section == "education" and "languages" in body:
        new = master_store.write_section(new, "languages", body["languages"])
    a, b = master_store.section_hashes(md), master_store.section_hashes(new)
    changed = sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))

    if section == "experience":
        def bl(m):
            return [l["t"] for e in master_store.experience(m)["employers"] for r in e["roles"] for l in r["lines"] if l["k"] == "b"]
        before, after = bl(md), bl(new)
        add = len([x for x in after if x not in before])
        rem = len([x for x in before if x not in after])
        parts = [f"{n} bullet{'s' if n != 1 else ''} {w}" for n, w in ((add, "added or edited"), (rem, "removed or edited")) if n]
        return new, changed, "Experience: " + ("; ".join(parts) or "reordered or edited role lines")

    def keys(sec, m):
        items = master_store.read_section(m, sec)
        return [i.get("name") or i.get("figure") if isinstance(i, dict) else i for i in items]
    parts = []
    for sec in [section] + (["languages"] if section == "education" else []):
        before, after = keys(sec, md), keys(sec, new)
        add = [x for x in after if x not in before]
        rem = [x for x in before if x not in after]
        if add:
            parts.append("added " + ", ".join(str(x)[:60] for x in add[:4]) + (" and more" if len(add) > 4 else ""))
        if rem:
            parts.append("removed " + ", ".join(str(x)[:60] for x in rem[:4]) + (" and more" if len(rem) > 4 else ""))
    if not parts and changed:
        parts.append("edited")
    return new, changed, f"{SETTINGS_SECTIONS[section][0]}: " + "; ".join(parts)


def section_diff(old: str, new: str) -> list[list[str]]:
    """Changed lines with one line of context: [[op, text]], op is ctx, add or del."""
    import difflib
    out = []
    for line in difflib.unified_diff(old.split("\n"), new.split("\n"), lineterm="", n=1):
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            out.append(["gap", "…"])
        else:
            out.append({"+": "add", "-": "del"}.get(line[:1], "ctx") and [{"+": "add", "-": "del"}.get(line[:1], "ctx"), line[1:]])
    return out


def master_checks(old: str, new: str, section: str, body: dict) -> list[dict]:
    added = [l for op, l in section_diff(old, new) if op == "add"]
    out = []
    style = sorted({f for l in added for f in writer.style_findings(l)})
    out.append({"level": "warn", "text": "Style: " + "; ".join(style)} if style
               else {"level": "ok", "text": "Follows your style rules: no dashes used as punctuation"})
    if section == "certifications":
        names = [c.get("name", "").strip().lower() for c in body.get("data") or []]
        dup = sorted({n for n in names if n and names.count(n) > 1})
        if dup:
            out.append({"level": "warn", "text": "Listed twice: " + ", ".join(dup)})
        new_active = [c for c in body.get("data") or [] if c.get("status") == "active" and not c.get("raw")]
        if new_active:
            out.append({"level": "ok", "text": "Active, so it appears on every resume from the next draft"})
        old_kinds = {c["name"].lower(): c["kind"] for c in master_store.certs(old)}
        moved = [c["name"] for c in body.get("data") or [] if c.get("name", "").lower() in old_kinds
                 and old_kinds[c["name"].lower()] != (c.get("kind") or "certification")]
        if moved:
            out.append({"level": "info", "text": "Type changed: " + ", ".join(moved) + ". Resumes list courses after certifications, "
                        "labeled as courses"})
        if any(c.get("status") == "in_progress" and not c.get("raw") for c in body.get("data") or []):
            out.append({"level": "ok", "text": "In progress, so it will not appear on resumes until you switch it to Active"})
    if section == "gaps":
        out.append({"level": "info", "text": "Known gaps never appear on resumes; they guide the gap analysis, so no resume needs updating"})
    else:
        out.append({"level": "info", "text": "After saving, the skills index and profile card rebuild once (one small Claude call). Existing drafts are not changed until you update them."})
    return out


def decision_fields(db: DB, row, body: dict) -> dict:
    """Fields to store for one decision request. Approving a role also ticks it for a PDF; rejecting or marking it
    not applicable unticks it."""
    fields = {}
    if "pdf" in body:
        fields["pdf"] = bool(body["pdf"])
        if fields["pdf"]:
            cur = db.decision(row["fingerprint"])
            if not (cur and cur["pdf_status"] == "built"):
                fields["pdf_status"] = None
    if "decision" in body:
        dec = body["decision"] or None
        if dec is not None and dec not in DECISIONS:
            raise HTTPException(400, "Unknown decision")
        fields["decision"] = dec
        if dec == "approved" and "pdf" not in body:
            fields["pdf"] = True
        elif dec in ("reject", "not_applicable") and "pdf" not in body:
            fields["pdf"] = False
    return fields


def create_app() -> FastAPI:
    app = FastAPI(title="Job agent review")

    def ctx():
        cfg = config_mod.load()
        return cfg, DB(cfg.db_path)

    def freeze_applied(cfg, db: DB, row) -> None:
        """Keeps a copy of the PDF and resume text you applied with, so later updates never change what you sent."""
        dec = db.decision(row["fingerprint"])
        if not dec or dec["applied_copy"] or dec["pdf_status"] != "built" or not dec["pdf_path"] or not Path(dec["pdf_path"]).exists():
            return
        dest = cfg.output_dir / "applied"
        dest.mkdir(parents=True, exist_ok=True)
        src = Path(dec["pdf_path"])
        target = dest / f"{datetime.now().strftime('%Y-%m-%d')}_{src.name}"
        shutil.copy2(src, target)
        md, _, _ = db_mod.effective(db.draft(row["key"]))
        target.with_suffix(".md").write_text(md or "", encoding="utf-8")
        db.set_decision(row["fingerprint"], row["key"], applied_copy=str(target))

    def on_drafted(key: str) -> None:
        """After an on demand draft: queue the PDF if the role is still approved and the resume is ready for it."""
        cfg, db = ctx()
        row = db.posting(key)
        dec = db.decision(row["fingerprint"]) if row else None
        if dec and dec["decision"] == "approved":
            queue_if_needed(cfg, db, key)

    queue = PdfQueue(ctx, on_drafted=on_drafted)
    app.state.pdf_queue = queue
    try:
        _, db0 = ctx()
        db0.fail_interrupted_jobs()
    except Exception:
        log.exception("Could not check for interrupted PDF jobs")

    def current_state(cfg, db: DB, key: str) -> dict:
        d = db.draft(key)
        md, _, _ = db_mod.effective(d)
        row = db.posting(key)
        return pdf_state(db, key, db.decision(row["fingerprint"]) if row else None, md, d["highlights"] if d else "")

    def queue_if_needed(cfg, db: DB, key: str) -> dict:
        """Starts the PDF build unless a current PDF exists or one is already building."""
        st = current_state(cfg, db, key)
        if st["state"] in ("ready", "queued", "building"):
            return st
        d = db.draft(key)
        md, status, findings = db_mod.effective(d)
        if not md:
            return {"state": "none", "error": "No tailored resume yet"}
        if not db_mod.pdf_ready(status):
            return {"state": "none", "error": "The accuracy check flagged this resume; fix it before the PDF"}
        left = review_of(cfg, db, key, md, findings)["counts"]["verify"]
        if left:
            return {"state": "none", "error": f"Clear the {left} verify marker{'s' if left > 1 else ''} first, then build the PDF"}
        job = queue.submit(key)
        return {"state": job["status"], "job": job["id"]}

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return page("review")

    @app.get("/report", response_class=HTMLResponse)
    def report() -> str:
        return page("report")

    @app.get("/settings", response_class=HTMLResponse)
    def settings() -> str:
        return settings_page("overview")

    @app.get("/settings/{section}", response_class=HTMLResponse)
    def settings_section(section: str) -> str:
        if section not in SETTINGS_SECTIONS:
            raise HTTPException(404, "Unknown settings page")
        return settings_page(section)

    def settings_page(section: str) -> str:
        cfg, db = ctx()
        run = db.last_run("discover")
        data = settings_data(cfg, db, run, section)
        return _env.get_template("settings.html.j2").render(
            tab="settings", section=section, sections=SETTINGS_SECTIONS, run=run, nav=nav_counts(cfg, db, run),
            data=data, history=user_settings.history(6 if section == "overview" else 100), custom=customized())

    def page(tab: str) -> str:
        cfg, db = ctx()
        run = db.last_run("discover")
        roles, filtered = [], []
        if run:
            roles = [role_data(cfg, db, r) for r in db.postings(run["id"], "shortlisted")]
            with db.conn() as c:
                filtered = c.execute("SELECT company, title, location, failed_gate, reason, source FROM posting WHERE run_id=? AND "
                                     "status='filtered' ORDER BY failed_gate, company", (run["id"],)).fetchall()
        lanes = [{"key": k, "label": v["label"], "size": v["size"]} for k, v in cfg["search"]["lanes"].items()]
        fit_floor = float(cfg["scoring"].get("fit_floor", 55) or 55)
        loc_skipped = db.cache_get(f"run:{run['id']}:location_skipped") if run else None
        nav = {"review": sum(1 for r in roles if not r["decision"]), "roles": len(roles)}
        master_queue = [dict(t) for t in db.master_queue()] if tab == "settings" else []
        health = run_health(cfg, run) if tab == "review" else []
        disc = cfg.get("discovery", {}) or {}
        serp_state = {"paused": bool(disc.get("serpapi_paused")), "streak": serpapi_streak(db) if tab == "settings" else False,
                      "queries": len(disc.get("serpapi_queries") or [])}
        draft_min = cfg["scoring"].get("draft_min_score", 70)
        return _env.get_template("review.html.j2").render(
            tab=tab, nav=nav, run=run, roles=roles, master_queue=master_queue, health=health, serp_state=serp_state,
            draft_min=draft_min, lanes=lanes, filtered=filtered, filters=cfg["validation"],
            summary=summary(roles), ats_target=cfg["scoring"].get("ats_target", 80), serp=serpapi_view(db, run),
            serp_queries=len(cfg.get("discovery", {}).get("serpapi_queries", []) or []),
            companies=company_rows(cfg, db, fit_floor, run["id"] if run else None), fit_floor=fit_floor, loc_skipped=loc_skipped)

    @app.post("/api/preview")
    async def preview(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, db = ctx()
        row = db.posting(body.get("key", ""))
        d = db.draft(body.get("key", ""))
        template = pdf.pick_template(row["company"], cfg.raw) if row else "executive_two_page"
        return JSONResponse({"html": pdf.html_for(body.get("markdown", ""), template,
                                                  json.loads(d["highlights"] or "[]") if d else [])})

    @app.post("/api/draft/{key:path}/revert")
    def revert(key: str) -> JSONResponse:
        cfg, db = ctx()
        if not db.draft(key):
            raise HTTPException(404, "No draft for this role")
        db.save_edit(key, None, None, None)
        return JSONResponse(role_data(cfg, db, db.posting(key)))

    def save_markdown(cfg, db: DB, key: str, md: str) -> None:
        """Your version of the resume, with the free checks (dashes, figures not in the master, layout)."""
        row = db.posting(key)
        one_page = pdf.pick_template(row["company"], cfg.raw) != "executive_two_page"
        findings = writer.style_findings(md) + writer.number_findings(md, master_text(cfg))
        layout = writer.structure_findings(md, one_page)
        db.save_edit(key, md, "flagged" if findings else "clean", findings + [f"Layout: {x}" for x in layout])
        dec = db.decision(row["fingerprint"])
        if not (dec and "pdf_hash" in dec.keys() and dec["pdf_hash"]):
            db.set_decision(row["fingerprint"], key, pdf_status=None)   # older PDF without a version: build again

    @app.post("/api/draft/{key:path}/change")
    async def change(key: str, req: Request) -> JSONResponse:
        """Review one change in suggestion mode. action: accept, unaccept, accept_all, verify, unverify,
        reject (restore master wording or remove), edit (new text for the line) or add_back (an unused master bullet)."""
        body = await req.json()
        cfg, db = ctx()
        d = db.draft(key)
        if not d:
            raise HTTPException(404, "No draft for this role")
        action, cid = body.get("action"), body.get("id", "")
        md, _, findings = db_mod.effective(d)
        st = db.review_state(key)
        if action in ("accept", "unaccept", "verify", "unverify", "accept_all"):
            res = resume_diff.compare(md, master_text(cfg), findings, st)
            if action == "accept_all":
                ids = [c["id"] for sct in res["sections"] for c in sct["changes"] if c["kind"] != "same"]
                st["accepted"] = sorted(set(st["accepted"]) | set(ids))
            else:
                if not resume_diff.find(res, cid):
                    raise HTTPException(404, "That change is no longer in the resume")
                field = "verified" if "verify" in action else "accepted"
                vals = set(st[field])
                vals.discard(cid) if action.startswith("un") else vals.add(cid)
                st[field] = sorted(vals)
            db.save_review_state(key, st)
        elif action in ("reject", "edit", "add_back"):
            try:
                new_md = resume_diff.apply(md, master_text(cfg), action, cid, body.get("text"))
            except KeyError:
                raise HTTPException(404, "That change is no longer in the resume")
            except ValueError as e:
                raise HTTPException(400, str(e))
            if not new_md.strip():
                raise HTTPException(400, "The resume would be empty")
            save_markdown(cfg, db, key, new_md)
        else:
            raise HTTPException(400, "Unknown action")
        return JSONResponse(role_data(cfg, db, db.posting(key)))

    @app.post("/api/master-queue")
    async def master_queue_add(req: Request) -> JSONResponse:
        """"I have this": queues a keyword for your master resume. The master file itself is never changed here."""
        body = await req.json()
        cfg, db = ctx()
        term = (body.get("term") or "").strip()
        if not term:
            raise HTTPException(400, "No keyword")
        row = db.posting(body.get("key", ""))
        if body.get("remove"):
            db.unqueue_for_master(term)
        else:
            db.queue_for_master(term, body.get("key", ""), row["company"] if row else "", row["title"] if row else "")
        return JSONResponse({"terms": [t["term"] for t in db.master_queue()]})

    @app.post("/api/draft/{key:path}/recheck")
    def recheck(key: str) -> JSONResponse:
        """Runs the Claude accuracy guard on your edited resume (one Sonnet call)."""
        cfg, db = ctx()
        d = db.draft(key)
        if not d:
            raise HTTPException(404, "No draft for this role")
        md, _, _ = db_mod.effective(d)
        status, findings = writer.guard(md, pipeline._master(cfg), pipeline.model_for(cfg, "guard"),
                                        cfg["claude"]["timeout_seconds"])
        if d["edited_markdown"]:
            db.save_edit(key, md, status, findings)
        else:
            with db.conn() as c:
                c.execute("UPDATE draft SET guard_status=?, guard_findings=? WHERE key=?", (status, json.dumps(findings), key))
        return JSONResponse(role_data(cfg, db, db.posting(key)))

    @app.post("/api/draft/{key:path}")
    async def save_draft(key: str, req: Request) -> JSONResponse:
        """Saves your edit and runs the free checks (dashes, numbers not in the master, layout)."""
        body = await req.json()
        cfg, db = ctx()
        d = db.draft(key)
        if not d:
            raise HTTPException(404, "No draft for this role")
        md = (body.get("markdown") or "").strip()
        if not md:
            raise HTTPException(400, "The resume is empty")
        save_markdown(cfg, db, key, md)
        return JSONResponse(role_data(cfg, db, db.posting(key)))

    @app.get("/usage", response_class=HTMLResponse)
    def usage_page(days: int = 30) -> str:
        from . import usage
        s = usage.summarize(config_mod.DATA_DIR / "llm_usage.jsonl", days or None)
        cfg, db = ctx()
        run = db.last_run("discover")
        return _env.get_template("usage.html.j2").render(s=s, days=days, processes=usage.PROCESSES, tab="usage",
                                                         run=run, nav=nav_counts(cfg, db, run))

    @app.post("/api/decision")
    async def decision(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, db = ctx()
        row = db.posting(body.get("key", ""))
        if not row:
            raise HTTPException(404, "Unknown posting")
        fields = {}
        fields = decision_fields(db, row, body)
        md, _, findings = db_mod.effective(db.draft(row["key"]))
        if fields.get("decision") == "approved" and md:
            left = review_of(cfg, db, row["key"], md, findings)["counts"]["verify"]
            if left:
                raise HTTPException(409, f"Clear the {left} verify marker{'s' if left > 1 else ''} on this resume before approving")
        db.set_decision(row["fingerprint"], row["key"], **fields)
        if fields.get("decision") == "applied":
            freeze_applied(cfg, db, row)
        out = {"saved": True, **{k: fields[k] for k in ("decision", "pdf") if k in fields}}
        if fields.get("decision") == "approved":
            if md:
                out["pdf_state"] = queue_if_needed(cfg, db, row["key"])
            else:                                   # not drafted ahead of time: draft it now, then build the PDF
                job = queue.submit_draft(row["key"])
                out["draft_state"] = {"state": "drafting" if job["status"] == "building" else "queued", "job": job["id"]}
        return JSONResponse(out)

    @app.post("/api/draft-now/{key:path}")
    def draft_now(key: str) -> JSONResponse:
        """Drafts one role now (for a role you want to read before deciding, or to retry a failed draft)."""
        _, db = ctx()
        if not db.posting(key):
            raise HTTPException(404, "Unknown posting")
        job = queue.submit_draft(key)
        return JSONResponse({"state": "drafting" if job["status"] == "building" else "queued", "job": job["id"]})

    @app.get("/api/role/{key:path}")
    def role(key: str) -> JSONResponse:
        cfg, db = ctx()
        row = db.posting(key)
        if not row:
            raise HTTPException(404, "Unknown posting")
        return JSONResponse(role_data(cfg, db, row))

    @app.post("/api/decisions")
    async def decisions(req: Request) -> JSONResponse:
        """Several decisions at once, for bulk triage and its undo: {"items": [{"key", "decision"}, ...]}."""
        body = await req.json()
        cfg, db = ctx()
        done = []
        for item in body.get("items") or []:
            row = db.posting(item.get("key", ""))
            if not row:
                continue
            db.set_decision(row["fingerprint"], row["key"], **decision_fields(db, row, item))
            done.append(row["key"])
        return JSONResponse({"saved": len(done), "keys": done})

    @app.post("/api/pdfs")
    def build_all() -> JSONResponse:
        """Build all approved: queues every approved role in the latest run whose PDF is missing, failed or outdated."""
        cfg, db = ctx()
        run = db.last_run("discover")
        started = []
        for r in db.postings(run["id"], "shortlisted") if run else []:
            dec = db.decision(r["fingerprint"])
            if dec and (dec["decision"] == "approved" or dec["pdf"]):
                st = queue_if_needed(cfg, db, r["key"])
                if st.get("job") and st["state"] == "queued":
                    started.append(r["key"])
        return JSONResponse({"started": len(started), "keys": started})

    @app.post("/api/pdfs/{key:path}")
    def build_one(key: str) -> JSONResponse:
        """Build, retry or rebuild the PDF for one role."""
        cfg, db = ctx()
        if not db.posting(key):
            raise HTTPException(404, "Unknown posting")
        if not db.draft(key):
            raise HTTPException(409, "No tailored resume yet; run the draft stage")
        job = queue.submit(key)
        return JSONResponse({"job": job["id"], "state": job["status"]})

    @app.get("/api/pdfs/{job_id}")
    def job_status(job_id: int) -> JSONResponse:
        _, db = ctx()
        job = db.job(job_id)
        if not job:
            raise HTTPException(404, "Unknown job")
        return JSONResponse({k: job[k] for k in job.keys()})

    @app.get("/api/jobs")
    def jobs() -> JSONResponse:
        """Active PDF builds and those finished in the last 15 minutes, with each role's current PDF state."""
        cfg, db = ctx()
        since = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat(timespec="seconds")
        rows = db.recent_jobs(since)
        pdf_keys = list(dict.fromkeys(j["key"] for j in rows if j["kind"] == "pdf"))
        draft_keys = list(dict.fromkeys(j["key"] for j in rows if j["kind"] == "draft"))
        return JSONResponse({"active": sum(1 for j in rows if j["status"] in ("queued", "building")),
                             "states": {k: current_state(cfg, db, k) for k in pdf_keys},
                             "drafts": {k: draft_state(db, k, bool(db_mod.effective(db.draft(k))[0])) for k in draft_keys}})

    @app.get("/pdf/{fingerprint}/applied")
    def get_applied_pdf(fingerprint: str):
        _, db = ctx()
        dec = db.decision(fingerprint)
        if not dec or not dec["applied_copy"] or not Path(dec["applied_copy"]).exists():
            raise HTTPException(404, "No copy kept for this role")
        return FileResponse(dec["applied_copy"], media_type="application/pdf", filename=Path(dec["applied_copy"]).name)

    @app.get("/pdf/{fingerprint}")
    def get_pdf(fingerprint: str):
        cfg, db = ctx()
        dec = db.decision(fingerprint)
        if not dec or not dec["pdf_path"] or not Path(dec["pdf_path"]).exists():
            raise HTTPException(404, "PDF not built yet")
        return FileResponse(dec["pdf_path"], media_type="application/pdf", filename=Path(dec["pdf_path"]).name)

    @app.post("/api/companies")
    async def companies(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, _ = ctx()
        known = {c["name"] for c in cfg["companies_all"]}
        paused = config_mod.save_paused(body.get("paused") or [], known)
        return JSONResponse({"saved": True, "paused": paused, "active": len(known) - len(paused)})

    @app.post("/api/settings/titles")
    async def save_titles(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, _ = ctx()
        cur = cfg.raw["search"]
        titles = _words(body.get("target_titles"))
        if not titles:
            raise HTTPException(400, "Keep at least one job title to search for")
        excl = _words(body.get("exclude_title_words"))
        qual = {t: _words(ws) for t, ws in (body.get("qualified_targets") or {}).items() if _words([t]) and _words(ws)}
        parts = [p for p in (_diff_words(cur.get("target_titles") or [], titles) and "titles " + _diff_words(cur.get("target_titles") or [], titles),
                             _diff_words(cur.get("exclude_title_words") or [], excl) and "excluded words " + _diff_words(cur.get("exclude_title_words") or [], excl),
                             "qualifiers changed" if qual != (cur.get("qualified_targets") or {}) else "") if p]
        user_settings.save("titles", {"search": {"target_titles": titles, "exclude_title_words": excl, "qualified_targets": qual}},
                           "Job titles: " + ("; ".join(parts) or "saved"))
        return JSONResponse({"saved": True, "target_titles": titles, "exclude_title_words": excl, "qualified_targets": qual})

    @app.post("/api/settings/locations")
    async def save_locations(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, _ = ctx()
        lanes, patch, notes = cfg.raw["search"]["lanes"], {}, []
        for key, f in (body.get("lanes") or {}).items():
            if key not in lanes:
                continue
            p = {}
            if "label" in f and str(f["label"]).strip():
                p["label"] = str(f["label"]).strip()[:60]
            if "size" in f:
                try:
                    p["size"] = max(1, min(50, int(f["size"])))
                except (TypeError, ValueError):
                    raise HTTPException(400, "Roles per list must be a whole number")
            if "places" in f:
                p["places"] = _words(f["places"], lower=False)
                d = _diff_words(lanes[key].get("places") or [], p["places"])
                if d:
                    notes.append(f"{lanes[key].get('label', key)}: {d}")
            if "states" in f:
                p["states"] = [s.upper() for s in _words(f["states"]) if re.fullmatch(r"[a-z]{2}", s)]
            if "require_hybrid" in f:
                p["require_hybrid"] = bool(f["require_hybrid"])
            patch[key] = p
        user_settings.save("locations", {"search": {"lanes": patch}}, "Locations: " + ("; ".join(notes) or "saved"))
        return JSONResponse({"saved": True})

    @app.post("/api/settings/serpapi")
    async def save_serpapi(req: Request) -> JSONResponse:
        body = await req.json()
        patch = {}
        if "paused" in body:
            patch["serpapi_paused"] = bool(body["paused"])
        if "queries" in body:
            qs = [{"q": str(q.get("q", "")).strip(), "location": str(q.get("location", "")).strip() or "United States"}
                  for q in body["queries"] or [] if str(q.get("q", "")).strip()]
            patch["serpapi_queries"] = qs
        summary = ("paused" if patch.get("serpapi_paused") else "resumed") if "serpapi_paused" in patch else ""
        if "serpapi_queries" in patch:
            summary = (summary + "; " if summary else "") + f"{len(patch['serpapi_queries'])} searches"
        user_settings.save("google-jobs", {"discovery": patch}, "Google Jobs: " + (summary or "saved"))
        return JSONResponse({"saved": True, **patch})

    @app.post("/api/settings/keywords")
    async def save_keywords(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, db = ctx()
        terms, seen = [], set()
        for t in body.get("terms") or []:
            term = _words([t.get("term")])
            if not term or term[0] in seen:
                continue
            seen.add(term[0])
            entry = {"term": term[0], "synonyms": [x for x in _words(t.get("synonyms")) if x != term[0]]}
            if t.get("domain"):
                entry["domain"] = True
            terms.append(entry)
        if not terms:
            raise HTTPException(400, "Keep at least one keyword")
        before = [t.get("term") for t in cfg.skills.get("terms") or []]
        d = _diff_words(before, [t["term"] for t in terms])
        user_settings.save("keywords", {"skills": {"terms": terms}}, "ATS keywords: " + (d or "synonyms or domain changed"))
        for term in body.get("dequeue") or []:          # "Add as keyword" from the "I have this" queue
            db.unqueue_for_master(term)
        return JSONResponse({"saved": True, "count": len(terms)})

    @app.post("/api/companies/detect")
    async def detect_company(req: Request) -> JSONResponse:
        found = user_settings.detect_company((await req.json()).get("url", ""))
        if not found:
            raise HTTPException(400, "The agent cannot read that site. It works with Greenhouse, Lever, Ashby, Workday and SmartRecruiters links.")
        return JSONResponse(found)

    @app.post("/api/companies/test")
    def test_company(body: dict) -> JSONResponse:
        """Lists the company's open jobs once, and how many have titles you search for. No Claude usage."""
        cfg, _ = ctx()
        try:
            c = user_settings.clean_company(body)
        except ValueError as e:
            raise HTTPException(400, str(e))
        from . import sources
        try:
            posts = sources.fetch_company(c, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
        except Exception as e:
            return JSONResponse({"ok": False, "error": f"Could not read the job site: {e}"[:300]})
        match = [p.title for p in posts if validate.title_relevant(p.title, cfg.raw)]
        return JSONResponse({"ok": True, "total": len(posts), "matching": len(match), "sample": match[:5]})

    @app.post("/api/companies/add")
    async def add_company(req: Request) -> JSONResponse:
        cfg, _ = ctx()
        try:
            c = user_settings.clean_company(await req.json())
        except ValueError as e:
            raise HTTPException(400, str(e))
        if any(x["name"].lower() == c["name"].lower() for x in cfg["companies_all"]):
            raise HTTPException(409, f"{c['name']} is already in the list")
        added = list((user_settings.read().get("companies") or {}).get("added") or [])
        user_settings.save("companies", {"companies": {"added": added + [c]}}, f"Companies: added {c['name']} ({c['type']})")
        return JSONResponse({"saved": True, "company": c})

    @app.post("/api/companies/remove")
    async def remove_company(req: Request) -> JSONResponse:
        name = (await req.json()).get("name", "")
        st = user_settings.read().get("companies") or {}
        added = [c for c in st.get("added") or [] if c.get("name") != name]
        if len(added) == len(st.get("added") or []):
            raise HTTPException(400, "Only companies added on this page can be removed; pause the others")
        user_settings.save("companies", {"companies": {"added": added, "paused": [p for p in st.get("paused") or [] if p != name]}},
                           f"Companies: removed {name}")
        return JSONResponse({"saved": True})

    def affected(cfg, db: DB) -> dict:
        """Resumes in the latest run made from an older master, and how many a quick update covers."""
        run = db.last_run("discover")
        keys, quick = [], []
        for r in db.postings(run["id"], "shortlisted") if run else []:
            st = master_state(cfg, db, db.draft(r["key"]))
            if st["stale"]:
                keys.append(r["key"])
                if st["quick"]:
                    quick.append(r["key"])
        return {"keys": keys, "quick": quick}

    @app.post("/api/master/preview")
    async def master_preview(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, _ = ctx()
        section = body.get("section")
        if section not in MASTER_SECTIONS:
            raise HTTPException(400, "Unknown section")
        md = master_text(cfg)
        try:
            new, changed, summary = master_change(md, section, body)
        except KeyError as e:
            raise HTTPException(400, str(e))
        return JSONResponse({"diff": section_diff(md, new), "checks": master_checks(md, new, section, body),
                             "summary": summary, "changed": changed})

    @app.post("/api/master/save")
    async def master_save(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, db = ctx()
        section = body.get("section")
        if section not in MASTER_SECTIONS:
            raise HTTPException(400, "Unknown section")
        md = master_text(cfg)
        new, changed, summary = master_change(md, section, body)
        if not changed:
            return JSONResponse({"saved": False, "message": "Nothing changed"})
        note = (body.get("note") or "").strip()
        try:
            vid = master_store.save(db, master_path(cfg), body.get("base", ""), new, summary + (f" · {note}" if note else ""), changed)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        except OSError:
            raise HTTPException(409, RO_HELP)
        for term in body.get("dequeue") or []:          # skills added from the "I have this" queue
            db.unqueue_for_master(term)
        queue.drafts.submit(lambda: pipeline._profile(*ctx()[:1], new))   # rebuild the skills index once
        aff = affected(cfg, db)
        return JSONResponse({"saved": True, "version": vid, "summary": summary, "affected": len(aff["keys"]),
                             "quick": len(aff["quick"]), "gaps_only": all(t.startswith("known gaps") for t in changed)})

    @app.post("/api/master/restore")
    async def master_restore(req: Request) -> JSONResponse:
        cfg, db = ctx()
        v = master_store.version(db, int((await req.json()).get("id", 0)))
        if not v or not v["file"]:
            raise HTTPException(404, "That version has no saved copy to restore")
        old = (master_store.versions_dir(master_path(cfg)) / v["file"]).read_text(encoding="utf-8")
        md = master_text(cfg)
        a, b = master_store.section_hashes(md), master_store.section_hashes(old)
        changed = sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))
        try:
            vid = master_store.save(db, master_path(cfg), master_store.fingerprint(md), old, f"Restored version {v['id']}", changed)
        except OSError:
            raise HTTPException(409, RO_HELP)
        return JSONResponse({"saved": True, "version": vid})

    @app.get("/api/master/version/{vid}")
    def master_version_diff(vid: int) -> JSONResponse:
        cfg, db = ctx()
        v = master_store.version(db, vid)
        if not v or not v["file"]:
            raise HTTPException(404, "No saved copy of that version")
        d = master_store.versions_dir(master_path(cfg))
        with db.conn() as c:
            prev = c.execute("SELECT * FROM master_version WHERE id<? AND file IS NOT NULL ORDER BY id DESC LIMIT 1", (vid,)).fetchone()
        new = (d / v["file"]).read_text(encoding="utf-8")
        old = (d / prev["file"]).read_text(encoding="utf-8") if prev else new
        return JSONResponse({"diff": section_diff(old, new), "previous": prev["id"] if prev else None})

    @app.post("/api/master/quick-update")
    async def quick_update(req: Request) -> JSONResponse:
        """Patches the Certifications section of resumes made from an older master. No Claude usage."""
        body = await req.json()
        cfg, db = ctx()
        keys = body.get("keys") or affected(cfg, db)["quick"]
        last = master_store.latest(db)
        new_master = master_text(cfg)
        done, skipped = [], []
        for key in keys:
            d = db.draft(key)
            st = master_state(cfg, db, d)
            if not st["stale"] or not st["quick"]:
                skipped.append({"key": key, "why": "needs a redraft" if st["stale"] else "already current"})
                continue
            base = master_store.version(db, d["master_version"]) if d["master_version"] else None
            if base is None:
                with db.conn() as c:
                    base = c.execute("SELECT * FROM master_version ORDER BY id LIMIT 1").fetchone()
            old_master = None
            if base and base["file"]:
                p = master_store.versions_dir(master_path(cfg)) / base["file"]
                old_master = p.read_text(encoding="utf-8") if p.exists() else None
            notes = []
            with db.conn() as c:
                for col in ("markdown", "edited_markdown"):
                    if d[col]:
                        new_md, n = master_store.quick_update(d[col], old_master, new_master)
                        c.execute(f"UPDATE draft SET {col}=? WHERE key=?", (new_md, key))
                        notes = notes or n
                c.execute("UPDATE draft SET master_version=? WHERE key=?", (last["id"], key))
            done.append({"key": key, "notes": notes})
        return JSONResponse({"updated": done, "skipped": skipped})

    @app.post("/api/redraft")
    async def redraft(req: Request) -> JSONResponse:
        """Drafts roles again from the current master (uses Claude). A resume you edited is only redrafted when you
        say so, because the redraft replaces your edit."""
        body = await req.json()
        cfg, db = ctx()
        started, blocked = [], []
        for key in body.get("keys") or []:
            d = db.draft(key)
            if not db.posting(key):
                continue
            if d and d["edited_markdown"] and not body.get("discard_edits"):
                blocked.append(key)
                continue
            if d and d["edited_markdown"]:
                db.save_edit(key, None, None, None)
            queue.submit_draft(key)
            started.append(key)
        return JSONResponse({"started": started, "blocked": blocked})

    def roles_change(cfg, body: dict) -> tuple[str, str, list[str], dict, str]:
        """(current master, new master, changed sections, settings patch, summary) for a Role families save."""
        md = master_text(cfg)
        fams = body.get("families") or []
        labels = [f.get("label", "").strip() for f in fams]
        if any(not l for l in labels) or len(set(map(str.lower, labels))) != len(labels):
            raise HTTPException(400, "Every role family needs its own name")
        if any(not (f.get("headline") or "").strip() for f in fams):
            raise HTTPException(400, "Every role family needs a headline")
        new = master_store.write_section(md, "headlines", [{"label": f["label"].strip(), "text": f["headline"].strip()} for f in fams])
        new = master_store.write_section(new, "summaries", body.get("summaries") or [])
        new = master_store.write_section(new, "positioning", body.get("positioning") or [])
        a, b = master_store.section_hashes(md), master_store.section_hashes(new)
        changed = sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t))
        fam_titles = [t for f in fams for t in _words(f.get("titles"))]
        titles = _words(list(body.get("unassigned") or []) + fam_titles)
        if not titles:
            raise HTTPException(400, "Keep at least one search title")
        patch = {"role_families": {f["label"].strip(): {"titles": _words(f.get("titles")), "summary": f.get("summary") or "",
                                                         "positioning": f.get("positioning") or ""} for f in fams},
                 "search": {"target_titles": titles}}
        old = role_families(cfg, md)
        before_l = [f["label"] for f in old["families"]]
        parts = []
        add = [l for l in labels if l not in before_l]
        rem = [l for l in before_l if l not in labels]
        if add:
            parts.append("added " + ", ".join(add))
        if rem:
            parts.append("removed " + ", ".join(rem))
        td = _diff_words(cfg.raw["search"].get("target_titles") or [], titles)
        if td:
            parts.append("search titles " + td)
        if changed and not add and not rem:
            parts.append("edited " + ", ".join(t.split("(")[0].strip().title() for t in changed))
        return md, new, changed, patch, "Role families: " + ("; ".join(parts) or "title assignments saved")

    @app.post("/api/roles/preview")
    async def roles_preview(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, _ = ctx()
        md, new, changed, patch, summary = roles_change(cfg, body)
        checks = master_checks(md, new, "roles", {})
        before = cfg.raw["search"].get("target_titles") or []
        return JSONResponse({"diff": section_diff(md, new), "checks": checks, "summary": summary, "changed": changed,
                             "titles": {"added": [t for t in patch["search"]["target_titles"] if t not in before],
                                        "removed": [t for t in before if t not in patch["search"]["target_titles"]]}})

    @app.post("/api/roles/save")
    async def roles_save(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, db = ctx()
        md, new, changed, patch, summary = roles_change(cfg, body)
        vid = None
        if changed:
            note = (body.get("note") or "").strip()
            try:
                vid = master_store.save(db, master_path(cfg), body.get("base", ""), new, summary + (f" · {note}" if note else ""), changed)
            except RuntimeError as e:
                raise HTTPException(409, str(e))
            except OSError:
                raise HTTPException(409, RO_HELP)
            queue.drafts.submit(lambda: pipeline._profile(*ctx()[:1], new))
        cur = user_settings.read().get("role_families") or {}
        patch["role_families"] = {**{k: None for k in cur if k not in patch["role_families"]}, **patch["role_families"]}
        user_settings.save("titles", patch, summary)
        aff = affected(cfg, db)
        return JSONResponse({"saved": True, "version": vid, "summary": summary, "affected": len(aff["keys"]) if changed else 0,
                             "quick": 0, "gaps_only": not changed})

    @app.post("/api/linkedin/family")
    async def linkedin_family(req: Request) -> JSONResponse:
        fam = (await req.json()).get("family", "")
        user_settings.save("linkedin", {"linkedin": {"family": fam}}, f"LinkedIn: copy text for {fam}")
        return JSONResponse({"saved": True})

    @app.post("/api/linkedin/copied")
    async def linkedin_copied(req: Request) -> JSONResponse:
        """Remembers what you copied to LinkedIn, so later master changes show as Changed."""
        body = await req.json()
        items = body.get("items") or [{"id": body.get("id"), "hash": body.get("hash")}]
        cur = (user_settings.read().get("linkedin") or {}).get("copied") or {}
        new = {**cur, **{i["id"]: i["hash"] for i in items if i.get("id")}}
        p = config_mod.DATA_DIR / user_settings.FILE                  # not a settings change worth a history entry
        s = user_settings.read()
        s.setdefault("linkedin", {})["copied"] = new
        p.write_text(user_settings._dump(s), encoding="utf-8")
        return JSONResponse({"saved": True})

    @app.post("/api/linkedin/import")
    async def linkedin_import(req: Request) -> JSONResponse:
        """Your LinkedIn data download (zip or one CSV), read in the browser and sent here. Only the headline, about,
        positions, skills and certifications are kept."""
        import base64
        body = await req.json()
        try:
            data = base64.b64decode(body.get("data", ""), validate=False)
            ex = linkedin.parse_export(data, body.get("name", ""))
        except (ValueError, zipfile.BadZipFile) as e:
            raise HTTPException(400, str(e) or "That file could not be read")
        ex["imported_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        (config_mod.DATA_DIR / "linkedin_import.json").write_text(json.dumps(ex), encoding="utf-8")
        return JSONResponse({"saved": True, "found": ex["found"], "positions": len(ex["positions"]), "skills": len(ex["skills"]),
                             "certifications": len(ex["certifications"]), "courses": len(ex.get("courses", []))})

    @app.post("/api/settings/advanced")
    async def save_advanced(req: Request) -> JSONResponse:
        body = await req.json()
        cfg, _ = ctx()
        sc_in, out = body.get("scoring") or {}, {}
        ints = {"fit_floor": (0, 100), "ats_floor": (0, 100), "ats_target": (0, 100), "max_revisions": (0, 2),
                "max_per_company": (0, 50), "recruiter_top_n": (0, 500), "detail_cache_days": (0, 90)}
        sc = {}
        for k, (lo, hi) in ints.items():
            if k in sc_in and str(sc_in[k]).strip() != "":
                try:
                    v = int(float(sc_in[k]))
                except (TypeError, ValueError):
                    raise HTTPException(400, f"{k.replace('_', ' ')} must be a number")
                if not lo <= v <= hi:
                    raise HTTPException(400, f"{k.replace('_', ' ')} must be between {lo} and {hi}")
                sc[k] = v
        if "guard_repair" in sc_in:
            sc["guard_repair"] = bool(sc_in["guard_repair"])
        w = sc_in.get("weights") or {}
        if w:
            try:
                a = float(w.get("ats"))
            except (TypeError, ValueError):
                raise HTTPException(400, "Weights must be numbers")
            if not 0 <= a <= 1:
                raise HTTPException(400, "The ATS weight must be between 0 and 1")
            sc["weights"] = {"ats": round(a, 2), "recruiter": round(1 - a, 2)}
        out["scoring"] = sc
        cl = body.get("claude") or {}
        models = {k: v for k, v in (cl.get("models") or {}).items() if v in ("haiku", "sonnet", "opus")}
        out["claude"] = {"models": models}
        if cl.get("model") in ("haiku", "sonnet", "opus"):
            out["claude"]["model"] = cl["model"]
        if str(cl.get("timeout_seconds", "")).strip():
            try:
                out["claude"]["timeout_seconds"] = max(30, min(900, int(cl["timeout_seconds"])))
            except (TypeError, ValueError):
                raise HTTPException(400, "Timeout must be a number of seconds")
        pd = body.get("pdf") or {}
        out["pdf"] = {k: pd[k] for k in ("default_template", "consulting_template") if pd.get(k) in pdf.PAGE_BUDGET}
        if "consulting_employers" in pd:
            out["pdf"]["consulting_employers"] = _words(pd["consulting_employers"], lower=False)
        nt = body.get("notify") or {}
        out["notify"] = {}
        for k in ("to", "sender"):
            v = str(nt.get(k, "")).strip()
            if v:
                if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v):
                    raise HTTPException(400, f"The {'recipient' if k == 'to' else 'sender'} address does not look like an email address")
                out["notify"][k] = v
        if str(nt.get("review_url", "")).strip():
            out["notify"]["review_url"] = str(nt["review_url"]).strip()
        changed = [k for k, v in sc.items() if (cfg.raw.get("scoring") or {}).get(k) != v]
        changed += [f"{t} model" for t, m in models.items() if ((cfg.raw.get("claude") or {}).get("models") or {}).get(t) != m]
        user_settings.save("advanced", out, "Advanced: " + (", ".join(c.replace("_", " ") for c in changed) or "saved"))
        return JSONResponse({"saved": True})

    @app.post("/api/settings/reset")
    async def reset_settings(req: Request) -> JSONResponse:
        area = (await req.json()).get("area")
        if area not in RESETTABLE:
            raise HTTPException(400, "Nothing to reset there")
        user_settings.save(area, RESETTABLE[area], f"{SETTINGS_SECTIONS[area][0]}: reset to the defaults in config")
        return JSONResponse({"saved": True})

    @app.post("/api/settings/restore")
    async def restore_settings(req: Request) -> JSONResponse:
        body = await req.json()
        try:
            user_settings.restore(body.get("id", ""), "after" if body.get("which") == "after" else "before")
        except KeyError:
            raise HTTPException(404, "That save is not in the history")
        return JSONResponse({"saved": True})

    @app.post("/api/filters")
    async def filters(req: Request) -> JSONResponse:
        saved = config_mod.save_overrides(await req.json())
        return JSONResponse({"saved": saved})

    return app
