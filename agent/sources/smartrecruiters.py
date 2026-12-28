"""SmartRecruiters public Posting API: https://developers.smartrecruiters.com/docs/posting-api
Used by ServiceNow and others. The API's posting record is the source of record; a 404 means closed."""
from __future__ import annotations

import re

from .. import http
from . import _cache
from ..models import Posting
from ..text import html_to_text, is_remote_text, parse_date, parse_pay

API = "https://api.smartrecruiters.com/v1/companies"


def _detail(company_id: str, posting_id: str) -> dict | None:
    r = http.get(f"{API}/{company_id}/postings/{posting_id}")
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def to_posting(company: dict, d: dict) -> Posting:
    sections = (d.get("jobAd") or {}).get("sections") or {}
    text = "\n\n".join(html_to_text((sections.get(k) or {}).get("text"))
                       for k in ("jobDescription", "qualifications", "additionalInformation") if sections.get(k))
    loc_d = d.get("location") or {}
    loc = ", ".join(x for x in (loc_d.get("city"), loc_d.get("region"), (loc_d.get("country") or "").upper()) if x)
    if (loc_d.get("country") or "").lower() == "us":
        loc = loc.replace(", US", ", United States")
    remote = bool(loc_d.get("remote")) or is_remote_text(loc, text)
    if remote and "remote" not in loc.lower():
        loc = f"Remote, {loc}"
    lo, hi = parse_pay(text)
    return Posting(
        company=company["name"], ats_type="smartrecruiters", ats_job_id=str(d["id"]), title=(d.get("name") or "").strip(),
        location=loc, description=text, apply_url=d.get("postingUrl") or d.get("applyUrl") or "",
        first_published=parse_date(d.get("releasedDate")), requisition_id=d.get("refNumber"),
        is_remote=remote, pay_min=lo, pay_max=hi, extra={"company_id": company["company_id"]},
    )


def list_postings(company: dict, title_ok=None) -> list[Posting]:
    cid = company["company_id"]
    ids: dict[str, None] = {}
    for q in company.get("search") or [""]:
        offset = 0
        while offset < 300:
            r = http.get(f"{API}/{cid}/postings", params={"q": q, "country": "us", "limit": 100, "offset": offset})
            r.raise_for_status()
            data = r.json()
            items = data.get("content") or []
            for it in items:
                if title_ok and not title_ok(it.get("name") or ""):
                    continue
                ids.setdefault(str(it["id"]), None)
            offset += 100
            if offset >= int(data.get("totalFound") or 0) or not items:
                break
    out = []
    for pid in ids:
        d = _cache.get_or_fetch(f"smartrecruiters:{cid}:{pid}", lambda: _detail(cid, pid))
        if d:
            out.append(to_posting(company, d))
    return out


def check_open(p: Posting) -> tuple[bool, str, str]:
    try:
        d = _detail(p.extra.get("company_id") or _company_from_url(p.apply_url), p.ats_job_id)
    except Exception as e:
        return False, "smartrecruiters api error", str(e)
    if not d or d.get("active") is False:
        return False, "smartrecruiters api", "SmartRecruiters no longer lists this posting"
    return True, "smartrecruiters api", f"SmartRecruiters lists posting {p.ats_job_id}"


def _company_from_url(url: str) -> str:
    m = re.search(r"smartrecruiters\.com/([^/]+)/", url or "")
    return m.group(1) if m else ""


def resolve_url(url: str):
    m = re.search(r"jobs\.smartrecruiters\.com/([^/]+)/(\d+)", url)
    if not m:
        return None
    cid, pid = m.groups()

    def load() -> Posting | None:
        d = _detail(cid, pid)
        return to_posting({"name": cid, "company_id": cid}, d) if d else None

    return load
