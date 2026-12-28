"""Workday career sites. Workday has no official public API; career sites load their data from
/wday/cxs/{tenant}/{site}/... JSON endpoints, which this module reads at a low, polite rate.
If an employer blocks these endpoints, the browser check in validate.py confirms open status instead."""
from __future__ import annotations

import logging
import re

from .. import http
from . import _cache
from ..models import Posting
from ..text import html_to_text, is_remote_text, parse_date, parse_pay, parse_workday_posted_on, us_status

log = logging.getLogger(__name__)
US_NAMES = {"united states of america", "united states", "usa", "us"}
_us_facets: dict[str, dict] = {}     # per career site, for this run: {} when the site offers no country filter


def _base(c: dict) -> str:
    return f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}"


def _detail(c: dict, path: str) -> dict | None:
    r = http.get(_base(c) + path)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json().get("jobPostingInfo")


def to_posting(c: dict, path: str, info: dict, posted_on: str = "") -> Posting:
    text = html_to_text(info.get("jobDescription"))
    loc = info.get("location") or ""
    extra_locs = info.get("additionalLocations") or []
    if extra_locs:
        loc = "; ".join([loc, *extra_locs])
    lo, hi = parse_pay(text)
    first = parse_date(info.get("startDate")) or parse_workday_posted_on(info.get("postedOn") or posted_on)
    return Posting(
        company=c["name"], ats_type="workday", ats_job_id=info.get("jobReqId") or info.get("id") or path,
        title=info.get("title", "").strip(), location=loc, description=text,
        apply_url=info.get("externalUrl") or f"https://{c['host']}/en-US/{c['site']}{path}",
        first_published=first, requisition_id=info.get("jobReqId"),
        is_remote=is_remote_text(loc + " " + (info.get("remoteType") or ""), text), pay_min=lo, pay_max=hi,
        extra={"remote_type": info.get("remoteType") or "", "host": c["host"], "tenant": c["tenant"], "site": c["site"], "path": path,
               "can_apply": info.get("canApply"), "posted_on": info.get("postedOn") or posted_on},
    )


def find_us_facet(facets) -> dict:
    """{facetParameter: [id]} that limits a Workday search to the United States, or {} when the site has no
    country filter. Facets can be nested in groups (for example locationMainGroup > locationCountry)."""
    stack = list(facets or [])
    while stack:
        f = stack.pop()
        if not isinstance(f, dict):
            continue
        param = f.get("facetParameter") or ""
        for v in f.get("values") or []:
            if isinstance(v, dict) and v.get("values") is not None and v.get("facetParameter"):
                stack.append(v)            # a nested facet group
                continue
            if "country" in param.lower() and str(v.get("descriptor", "")).strip().lower() in US_NAMES and v.get("id"):
                return {param: [v["id"]]}
    return {}


def us_filter(c: dict) -> dict:
    """The site's United States filter, read once per run from an unfiltered search (one extra request)."""
    key = f"{c['host']}/{c['site']}"
    if c.get("us_only", True) is False:
        return {}
    if key not in _us_facets:
        try:
            r = http.post(_base(c) + "/jobs", json={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""},
                          headers={"Content-Type": "application/json"})
            r.raise_for_status()
            _us_facets[key] = find_us_facet(r.json().get("facets"))
        except Exception as e:   # no filter: the listing check below still drops jobs abroad
            log.info("%s: no Workday country filter (%s)", c.get("name"), e)
            _us_facets[key] = {}
    return _us_facets[key]


def listed_abroad(item: dict) -> bool:
    """True only when the search result itself clearly places the job outside the United States.
    Unclear text ("2 Locations", "Remote", blank) returns False, so the full location check decides later."""
    return us_status(item.get("locationsText") or "", "") == "non_us"


def list_postings(c: dict, title_ok=None) -> list[Posting]:
    seen: dict[str, str] = {}
    facets = us_filter(c)
    for q in c.get("search") or [""]:
        offset = 0
        while offset < 100:
            r = http.post(_base(c) + "/jobs", json={"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": q},
                          headers={"Content-Type": "application/json"})
            r.raise_for_status()
            data = r.json()
            items = data.get("jobPostings") or []
            for it in items:
                if not it.get("externalPath"):
                    continue
                if title_ok and not title_ok(it.get("title") or ""):
                    continue
                if listed_abroad(it):      # skip the detail request for jobs outside the United States
                    continue
                seen.setdefault(it["externalPath"], it.get("postedOn", ""))
            offset += 20
            if offset >= int(data.get("total") or 0) or not items:
                break
    out = []
    for path, posted_on in seen.items():
        # Skip detail calls for listings Workday itself already reports as 30+ days old.
        if "30+" in posted_on:
            out.append(Posting(company=c["name"], ats_type="workday", ats_job_id=path, title="(not fetched)",
                               location="", description="", apply_url=f"https://{c['host']}/en-US/{c['site']}{path}",
                               first_published=parse_workday_posted_on(posted_on),
                               extra={"host": c["host"], "tenant": c["tenant"], "site": c["site"], "path": path,
                                      "posted_on": posted_on, "skipped_detail": True}))
            continue
        info = _cache.get_or_fetch(f"workday:{c['host']}{path}", lambda: _detail(c, path))
        if info:
            out.append(to_posting(c, path, info, posted_on))
    return out


def check_open(p: Posting) -> tuple[bool, str, str]:
    c = {"host": p.extra["host"], "tenant": p.extra["tenant"], "site": p.extra["site"]}
    try:
        info = _detail(c, p.extra["path"])
    except Exception as e:  # blocked or changed endpoint: let the browser check decide
        return False, "workday api error", f"Workday endpoint unavailable ({e}); browser check required"
    if not info:
        return False, "workday api", "Workday returned no posting (closed or removed)"
    if info.get("canApply") is False:
        return False, "workday api", "Workday marks this posting as not accepting applications"
    return True, "workday api", f"Workday lists requisition {info.get('jobReqId')} with an apply action"


def resolve_url(url: str):
    m = re.search(r"https://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/]+)(/job/[^?#]+)", url)
    if not m:
        return None
    tenant, wd, site, path = m.groups()
    c = {"name": tenant.title(), "host": f"{tenant}.{wd}.myworkdayjobs.com", "tenant": tenant, "site": site}

    def load() -> Posting | None:
        info = _detail(c, path)
        return to_posting(c, path, info) if info else None

    return load
