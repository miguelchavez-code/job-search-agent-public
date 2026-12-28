"""Job sources. Each module turns an employer's applicant tracking system (ATS) into Posting objects
and can re-check whether a single posting is still open in that system."""
from __future__ import annotations

import logging
from typing import Callable

from ..models import Posting
from . import amazon, ashby, greenhouse, lever, smartrecruiters, web, workday

log = logging.getLogger(__name__)

MODULES = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday, "amazon": amazon,
           "smartrecruiters": smartrecruiters, "web": web}


def fetch_company(company: dict, title_ok: Callable[[str], bool] | None = None, quick: bool = False) -> list[Posting]:
    """title_ok lets large boards (Workday, Amazon, SmartRecruiters, career sites) skip fetching details for titles we would drop anyway."""
    mod = MODULES.get(company["type"])
    if not mod:
        raise ValueError(f"Unknown ATS type {company['type']} for {company['name']}")
    if company["type"] == "web":
        return mod.list_postings(company, title_ok=title_ok, quick=quick)
    if company["type"] in ("workday", "amazon", "smartrecruiters"):
        return mod.list_postings(company, title_ok=title_ok)
    return mod.list_postings(company)


def check_open(p: Posting) -> tuple[bool, str, str]:
    """Returns (is_open, method, evidence)."""
    return MODULES[p.ats_type].check_open(p)


def resolve_url(url: str) -> Callable[[], Posting | None] | None:
    """Maps a job link found by search to a loader that fetches that job from its ATS, or None."""
    for mod in MODULES.values():
        loader = mod.resolve_url(url)
        if loader:
            return loader
    return None
