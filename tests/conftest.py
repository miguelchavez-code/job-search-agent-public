import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_FAKE_LLM", "1")
    monkeypatch.setenv("MASTER_RESUME_PATH", str(FIX / "master_resume.md"))
    import agent.config as config
    monkeypatch.setattr(config, "CONFIG_DIR", ROOT / "config")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SECRETS_DIR", tmp_path / "secrets")
    return tmp_path


def days_ago(n: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat()


def gh_job(job_id, title, location, age_days, content, req="R1"):
    return {"id": job_id, "title": title, "location": {"name": location}, "first_published": days_ago(age_days),
            "updated_at": days_ago(1), "requisition_id": req, "absolute_url": f"https://x/{job_id}",
            "content": content}
