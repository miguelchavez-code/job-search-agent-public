"""Optional SerpApi Google Jobs discovery. Search results are leads only: each lead must point to a hiring system
the agent can read directly (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, amazon.jobs). That posting is
then loaded and validated from that system; nothing from the search result itself is trusted.

serpapi_leads returns the leads plus a report, so every run records what Google Jobs returned, how many results
pointed to a readable hiring system, and which sites the rest pointed to (LinkedIn, Indeed and so on)."""
from __future__ import annotations

import logging
import os
from collections import Counter
from urllib.parse import urlparse

from . import http
from .models import Posting
from .sources import resolve_url

log = logging.getLogger(__name__)


def _site(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host or "no link"


def serpapi_leads(queries: list[dict]) -> tuple[list[Posting], dict]:
    key = os.environ.get("SERPAPI_KEY")
    report = {"enabled": bool(key and queries), "key_set": bool(key), "queries": [], "results": 0, "readable": 0,
              "loaded": 0, "other_sites": []}
    if not report["enabled"]:
        return [], report
    found: dict[str, Posting] = {}
    other: Counter = Counter()
    for q in queries:
        row = {"q": q["q"], "location": q.get("location", "United States"), "results": 0, "readable": 0, "loaded": 0,
               "error": ""}
        report["queries"].append(row)
        try:
            r = http.get("https://serpapi.com/search.json",
                         params={"engine": "google_jobs", "q": q["q"], "location": row["location"],
                                 "hl": "en", "gl": "us", "api_key": key})
            data = r.json() if r.content else {}
        except Exception as e:  # network or JSON error: record it and move on
            row["error"] = f"{type(e).__name__}: {e}"[:200]
            log.warning("SerpApi query failed: %s (%s)", q["q"], row["error"])
            continue
        if r.status_code != 200 or data.get("error"):
            # SerpApi explains problems in an "error" field: invalid key, out of searches, no results, and so on.
            row["error"] = str(data.get("error") or f"HTTP {r.status_code}")[:200]
            if "hasn't returned any results" not in row["error"]:
                log.warning("SerpApi query failed: %s (%s)", q["q"], row["error"])
                continue
        jobs = data.get("jobs_results", []) or []
        row["results"] = len(jobs)
        for job in jobs:
            links = [o.get("link", "") for o in job.get("apply_options") or []]
            loader = next((l for l in (resolve_url(u) for u in links) if l), None)
            if not loader:
                other.update({_site(links[0]) if links else "no link"})
                continue
            row["readable"] += 1
            try:
                p = loader()
            except Exception as e:  # one bad lead must not stop the run
                log.info("Could not load lead for %s: %s", job.get("title"), e)
                p = None
            if p:
                row["loaded"] += 1
                p.source = "serpapi"
                found.setdefault(p.key, p)
        log.info("SerpApi '%s' (%s): %d results, %d on a readable hiring system, %d loaded%s", q["q"], row["location"],
                 row["results"], row["readable"], row["loaded"], f", note: {row['error']}" if row["error"] else "")
    for k in ("results", "readable", "loaded"):
        report[k] = sum(q[k] for q in report["queries"])
    report["other_sites"] = other.most_common(8)
    log.info("SerpApi produced %d leads on readable hiring systems from %d results", len(found), report["results"])
    return list(found.values()), report
