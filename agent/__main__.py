"""Command line: python -m agent <command>

  discover        fetch, validate, score and shortlist (session 1)
  draft           revalidate, write tailored resumes, email the review link (session 2)
  recheck         confirm the latest shortlist is still open; mark closed roles (no Claude usage)
  all             discover then draft
  pdf             build PDFs for resumes ticked on the review page
  web             serve the review page on port 8787
  auth-gmail      one time Gmail authorization
  check-sources   confirm every configured job board responds
  check-serpapi   run the Google Jobs searches once and show what they return
  levels          add Levels.fyi pay estimates to the latest shortlist (discover does this too)
  render FILE.md  render a Markdown resume to PDF (template test)
  profile         rebuild the skills index and profile card now (data/skills_index.md)
  usage [DAYS]    Claude tokens by task and model for the last DAYS days (default 7)"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from pathlib import Path

from . import config, pipeline, sources, validate
from .db import DB


_SECRET = re.compile(r"((?:api_key|apikey|key|token|access_token)=)[^&\s'\"]+", re.I)


class RedactSecrets(logging.Filter):
    """Hides API keys and tokens in log lines. urllib3 logs the full request URL when it retries, and SerpApi takes
    its key as a URL parameter, so without this the key lands in the Docker log."""
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        clean = _SECRET.sub(r"\1[hidden]", msg)
        if clean != msg:
            record.msg, record.args = clean, None
        return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agent")
    ap.add_argument("command", choices=["discover", "draft", "recheck", "all", "pdf", "web", "auth-gmail", "check-sources", "check-serpapi", "levels", "render", "profile", "usage"])
    ap.add_argument("file", nargs="?")
    ap.add_argument("--template", default="executive_two_page")
    ap.add_argument("--no-browser", action="store_true", help="skip Playwright checks (testing only)")
    ap.add_argument("--no-email", action="store_true")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(RedactSecrets())

    if args.command == "render":
        from . import pdf
        src = Path(args.file)
        out = src.with_suffix(f".{args.template}.pdf")
        print(f"{out} ({pdf.render(src.read_text(encoding='utf-8'), out, args.template)} pages)")
        return 0
    if args.command == "usage":
        from . import usage
        from .config import DATA_DIR
        print(usage.report(DATA_DIR / "llm_usage.jsonl", int(args.file or 7)))
        return 0
    if args.command == "auth-gmail":
        from . import notify
        print(f"Saved {notify.authorize()}")
        return 0

    cfg = config.load()
    db = DB(cfg.db_path)
    browser = not args.no_browser
    if args.command == "check-sources":
        bad = 0
        for c in cfg["companies"]:
            try:
                found = sources.fetch_company(c, title_ok=lambda t: validate.title_relevant(t, cfg.raw), quick=True)
                # Career sites are already filtered on the link text, whose first line is not always the title.
                n = len(found) if c["type"] == "web" else sum(1 for p in found if validate.title_relevant(p.title, cfg.raw))
                print(f"OK    {c['name']:<16} {c['type']:<10} {n} postings with target titles")
            except Exception as e:
                bad += 1
                print(f"FAIL  {c['name']:<16} {c['type']:<10} {e}")
        return 1 if bad else 0
    if args.command == "check-serpapi":
        from . import discovery
        queries = cfg.get("discovery", {}).get("serpapi_queries", []) or []
        leads, rep = discovery.serpapi_leads(queries)
        if not rep["key_set"]:
            print("SERPAPI_KEY is not set inside the container. Add it to .env, then run the command again.")
            return 1
        if not queries:
            print("No searches under discovery.serpapi_queries in config/config.yaml.")
            return 1
        print(f"{len(queries)} Google Jobs searches (uses {len(queries)} of your monthly SerpApi searches)\n")
        print(f"{'search':<44}{'results':>8}{'readable':>9}{'loaded':>7}  note")
        for q in rep["queries"]:
            print(f"{(q['q'] + ' / ' + q['location'])[:43]:<44}{q['results']:>8}{q['readable']:>9}{q['loaded']:>7}  {q['error']}")
        relevant = [p for p in leads if validate.title_relevant(p.title, cfg.raw)]
        print(f"\n{len(leads)} roles loaded from hiring systems the agent can read; {len(relevant)} have target titles:")
        for p in relevant:
            print(f"  {p.company:<24} {p.title[:60]:<60} {p.ats_type}")
        if rep["other_sites"]:
            print("\nResults skipped because the apply link is on a site the agent cannot read:")
            print("  " + ", ".join(f"{s} {n}" for s, n in rep["other_sites"]))
        return 0
    if args.command == "levels":
        run = db.last_run("discover")
        if not run:
            print("No discover run yet.")
            return 1
        pipeline.fill_pay_estimates(cfg, db, run["id"])
        for r in db.postings(run["id"], "shortlisted"):
            e = json.loads(r["pay_estimate"] or "{}")
            shown = (f"${e['median']:,} median total comp ({e['family']}, {e.get('submissions') or '?'} reports)"
                     if e.get("status") == "ok" else e.get("note", ""))
            print(f"  {r['company'][:18]:<18} {r['title'][:50]:<50} {shown}")
        print("Data source: Levels.fyi (https://www.levels.fyi)")
        return 0
    if args.command == "profile":
        from . import profile
        master = pipeline._master(cfg)
        p = profile.load_or_build(master, cfg.db_path.parent, cfg.skills, pipeline.model_for(cfg, "profile"),
                                  cfg["claude"]["timeout_seconds"], force=True)
        print(f"{len(p['skills'])} skills indexed, {len(p['dropped'])} dropped. Review {cfg.db_path.parent / 'skills_index.md'}")
        return 0
    if args.command in ("discover", "all"):
        run_id = pipeline.discover(cfg, db, use_browser=browser)
        print(f"Discover run {run_id} done")
    if args.command in ("draft", "all"):
        n = pipeline.draft(cfg, db, use_browser=browser, send_email=not args.no_email)
        print(f"Drafted {n} resumes")
    if args.command == "recheck":
        checked, closed = pipeline.recheck(cfg, db, use_browser=browser)
        for c in closed:
            print(f"Closed: {c['company']}, {c['title']}")
        print(f"Rechecked {checked} shortlisted roles, {len(closed)} closed")
    if args.command == "pdf":
        for p in pipeline.make_pdfs(cfg, db, use_browser=browser):
            print(p)
    if args.command == "web":
        import uvicorn
        from .web import create_app
        uvicorn.run(create_app(), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
