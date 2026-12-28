"""The nine posting validation gates. A posting reaches the review page only if every gate passes.
Gates are never relaxed to fill the shortlist.

Cheap local gates run first (1, 3, 4, 6, 7, 8) so network checks (2, 5, 9) only run on survivors."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from . import browser, http, sources
from .models import Posting
from .text import excluded_states, mentions_state, parse_travel, us_status

log = logging.getLogger(__name__)

ATS_TYPES = {"greenhouse", "lever", "ashby", "workday", "amazon", "smartrecruiters", "web", "icims", "successfactors"}


@dataclass
class Result:
    passed: bool
    gate: str
    reason: str = ""
    evidence: str = ""


def ok(gate: str, evidence: str = "") -> Result:
    return Result(True, gate, "", evidence)


def fail(gate: str, reason: str, evidence: str = "") -> Result:
    return Result(False, gate, reason, evidence)


def now() -> datetime:
    return datetime.now(timezone.utc)


# Relevance (not a gate: irrelevant titles are counted, not logged)
def _has_word(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(phrase.lower().strip())}(?![a-z0-9])", text))


def title_relevant(title: str, cfg: dict) -> bool:
    """A target title, no excluded word (whole words, so "intern" does not drop "internal"), and for broad
    targets such as plain "product manager", at least one domain word from search.qualified_targets."""
    s = cfg["search"]
    t = Posting(company="", ats_type="", ats_job_id="", title=title, location="", description="", apply_url="").normalized_title
    # Exclusions also look inside parentheses, which the normalized title drops: "Solution Architect (Databricks)".
    full = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", title.lower())).strip()
    if any(_has_word(t, w) or _has_word(full, w) for w in s["exclude_title_words"]):
        return False
    target = next((w for w in s["target_titles"] if _has_word(t, w)), None)
    if not target:
        return False
    qualifiers = (s.get("qualified_targets") or {}).get(target)
    return not qualifiers or any(_has_word(t, q) for q in qualifiers)


def relevant(p: Posting, cfg: dict) -> bool:
    return title_relevant(p.title, cfg)


def real_requisition(req: str | None) -> bool:
    """A requisition id worth counting reposts for. Placeholders such as Stripe's "See Opening ID" have no digits and
    are shared by every posting, so counting them would mark every role as a repost."""
    return bool(req and re.search(r"\d", req))


# Gate 1
def g1_source(p: Posting) -> Result:
    if p.ats_type not in ATS_TYPES or not p.ats_job_id:
        return fail("1 source of record", "Not traceable to an employer applicant tracking system")
    return ok("1 source of record", f"{p.ats_type} job {p.ats_job_id}")


# Gate 3
def g3_fresh(p: Posting, cfg: dict) -> Result:
    """Fresh when the role was first published OR last updated within max_age_days (the newer date counts).
    Very old roles that were only edited or reposted are still stopped by gate 4 (max_open_days, max_reposts)."""
    if not p.first_published and not p.updated_at:
        return fail("3 freshness", "No posted or updated date available")
    limit = cfg["validation"]["max_age_days"]
    newest = max(d for d in (p.first_published, p.updated_at) if d)
    age = (now() - newest).days
    posted = p.first_published.date().isoformat() if p.first_published else "unknown"
    updated = f", updated {p.updated_at.date().isoformat()}" if p.updated_at and p.updated_at != p.first_published else ""
    if age > limit:
        return fail("3 freshness", f"Posted {posted}{updated}: newest date is {age} days ago (limit {limit})",
                    newest.date().isoformat())
    if p.extra.get("date_source") == "first_seen":
        return ok("3 freshness", f"First seen by the agent {posted} ({age} days); the site shows no posting date")
    if updated and p.updated_at > (p.first_published or p.updated_at):
        return ok("3 freshness", f"Posted {posted}{updated} ({age} days since the update)")
    return ok("3 freshness", f"First published {posted} ({age} days)")


# Gate 4
def g4_not_evergreen(p: Posting, cfg: dict, repost_count: int) -> Result:
    v = cfg["validation"]
    text = f"{p.title}\n{p.description}".lower()
    for w in v["evergreen_words"]:
        if w in text:
            return fail("4 not evergreen", f'Evergreen wording: "{w}"')
    if p.first_published and (now() - p.first_published).days > v["max_open_days"]:
        return fail("4 not evergreen", f"Open more than {v['max_open_days']} days")
    if repost_count > v["max_reposts"] + 1:
        return fail("4 not evergreen", f"Requisition {p.requisition_id} posted {repost_count} times")
    return ok("4 not evergreen")


# Gate 6
def far_places(spec: dict) -> list[str]:
    """Places of the New York City and New Jersey list (older configs kept them under the local lane)."""
    return spec.get("places") or spec.get("far_places") or spec.get("hybrid_only_places") or []


def is_far_place(location: str, spec: dict) -> bool:
    loc = location.lower()
    return (any(pl.lower() in loc for pl in far_places(spec))
            or any(mentions_state(location, st) for st in spec.get("states") or spec.get("far_states") or []))


def only_far(location: str, spec: dict) -> bool:
    """True when every listed location is a New York City or New Jersey place. Parts that name no place at all
    ("Remote", "US", "Hybrid") are ignored, so "Remote, New Jersey" counts but "California; New York" does not."""
    parts = [re.sub(r"^(?:or|and)\s+", "", x.strip(), flags=re.I)
             for x in re.split(r"[;|,\n]|\s/\s|\s(?:or|and)\s", location or "") if x.strip()]
    neutral = re.compile(r"^(?:\(?(?:remote|hybrid|on ?site|usa?|u\.s\.|united states(?: of america)?|anywhere|"
                         r"virtual|hq)\)?[\s()-]*)+$|^[A-Z]{2}$", re.I)
    named = [x for x in parts if not neutral.match(x) and not re.fullmatch(r"[A-Z]{2}", x)]
    return bool(named) and all(is_far_place(x, spec) for x in named)


def far_spec(cfg: dict) -> dict:
    lanes = cfg["search"]["lanes"]
    return lanes.get("nynj") or lanes["local"]


def lane_for(p: Posting, cfg: dict) -> str | None:
    """local, remote, nynj or None, in that order of preference. Every lane is United States only.
    local: a place near home, any arrangement (on site, hybrid or remote).
    remote: remote in the US (needs a US location or a US statement in the job text).
    nynj: New York City or New Jersey: on site, hybrid (only hybrid when require_hybrid is on), or remote when every
          listed location is in New York City or New Jersey."""
    country = us_status(p.location, p.description)
    if country == "non_us":
        return None
    remote = p.work_mode == "remote"       # hybrid and on site wording wins over a bare remote flag
    lanes = cfg["search"]["lanes"]
    loc = p.location.lower()
    if any(pl.lower() in loc for pl in lanes["local"]["places"]):
        return "local"
    spec = far_spec(cfg)
    nynj_only = "nynj" in lanes and only_far(p.location, spec)
    if remote and nynj_only:            # remote, but tied to New York City or New Jersey
        return "nynj"
    if remote and country == "us" and "remote" in lanes:
        return "remote"
    if is_far_place(p.location, spec):
        need_hybrid = spec.get("require_hybrid", spec.get("far_places_require_hybrid", False))
        if not need_hybrid or "hybrid" in f"{loc} {p.description[:6000].lower()}":
            return "nynj" if "nynj" in lanes else "local"
    return None


def g6_location(p: Posting, cfg: dict) -> tuple[Result, str | None]:
    lane = lane_for(p, cfg)
    if not lane:
        country = us_status(p.location, p.description)
        if country == "non_us":
            return fail("6 location", f"Outside the United States: {p.location}"), None
        if p.work_mode == "remote" and country == "unknown":
            return fail("6 location", f"Remote, but no US location is stated: {p.location or 'no location'}"), None
        mode = f" ({p.work_mode})" if p.work_mode in ("hybrid", "onsite") else ""
        return fail("6 location", f"Outside the search area{mode}: {p.location or 'no location'}"), None
    home = cfg["validation"]["home_state"]
    if lane == "remote" and home in excluded_states(p.description):
        return fail("6 location", f"Remote role not open to {home} residents"), None
    return ok("6 location", f"{lane}, {p.work_mode}: {p.location}"), lane


# Gate 7
def g7_filters(p: Posting, cfg: dict) -> Result:
    v = cfg["validation"]
    if p.pay_max and p.pay_max < v["min_base_pay"]:
        return fail("7 hard filters", f"Posted pay ${p.pay_min:,} to ${p.pay_max:,} is under ${v['min_base_pay']:,}")
    text = p.description.lower()
    for w in v["dealbreaker_words"]:
        if w in text:
            return fail("7 hard filters", f'Requires "{w}"')
    travel = parse_travel(p.description)
    if travel and travel > v["max_travel_percent"]:
        return fail("7 hard filters", f"{travel}% travel")
    note = f"${p.pay_min:,} to ${p.pay_max:,}" if p.pay_max else "pay not posted (flagged)"
    return ok("7 hard filters", note)


# Gate 8 (history part; one-per-company is applied during shortlist selection)
def g8_history(p: Posting, decided: set[str], seen_this_run: set[str]) -> Result:
    """Duplicates are decided by job ID (hiring system, company and the system's own job ID), never by title."""
    if p.key in decided:
        return fail("8 dedup", "Already reviewed (applied, rejected or marked not applicable)")
    if p.key in seen_this_run:
        return fail("8 dedup", f"Same job ID found twice in this run ({p.ats_job_id})")
    return ok("8 dedup")


# Gate 2
def g2_open(p: Posting, use_browser: bool = True) -> Result:
    try:
        is_open, method, evidence = sources.check_open(p)
    except requests.RequestException as e:
        is_open, method, evidence = False, f"{p.ats_type} api error", str(e)
    if is_open:
        return ok("2 open in ATS", f"{method}: {evidence}")
    if "error" in method and use_browser:
        ok_b, ev = browser.page_check(p.apply_url, p.title, p.requisition_id)
        return ok("2 open in ATS", f"browser: {ev}") if ok_b else fail("2 open in ATS", ev)
    return fail("2 open in ATS", evidence)


# Gate 5
def g5_apply_link(p: Posting, use_browser: bool = True) -> Result:
    if p.extra.get("browser_ok"):
        return ok("5 apply link", f"Same browser check as gate 2: {p.extra['browser_ok']}")
    if p.ats_type in ("greenhouse", "lever", "amazon"):
        try:
            r = http.get(p.apply_url, headers={"Accept": "text/html"})
        except requests.RequestException as e:
            return fail("5 apply link", f"Apply link did not load: {e}")
        if r.status_code >= 400:
            return fail("5 apply link", f"Apply link returned HTTP {r.status_code}")
        words = [w for w in re.findall(r"[a-z0-9]+", p.title.lower()) if len(w) > 3]
        body = r.text.lower()
        if words and sum(w in body for w in words) >= max(1, len(words) - 1) and ("apply" in body or "submit" in body):
            return ok("5 apply link", f"Apply page shows the job and a form ({p.apply_url})")
    if not use_browser:
        return fail("5 apply link", "Could not confirm the apply page without a browser")
    good, ev = browser.page_check(p.apply_url, p.title, p.requisition_id)
    return ok("5 apply link", ev) if good else fail("5 apply link", ev)


def local_gates(p: Posting, cfg: dict, repost_count: int, decided: set[str],
                seen: set[str]) -> tuple[list[Result], str | None]:
    """Runs gates 1, 6, 3, 4, 7, 8 and stops at the first failure. Location runs right after the source check, so a
    role outside the United States or the search area is reported as such, not as stale or evergreen."""
    results = [g1_source(p)]
    if not results[0].passed:
        return results, None
    r6, lane = g6_location(p, cfg)
    results.append(r6)
    if not r6.passed:
        return results, None
    for check in (lambda: g3_fresh(p, cfg), lambda: g4_not_evergreen(p, cfg, repost_count),
                  lambda: g7_filters(p, cfg), lambda: g8_history(p, decided, seen)):
        r = check()
        results.append(r)
        if not r.passed:
            return results, None
    return results, lane
