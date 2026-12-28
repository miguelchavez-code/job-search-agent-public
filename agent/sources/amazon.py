"""Amazon and AWS jobs, from the JSON feed behind amazon.jobs search (https://www.amazon.jobs/en/search.json).

Amazon runs its own applicant tracking system, so the job page on amazon.jobs is the source of record.
A posting counts as open while its job page still loads and shows the title."""
from __future__ import annotations

import re

from .. import http
from ..models import Posting
from ..text import html_to_text, parse_date, parse_pay

SITE = "https://www.amazon.jobs"


def _location(j: dict) -> tuple[str, bool]:
    raw = j.get("normalized_location") or j.get("location") or ""
    remote = "virtual" in raw.lower() or "remote" in raw.lower()
    parts = [j.get("city"), j.get("state")]
    loc = ", ".join(p for p in parts if p)
    if (j.get("country_code") or "").upper() in ("USA", "US"):
        loc = f"{loc}, United States" if loc else "United States"
    if remote:
        loc = f"Remote, {loc}" if loc else "Remote, United States"
    return loc or raw, remote


def to_posting(company: dict, j: dict) -> Posting:
    text = "\n\n".join(html_to_text(j.get(k)) for k in ("description", "basic_qualifications", "preferred_qualifications")
                       if j.get(k))
    loc, remote = _location(j)
    lo, hi = parse_pay(text)
    path = j.get("job_path") or f"/en/jobs/{j.get('id_icims')}"
    return Posting(
        company=company["name"], ats_type="amazon", ats_job_id=str(j.get("id_icims") or j.get("id")),
        title=(j.get("title") or "").strip(), location=loc, description=text, apply_url=SITE + path,
        first_published=parse_date(j.get("posted_date")), updated_at=parse_date(j.get("updated_time")),
        requisition_id=str(j.get("id_icims") or "") or None, is_remote=remote, pay_min=lo, pay_max=hi,
        extra={"job_path": path, "team": (j.get("team") or {}).get("label") if isinstance(j.get("team"), dict) else j.get("team")},
    )


def list_postings(company: dict, title_ok=None) -> list[Posting]:
    seen: dict[str, Posting] = {}
    for q in company.get("search") or ["solutions architect"]:
        offset = 0
        while offset < company.get("max_per_search", 200):
            r = http.get(f"{SITE}/en/search.json", params={
                "base_query": q, "country": "USA", "result_limit": 100, "offset": offset, "sort": "recent"})
            r.raise_for_status()
            jobs = r.json().get("jobs") or []
            for j in jobs:
                if title_ok and not title_ok(j.get("title") or ""):
                    continue
                p = to_posting(company, j)
                seen.setdefault(p.ats_job_id, p)
            offset += 100
            if len(jobs) < 100:
                break
    return list(seen.values())


def check_open(p: Posting) -> tuple[bool, str, str]:
    url = p.apply_url if p.apply_url.startswith(SITE) else SITE + p.extra.get("job_path", "")
    r = http.get(url, headers={"Accept": "text/html"}, allow_redirects=True)
    if r.status_code == 404 or "/jobs/" not in r.url:
        return False, "amazon.jobs", "Job page no longer exists"
    if r.status_code >= 400:
        return False, "amazon.jobs error", f"HTTP {r.status_code}"
    words = [w for w in re.findall(r"[a-z0-9]+", p.title.lower()) if len(w) > 3]
    body = r.text.lower()
    if words and sum(w in body for w in words) < max(1, len(words) - 1):
        return False, "amazon.jobs", "Job page no longer shows this title"
    return True, "amazon.jobs", f"Job {p.ats_job_id} page is live"


def resolve_url(url: str):
    m = re.search(r"amazon\.jobs/(?:[a-z]{2}/)?jobs/(\d+)", url)
    if not m:
        return None
    job_id = m.group(1)

    def load() -> Posting | None:
        r = http.get(f"{SITE}/en/search.json", params={"base_query": job_id, "result_limit": 10})
        r.raise_for_status()
        hit = next((j for j in r.json().get("jobs") or [] if str(j.get("id_icims")) == job_id), None)
        return to_posting({"name": "Amazon"}, hit) if hit else None

    return load
