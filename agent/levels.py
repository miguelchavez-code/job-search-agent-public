"""Levels.fyi pay estimate: additional information for shortlisted roles, never an input to the gates or scores.

Levels.fyi publishes a Markdown summary of each company's pay by job family for AI tools, for example
https://www.levels.fyi/companies/microsoft/salaries/solution-architect/locations/united-states.md
The figures are crowdsourced TOTAL compensation (base + annualized stock + bonus), so they read higher than the
base pay a posting shows. The minimum pay filter keeps using posted pay only.

The /locations/united-states variant is used because the plain company page falls back to the country with the
most submissions (India for Amdocs and Accenture, Germany for SAP). A result is kept only when the page says
United States and USD. Results are cached for 30 days. Levels.fyi asks for attribution, which the page shows."""
from __future__ import annotations

import logging
import re

from . import http

log = logging.getLogger(__name__)

BASE = "https://www.levels.fyi"
ATTRIBUTION = "Data source: Levels.fyi (https://www.levels.fyi)"
CACHE_DAYS = 30

# Posting title -> Levels.fyi job family. First match wins, so the more specific patterns come first.
FAMILIES = [
    (r"technical program manager", "technical-program-manager", "Technical Program Manager"),
    (r"product manager|product owner|head of product", "product-manager", "Product Manager"),
    (r"business analyst|business systems analyst|business process", "business-analyst", "Business Analyst"),
    (r"solutions? engineer|sales engineer|presales|pre sales|pre-sales", "sales-engineer", "Sales Engineer"),
    (r"architect|solutions? consultant|technical consultant", "solution-architect", "Solution Architect"),
]


def family_for(title: str) -> tuple[str, str] | None:
    t = title.lower()
    for pat, slug, label in FAMILIES:
        if re.search(pat, t):
            return slug, label
    return None


def company_slug(name: str, company_cfg: dict | None = None) -> str:
    """Levels.fyi company slug: an explicit levels_slug in config.yaml wins, else the name in lowercase with dashes."""
    if company_cfg and company_cfg.get("levels_slug"):
        return company_cfg["levels_slug"]
    return re.sub(r"[^a-z0-9]+", "-", name.lower().replace("&", " and ")).strip("-")


def _money(s: str) -> int | None:
    m = re.search(r"\$([\d,]+)", s)
    return int(m.group(1).replace(",", "")) if m else None


def parse(md: str) -> dict | None:
    """Pull the US median, the per level medians and the submission count from a Levels.fyi .md page."""
    field = lambda name: (re.search(rf"\*\*{name}:\*\*\s*([^\n]+)", md) or [None, ""])[1].strip()
    if "united states" not in field("Location").lower() or "USD" not in field("Currency"):
        return None
    median_line = re.search(r"Median Total Compensation:\s*([^\n]+)", md)
    median = _money(median_line.group(1)) if median_line else None
    if not median:
        return None
    levels = []
    block = re.search(r"### Levels Breakdown(.*?)(?:\n---|\n## )", md, re.S)
    for row in re.findall(r"^\|\s*([^|]+?)\s*\|\s*(\$[\d,]+)\s*\|", block.group(1) if block else "", re.M):
        if row[0].lower() != "level":
            levels.append({"level": row[0], "median": _money(row[1])})
    n = re.search(r"tracks ([\d,]+) ", md)
    return {"median": median, "levels": levels, "submissions": int(n.group(1).replace(",", "")) if n else None,
            "low": min((l["median"] for l in levels), default=None),
            "high": max((l["median"] for l in levels), default=None)}


def fetch(slug: str, family: str) -> dict | None:
    url = f"{BASE}/companies/{slug}/salaries/{family}/locations/united-states.md"
    r = http.get(url, headers={"Accept": "text/markdown, text/plain, */*"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return parse(r.text)


def estimate(db, company: str, title: str, company_cfg: dict | None = None) -> dict:
    """Pay estimate for one role, cached. Always returns a dict; status says whether there is data."""
    fam = family_for(title)
    if not fam:
        return {"status": "no_family", "note": "No matching Levels.fyi job family for this title"}
    slug = company_slug(company, company_cfg)
    family, label = fam
    page = f"{BASE}/companies/{slug}/salaries/{family}/locations/united-states"
    key = f"levels:{slug}:{family}"
    data = db.cache_get(key, CACHE_DAYS) if db else None
    if data is None:
        try:
            data = fetch(slug, family) or {}
        except Exception as e:  # network trouble: show nothing this time, try again next run
            log.info("Levels.fyi lookup failed for %s %s: %s", company, family, e)
            return {"status": "error", "note": f"Levels.fyi lookup failed: {e}"[:160], "family": label, "url": page}
        if db:
            db.cache_put(key, data)
    if not data:
        return {"status": "no_data", "family": label, "url": page,
                "note": f"Levels.fyi has no US {label} pay data for {company}"}
    return {"status": "ok", "family": label, "url": page, **data, "attribution": ATTRIBUTION}
