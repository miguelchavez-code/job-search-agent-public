"""HTML ready email with a plain text fallback."""
from agent import notify, pipeline
from agent.config import load
from agent.db import DB

from test_pipeline_offline import fake_get
from agent import http


def test_ready_email_is_html_with_text_fallback(env, monkeypatch):
    monkeypatch.setattr(http, "get", fake_get)
    cfg = load()
    cfg.raw["companies"] = [{"name": "Acme", "type": "greenhouse", "slug": "acme"}]
    cfg.raw["discovery"] = {}
    db = DB(cfg.db_path)
    run_id = pipeline.discover(cfg, db, use_browser=False)
    msg = notify.build_ready_email(cfg, db, run_id)
    assert msg.is_multipart()
    types = [p.get_content_type() for p in msg.iter_parts()]
    assert types == ["text/plain", "text/html"]
    html = msg.get_body(("html",)).get_content()
    assert "Open the review page" in html and "Acme" in html and "Senior Billing Solution Architect" in html
    assert "Filtered out this week" in html
    assert "verified role" in msg["Subject"]
