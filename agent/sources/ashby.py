"""Ashby public job posting API: https://developers.ashbyhq.com/docs/public-job-posting-api"""
from __future__ import annotations

import re

from .. import http
from ..models import Posting
from ..text import parse_date, parse_pay

API = "https://api.ashbyhq.com/posting-api/job-board"
_board_cache: dict[str, list[dict]] = {}


def _board(slug: str, fresh: bool = False) -> list[dict]:
    if fresh or slug not in _board_cache:
        r = http.get(f"{API}/{slug}", params={"includeCompensation": "true"})
        r.raise_for_status()
        _board_cache[slug] = r.json().get("jobs", [])
    return _board_cache[slug]


def _pay(j: dict) -> tuple[int | None, int | None]:
    comp = j.get("compensation") or {}
    for c in comp.get("summaryComponents") or []:
        if c.get("compensationType") == "Salary" and "YEAR" in (c.get("interval") or "").upper():
            return c.get("minValue"), c.get("maxValue")
    return parse_pay(j.get("descriptionPlain") or "")


def to_posting(company: dict, j: dict) -> Posting:
    locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
    lo, hi = _pay(j)
    return Posting(
        company=company["name"], ats_type="ashby", ats_job_id=j["id"], title=j["title"].strip(),
        location="; ".join(l for l in locs if l), description=j.get("descriptionPlain") or "",
        apply_url=j.get("applyUrl") or j.get("jobUrl"), first_published=parse_date(j.get("publishedAt")),
        is_remote=bool(j.get("isRemote")) or (j.get("workplaceType") == "Remote"), pay_min=lo, pay_max=hi,
        extra={"slug": company["slug"], "job_url": j.get("jobUrl"), "remote_type": j.get("workplaceType") or ""},
    )


def list_postings(company: dict) -> list[Posting]:
    return [to_posting(company, j) for j in _board(company["slug"], fresh=True) if j.get("isListed", True)]


def check_open(p: Posting) -> tuple[bool, str, str]:
    jobs = _board(p.extra["slug"], fresh=True)
    hit = next((j for j in jobs if j["id"] == p.ats_job_id), None)
    if not hit or not hit.get("isListed", True):
        return False, "ashby api", "Job no longer listed on the Ashby job board"
    return True, "ashby api", f"Ashby job board lists {p.ats_job_id}"


def resolve_url(url: str):
    m = re.search(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", url, re.I)
    if not m:
        return None
    slug, job_id = m.group(1), m.group(2)

    def load() -> Posting | None:
        hit = next((j for j in _board(slug) if j["id"] == job_id), None)
        return to_posting({"name": slug.replace("-", " ").title(), "slug": slug}, hit) if hit else None

    return load
