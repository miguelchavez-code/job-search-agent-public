"""Gmail API notifications with OAuth (scope gmail.send only).

One time setup: `docker compose run --rm -p 127.0.0.1:8765:8765 agent auth-gmail`
opens a consent link; approve it in your browser and the token is saved to secrets/gmail_token.json."""
from __future__ import annotations

import base64
import json
import logging
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import SECRETS_DIR, Settings
from .db import DB

log = logging.getLogger(__name__)
_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=select_autoescape(["html"]))
SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
CLIENT = SECRETS_DIR / "gmail_client_secret.json"
TOKEN = SECRETS_DIR / "gmail_token.json"


def authorize(port: int = 8765) -> Path:
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not CLIENT.exists():
        raise FileNotFoundError(f"Put your OAuth client file at {CLIENT} (see README, Gmail setup)")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT), SCOPES)
    creds = flow.run_local_server(host="localhost", bind_addr="0.0.0.0", port=port, open_browser=False,
                                  authorization_prompt_message="Open this link in your browser and approve:\n{url}\n",
                                  success_message="Gmail access approved. You can close this tab.")
    TOKEN.write_text(creds.to_json(), encoding="utf-8")
    TOKEN.chmod(0o600)
    return TOKEN


def _service():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    if not TOKEN.exists():
        raise FileNotFoundError("Gmail is not authorized yet. Run the auth-gmail command (see README).")
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
        TOKEN.write_text(creds.to_json(), encoding="utf-8")
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


GATE_NAMES = {"1": "Not from the employer's system", "2": "Closed", "3": "Too old or no date", "4": "Evergreen",
              "5": "Broken apply link", "6": "Outside the search area", "7": "Pay, clearance or travel",
              "8": "Duplicate or already reviewed", "9": "Closed before drafting"}


def _gate_label(g: str) -> str:
    g = g or "other"
    if g == "score":
        return "Low ATS score"
    if g.startswith("recruiter"):
        return "Recruiter dealbreaker"
    return GATE_NAMES.get(g.split()[0], g)


def _short(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"


def _estimate_label(r) -> str:
    e = json.loads(r["pay_estimate"]) if "pay_estimate" in r.keys() and r["pay_estimate"] else {}
    return f"Levels.fyi est. ${e['median'] / 1000:.0f}K total comp" if e.get("status") == "ok" else ""


def email_context(cfg: Settings, db: DB, run_id: int) -> dict:
    rows = db.postings(run_id, "shortlisted")
    run = None
    with db.conn() as c:
        run = c.execute("SELECT * FROM run WHERE id=?", (run_id,)).fetchone()
        filt = c.execute("SELECT failed_gate, COUNT(*) n FROM posting WHERE run_id=? AND status='filtered' "
                         "GROUP BY failed_gate", (run_id,)).fetchall()
    merged: dict[str, int] = {}
    for f in filt:
        merged[_gate_label(f["failed_gate"])] = merged.get(_gate_label(f["failed_gate"]), 0) + f["n"]
    drafted, lanes = 0, []
    for lane, spec in cfg["search"]["lanes"].items():
        items = []
        for r in rows:
            if r["lane"] != lane:
                continue
            d = db.draft(r["key"])
            loop = json.loads(d["ats_detail"] or "{}") if d and "ats_detail" in d.keys() else {}
            drafted += 1 if d and d["markdown"] else 0
            rec = json.loads(r["recruiter_detail"] or "null") or {}
            items.append({
                "score": f"{r['combined']:.0f}" if r["combined"] is not None else "n/a",
                "title": r["title"], "company": r["company"], "location": r["location"] or "Location not listed",
                "apply_url": r["apply_url"], "posted": (r["first_published"] or "")[:10] or "date unknown",
                "pay": f"${r['pay_min']:,} to ${r['pay_max']:,}" if r["pay_max"] else "Pay not posted",
                "ats": f"{loop['final']:.0f}" if loop.get("final") is not None else None,
                "ats_met": loop.get("status") == "met",
                "guard_fail": bool(d) and d["guard_status"] == "fail",
                "note": _short(rec.get("summary") or "", 220),
                "estimate": _estimate_label(r),
                "source": {"serpapi": "Via SerpApi", "both": "Crawl + SerpApi", "ats": "Company crawl"}.get(
                    r["source"] if "source" in r.keys() else None, ""),
            })
        lanes.append({"label": spec["label"], "size": spec["size"], "rows": items})
    total = len(rows)
    found = run["found"] if run else 0
    return {
        "subject": f"{total} verified role{'' if total == 1 else 's'} ready for review",
        "preheader": ", ".join(f"{x['company']}" for l in lanes for x in l["rows"][:3])[:120],
        "week": datetime.now().strftime("%B %-d, %Y"), "total": total, "review_url": cfg["notify"]["review_url"],
        "stats": [{"value": f"{found:,}", "label": "postings scanned"},
                  {"value": sum(merged.values()), "label": "filtered out"},
                  {"value": total, "label": "verified roles"},
                  {"value": drafted, "label": "tailored resumes"}],
        "lanes": lanes,
        "filtered": [{"gate": k, "n": v} for k, v in sorted(merged.items(), key=lambda kv: -kv[1])],
    }


def _plain(ctx: dict) -> str:
    lines = [ctx["subject"], f"Review page: {ctx['review_url']}", ""]
    for lane in ctx["lanes"]:
        lines.append(f"{lane['label']} ({len(lane['rows'])} of {lane['size']})")
        for r in lane["rows"]:
            ats = f", resume ATS {r['ats']}%" if r["ats"] else ""
            est = f"; {r['estimate']}" if r.get("estimate") else ""
            src = f"; {r['source']}" if r.get("source") else ""
            lines.append(f"  {r['score']}  {r['company']}, {r['title']} ({r['location']}; {r['pay']}{est}{ats}{src})")
            lines.append(f"      {r['apply_url']}")
        lines.append("")
    if ctx["filtered"]:
        lines.append("Filtered out: " + ", ".join(f"{f['gate']} {f['n']}" for f in ctx["filtered"]))
    lines += ["", "Tick the resumes you want as PDFs on the review page."]
    if any(r.get("estimate") for lane in ctx["lanes"] for r in lane["rows"]):
        lines.append("Pay estimates are company wide total comp medians. Data source: Levels.fyi (https://www.levels.fyi).")
    return "\n".join(lines)


def render_html(ctx: dict) -> str:
    return _env.get_template("email.html.j2").render(**ctx)


def build_ready_email(cfg: Settings, db: DB, run_id: int) -> EmailMessage:
    ctx = email_context(cfg, db, run_id)
    msg = EmailMessage()
    msg["To"] = cfg["notify"]["to"]
    msg["From"] = cfg["notify"].get("sender") or cfg["notify"]["to"]
    msg["Subject"] = ctx["subject"]
    msg.set_content(_plain(ctx))                         # plain text fallback
    msg.add_alternative(render_html(ctx), subtype="html")  # what Gmail shows
    return msg


def send_ready(cfg: Settings, db: DB, run_id: int) -> None:
    msg = build_ready_email(cfg, db, run_id)
    try:
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        _service().users().messages().send(userId="me", body={"raw": raw}).execute()
        log.info("Ready email sent to %s", msg["To"])
    except Exception as e:  # never fail the run because email failed; the page is still there
        log.warning("Could not send the ready email: %s", e)
