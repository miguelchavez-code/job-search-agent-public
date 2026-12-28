"""Lever public postings API: https://github.com/lever/postings-api"""
from __future__ import annotations

import re

from .. import http
from ..models import Posting
from ..text import html_to_text, parse_date, parse_pay

API = "https://api.lever.co/v0/postings"


def to_posting(company: dict, j: dict) -> Posting:
    parts = [j.get("descriptionPlain") or html_to_text(j.get("description"))]
    for block in j.get("lists") or []:
        parts.append(block.get("text", ""))
        parts.append(html_to_text(block.get("content")))
    parts.append(j.get("additionalPlain") or "")
    text = "\n".join(p for p in parts if p)
    cats = j.get("categories") or {}
    loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
    sr = j.get("salaryRange") or {}
    lo, hi = (sr.get("min"), sr.get("max")) if sr.get("interval", "per-year-salary") == "per-year-salary" else (None, None)
    if not lo:
        lo, hi = parse_pay(text)
    return Posting(
        company=company["name"], ats_type="lever", ats_job_id=j["id"], title=j["text"].strip(), location=loc,
        description=text, apply_url=j.get("applyUrl") or j.get("hostedUrl"),
        first_published=parse_date(j.get("createdAt")), is_remote=(j.get("workplaceType") == "remote"),
        pay_min=lo, pay_max=hi, extra={"slug": company["slug"], "hosted_url": j.get("hostedUrl"),
               "remote_type": j.get("workplaceType") or ""},
    )


def list_postings(company: dict) -> list[Posting]:
    r = http.get(f"{API}/{company['slug']}", params={"mode": "json"})
    r.raise_for_status()
    return [to_posting(company, j) for j in r.json()]


def check_open(p: Posting) -> tuple[bool, str, str]:
    r = http.get(f"{API}/{p.extra['slug']}/{p.ats_job_id}", params={"mode": "json"})
    if r.status_code == 404:
        return False, "lever api", "Postings API returned 404 (posting closed)"
    r.raise_for_status()
    return True, "lever api", f"Postings API lists {p.ats_job_id} as published"


def resolve_url(url: str):
    m = re.search(r"jobs\.lever\.co/([a-z0-9_-]+)/([0-9a-f-]{36})", url, re.I)
    if not m:
        return None
    slug, job_id = m.group(1), m.group(2)

    def load() -> Posting | None:
        r = http.get(f"{API}/{slug}/{job_id}", params={"mode": "json"})
        return to_posting({"name": slug.title(), "slug": slug}, r.json()) if r.status_code == 200 else None

    return load
