"""Employer career sites with no public job feed (Google, Microsoft, Apple, Meta, Oracle, IBM, SAP,
Deloitte, EY, KPMG and others). A real Chromium browser opens the site's own search page, collects
links to job pages, then reads each job page. The employer's site is the source of record.

Each company in config.yaml gives:
  search_url  search page address with {q} (or {q_path} inside a path) where the keywords go
  job_link    regular expression that matches job page links; a named group (?P<id>...) gives the job id
  search      keyword list (defaults to solutions architect and product manager)
  max_jobs    job pages to open per company and run (default 30)

Dates: JSON-LD datePosted is used when the page has it, then a visible "Posted" or "Date" label.
When a site shows no date at all, the pipeline uses the date the agent first saw the job (see pipeline)."""
from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote, quote_plus, urljoin, urlsplit, urlunsplit

from ..models import Posting
from . import _cache
from ..text import html_to_text, is_remote_text, parse_date, parse_pay

log = logging.getLogger(__name__)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/129.0.0.0 Safari/537.36")
DATE_LABEL = re.compile(
    r"(?:date posted|posted on|posting date|posted date|posted|date)\s*[:\-]?\s*"
    r"([A-Z][a-z]{2,8}\.? \d{1,2},? \d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}|\d{1,2} [A-Z][a-z]{2,8} \d{4})", re.I)
LOCATION_LABEL = re.compile(r"(?:^|\n)\s*(?:job )?locations?\s*[:\n]\s*([^\n]{3,200})", re.I)


# ---------- pure helpers (unit tested without a browser) ----------

def job_links(anchors: list[tuple[str, str]], pattern: str, base: str) -> dict[str, tuple[str, str]]:
    """anchors: (href, text) pairs from the search page. Returns {job_id: (url, anchor_text)}."""
    rx = re.compile(pattern)
    out: dict[str, tuple[str, str]] = {}
    for href, text in anchors:
        url = urljoin(base, href or "")
        text = re.sub(r"^\s*(?:learn more about|view job|apply for)\s*:?\s*", "", text or "", flags=re.I)
        m = rx.search(url)
        if not m:
            continue
        if "?" not in m.group(0):          # the id lives in the path, so tracking parameters can go
            url = _strip_query(url)
        job_id = m.groupdict().get("id") or url
        out.setdefault(job_id, (url, (text or "").strip()))
    return out


def _strip_query(url: str) -> str:
    s = urlsplit(url)
    return urlunsplit((s.scheme, s.netloc, s.path, "", ""))


def _ld_postings(blocks: list[str]) -> list[dict]:
    found = []
    for b in blocks:
        try:
            data = json.loads(b)
        except (ValueError, TypeError):
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                t = d.get("@type")
                if t == "JobPosting" or (isinstance(t, list) and "JobPosting" in t):
                    found.append(d)
                stack.extend(d.get("@graph") or [])
            elif isinstance(d, list):
                stack.extend(d)
    return found


def _ld_location(ld: dict) -> str:
    locs = ld.get("jobLocation") or []
    locs = locs if isinstance(locs, list) else [locs]
    parts = []
    for l in locs:
        a = (l or {}).get("address") or {}
        if isinstance(a, str):
            parts.append(a)
            continue
        country = a.get("addressCountry")
        country = country.get("name") if isinstance(country, dict) else country
        bits = [a.get("addressLocality"), a.get("addressRegion"), country]
        parts.append(", ".join(str(x) for x in bits if x))
    loc = "; ".join(p for p in parts if p)
    if (ld.get("jobLocationType") or "").upper() == "TELECOMMUTE":
        loc = f"Remote, {loc}" if loc else "Remote, United States"
    return loc


def _ld_pay(ld: dict) -> tuple[int | None, int | None]:
    sal = ld.get("baseSalary") or {}
    val = sal.get("value") if isinstance(sal, dict) else None
    if isinstance(val, dict) and str(val.get("unitText", "YEAR")).upper() == "YEAR":
        try:
            return int(float(val.get("minValue"))), int(float(val.get("maxValue") or val.get("minValue")))
        except (TypeError, ValueError):
            return None, None
    return None, None


GENERIC_HEADINGS = {"job details", "job description", "job", "jobs", "careers", "search jobs", "job search",
                    "position details", "opportunity details"}


def _page_title(page_title: str) -> str:
    """'Senior Solutions Architect — Google Careers' -> 'Senior Solutions Architect'."""
    return re.split(r"\s+(?:—|–|\||-)\s+", page_title or "")[0].strip()


def parse_job_page(company: dict, job_id: str, url: str, ld_blocks: list[str], body: str, h1: str,
                   anchor_text: str = "", page_title: str = "") -> Posting:
    ld = next(iter(_ld_postings(ld_blocks)), {})
    # Some sites (Google) use a generic heading such as "Job Details"; the job title is then in the tab title.
    heading = h1.strip() if h1 and h1.strip().lower() not in GENERIC_HEADINGS else ""
    title = (ld.get("title") or heading or _page_title(page_title) or anchor_text.split("\n")[0]).strip()
    # A page that also shows the search results list: keep only the text after the configured marker.
    marker = company.get("content_start")
    if marker and marker in body:
        body = body[body.rindex(marker) + len(marker):]
    desc = html_to_text(ld.get("description")) if ld.get("description") else body
    loc = _ld_location(ld) if ld else ""
    if not loc and company.get("location_regex"):
        m = re.search(company["location_regex"], body)
        loc = re.sub(r"\s*\n\s*;\s*", "; ", m.group(1)).strip() if m else ""
    if not loc:
        m = LOCATION_LABEL.search(body)
        loc = m.group(1).strip() if m else ""
    first = parse_date(ld.get("datePosted")) if ld.get("datePosted") else None
    if not first:
        m = DATE_LABEL.search(body)
        first = parse_date(m.group(1).replace(".", "")) if m else None
    lo, hi = _ld_pay(ld) if ld else (None, None)
    if not hi:
        lo, hi = parse_pay(body)
    ident = ld.get("identifier")
    req = (ident.get("value") if isinstance(ident, dict) else ident) if ident else None
    return Posting(
        company=company["name"], ats_type="web", ats_job_id=str(job_id), title=title, location=loc,
        description=desc[:20000], apply_url=url, first_published=first, requisition_id=str(req) if req else None,
        is_remote=is_remote_text(loc, desc), pay_min=lo, pay_max=hi,
        extra={"site": urlsplit(url).netloc, "date_source": "page" if first else "none"},
    )


# ---------- browser part ----------

def _load(page, url: str, scrolls: int = 3) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    for _ in range(scrolls):
        page.mouse.wheel(0, 4000)
        page.wait_for_timeout(700)


def list_postings(company: dict, title_ok=None, quick: bool = False) -> list[Posting]:
    from playwright.sync_api import sync_playwright

    queries = company.get("search") or ["solutions architect", "product manager"]
    max_jobs = int(company.get("max_jobs", 30))
    out: list[Posting] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            ctx = browser.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 900})
            page = ctx.new_page()
            links: dict[str, tuple[str, str]] = {}
            for q in queries:
                url = company["search_url"].format(q=quote_plus(q), q_path=quote(q))
                anchors = []
                for attempt in range(2):  # slow single page apps sometimes render their results late
                    try:
                        _load(page, url, scrolls=3 + 2 * attempt)
                        anchors = page.eval_on_selector_all(
                            "a[href]", "els => els.map(e => [e.href, (e.innerText || '').trim() || e.getAttribute('aria-label') || ''])")
                    except Exception as e:
                        log.warning("%s search page failed (%s): %s", company["name"], url, e)
                    if job_links(anchors, company["job_link"], url):
                        break
                    page.wait_for_timeout(3000)
                for jid, val in job_links(anchors, company["job_link"], url).items():
                    if title_ok and val[1] and not title_ok(val[1].split("\n")[0]) and not title_ok(val[1]):
                        continue
                    links.setdefault(jid, val)
            if not links:
                raise RuntimeError(f"No job links matched on {company['search_url']} (site changed or blocked the browser)")
            if quick:  # check-sources: prove the search page works without opening every job
                return [Posting(company=company["name"], ats_type="web", ats_job_id=jid, title=t.split("\n")[0],
                                location="", description="", apply_url=u) for jid, (u, t) in links.items()]
            for jid, (url, text) in list(links.items())[:max_jobs]:
                got = _cache.get(f"web:{url}")
                if got is None:
                    try:
                        _load(page, url, scrolls=1)
                        got = {"blocks": page.eval_on_selector_all('script[type="application/ld+json"]',
                                                                    "els => els.map(e => e.textContent)"),
                               "body": page.inner_text("body")[:60000],
                               "h1": page.inner_text("h1") if page.query_selector("h1") else "",
                               "title": page.title()}
                    except Exception as e:
                        log.warning("%s job page failed (%s): %s", company["name"], url, e)
                        continue
                    _cache.put(f"web:{url}", got)
                p = parse_job_page(company, jid, url, got["blocks"], got["body"], got["h1"], text, got.get("title", ""))
                if title_ok and p.title and not title_ok(p.title):
                    continue
                out.append(p)
        finally:
            browser.close()
    return out


def check_open(p: Posting) -> tuple[bool, str, str]:
    from .. import browser
    try:
        good, ev = browser.page_check(p.apply_url, p.title, p.ats_job_id)
    except Exception as e:
        return False, "browser error", str(e)
    if good:
        p.extra["browser_ok"] = ev  # the same check proves the apply link (gate 5), so it is not loaded twice
    return good, "browser", ev


def resolve_url(url: str):
    return None
