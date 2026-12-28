"""Greenhouse public job board API: https://developers.greenhouse.io/job-board.html"""
from __future__ import annotations

import re

from .. import http
from ..models import Posting
from ..text import html_to_text, is_remote_text, parse_date, parse_pay

API = "https://boards-api.greenhouse.io/v1/boards"


def apply_link(slug: str, job_id: str) -> str:
    # The embed form always shows this job's application, even when the company wraps
    # its careers site around Greenhouse (the absolute_url can land on a generic page).
    return f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={job_id}"


def to_posting(company: dict, j: dict) -> Posting:
    text = html_to_text(j.get("content"))
    loc = (j.get("location") or {}).get("name") or ""
    lo, hi = parse_pay(text)
    return Posting(
        company=company["name"], ats_type="greenhouse", ats_job_id=str(j["id"]), title=j["title"].strip(),
        location=loc, description=text, apply_url=apply_link(company["slug"], str(j["id"])),
        first_published=parse_date(j.get("first_published")), updated_at=parse_date(j.get("updated_at")),
        requisition_id=j.get("requisition_id"), is_remote=is_remote_text(loc, text), pay_min=lo, pay_max=hi,
        extra={"slug": company["slug"], "absolute_url": j.get("absolute_url")},
    )


def list_postings(company: dict) -> list[Posting]:
    r = http.get(f"{API}/{company['slug']}/jobs", params={"content": "true"})
    r.raise_for_status()
    return [to_posting(company, j) for j in r.json().get("jobs", [])]


def check_open(p: Posting) -> tuple[bool, str, str]:
    slug = p.extra["slug"]
    r = http.get(f"{API}/{slug}/jobs/{p.ats_job_id}")
    if r.status_code == 404:
        return False, "greenhouse api", "Job board API returned 404 (job closed or removed)"
    r.raise_for_status()
    return True, "greenhouse api", f"Job board API lists job {p.ats_job_id} as open"


def resolve_url(url: str):
    m = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([a-z0-9_-]+)/jobs/(\d+)", url, re.I) \
        or re.search(r"greenhouse\.io/embed/job_app\?for=([a-z0-9_-]+)&token=(\d+)", url, re.I)
    if not m:
        return None
    slug, job_id = m.group(1), m.group(2)

    def load() -> Posting | None:
        r = http.get(f"{API}/{slug}/jobs/{job_id}")
        if r.status_code != 200:
            return None
        j = r.json()
        name = (j.get("company_name") or slug).strip()
        return to_posting({"name": name, "slug": slug}, j)

    return load
