"""Levels.fyi pay estimates: parsing, family mapping, US only, caching and display."""
import json

from agent import http, levels
from agent.db import DB

PAGE = """# Levels.fyi – Microsoft Solution Architect Salaries

**URL:** https://www.levels.fyi/companies/microsoft/salaries/solution-architect  
**Scope:** Solution Architect roles at Microsoft in United States  
**Location:** United States  
**Currency:** USD ($)

---
## Summary
The median yearly compensation package in United States totals $218K. Levels.fyi tracks 798 Solution Architect salary submissions at Microsoft.

---
## Aggregate Highlights
- Median Total Compensation: $218,000  

---
## Key Breakdowns

### Levels Breakdown
| Level | Median Total Compensation |
| --- | --- |
| 59 | $111,916 |
| 63 | $222,212 |
| 67 | $381,667 |

---

## FAQ
"""

INDIA = PAGE.replace("**Location:** United States", "**Location:** India").replace("USD ($)", "INR (₹)")


class Resp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status

    def raise_for_status(self):
        pass


def test_parse_us_page():
    d = levels.parse(PAGE)
    assert d["median"] == 218000 and d["submissions"] == 798
    assert (d["low"], d["high"]) == (111916, 381667) and [l["level"] for l in d["levels"]] == ["59", "63", "67"]


def test_non_us_fallback_is_ignored():
    assert levels.parse(INDIA) is None


def test_title_to_family_and_slug():
    assert levels.family_for("Principal Solutions Architect")[0] == "solution-architect"
    assert levels.family_for("Senior Solutions Engineer, Payments")[0] == "sales-engineer"
    assert levels.family_for("Technical Product Manager, Billing")[0] == "product-manager"
    assert levels.family_for("Senior Business Analyst")[0] == "business-analyst"
    assert levels.family_for("Account Executive") is None
    assert levels.company_slug("West Monroe") == "west-monroe"
    assert levels.company_slug("EY", {"levels_slug": "ernst-and-young"}) == "ernst-and-young"


def test_estimate_is_cached_and_no_data_is_reported(env, monkeypatch):
    from agent.config import load
    db = DB(load().db_path)
    calls = []

    def get(url, **k):
        calls.append(url)
        return Resp(PAGE) if "/microsoft/" in url else Resp("", 404)

    monkeypatch.setattr(http, "get", get)
    e = levels.estimate(db, "Microsoft", "Cloud Solution Architect", None)
    assert e["status"] == "ok" and e["median"] == 218000 and "locations/united-states" in calls[0]
    levels.estimate(db, "Microsoft", "Solution Architect II", None)
    assert len(calls) == 1                                   # second lookup from the cache
    miss = levels.estimate(db, "Tiny Co", "Solutions Architect", None)
    assert miss["status"] == "no_data" and "no US Solution Architect pay data" in miss["note"]


def test_estimate_shows_on_page_and_email(env, monkeypatch):
    from fastapi.testclient import TestClient
    from agent import notify, pipeline
    from agent.config import load
    from agent.web import create_app
    cfg = load()
    cfg.raw["levels"]["enabled"] = True      # off in config.yaml (Levels.fyi returns 403); the code path still works
    db = DB(cfg.db_path)
    monkeypatch.setattr(http, "get", lambda url, **k: Resp(PAGE))
    run = db.start_run("discover")
    db.upsert_posting({"key": "k", "run_id": run, "company": "Microsoft", "ats_type": "web", "title": "Solution Architect",
                       "lane": "remote", "status": "shortlisted", "fingerprint": "f", "combined": 90, "apply_url": "u"})
    assert pipeline.fill_pay_estimates(cfg, db, run) == 1
    db.finish_run(run, "done", found=1, passed=1)
    html = TestClient(create_app()).get("/").text
    assert '"median": 218000' in html and "Check Levels.fyi" in html
    ctx = notify.email_context(cfg, db, run)
    assert ctx["lanes"][1]["rows"][0]["estimate"] == "Levels.fyi est. $218K total comp"
    assert "Data source: Levels.fyi" in notify.render_html(ctx)
