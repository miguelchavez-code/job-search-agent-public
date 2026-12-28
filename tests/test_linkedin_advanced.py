"""LinkedIn copy text and drift check; the Advanced settings page."""
import base64
import io
import json
import zipfile

from fastapi.testclient import TestClient

from agent import config as config_mod, linkedin as li, web
from agent.config import load
from tests.test_phase3 import MASTER as BASE

MASTER = BASE.replace("## Known Gaps", """## Skills (master list)

**Payments:** ACH • Payment gateway integration

## Certifications & Courses (list all)

- AWS Certified Cloud Practitioner, Amazon Web Services
- AWS Certified AI Business Strategist, Amazon Web Services (Nov 2026)
- In progress, list only once earned: Claude certification track

## Known Gaps""")


def _zip(**files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(f"Basic_LinkedInDataExport/{name}", text)
    return buf.getvalue()


EXPORT = _zip(**{
    "Profile.csv": "First Name,Last Name,Address,Birth Date,Headline,Summary\nMiguel,Chavez,1 Secret St,1/1/1980,Solutions Architect | Billing,Old about\n",
    "Positions.csv": "Company Name,Title,Description,Location,Started On,Finished On\n"
                     "Amdocs,Solutions Architect / Business Analyst Specialist,,Philadelphia,May 2020,\n"
                     "Amdocs,Billing Consultant,,,Apr 2017,Mar 2020\nAcme,Advisor,,,Jan 2010,Feb 2010\n",
    "Skills.csv": "Name\nACH\nKubernetes\n",
    "Certifications.csv": "Name,Url,Authority,Started On,Finished On,License Number\nAWS Certified Cloud Practitioner,,Amazon Web Services,Jan 2024,,\nScrum Master,,Scrum.org,Mar 2019,,\n"})


def test_copy_text_and_drift():
    fam = {"label": "Solutions Architect", "headline": "Solutions Architect | Billing & Order to Cash"}
    items = {i["id"]: i for i in li.profile(MASTER, fam, "Solutions Architect with 15+ years.")["items"]}
    assert items["headline"]["text"] == fam["headline"]
    assert items["about"]["text"] == "Solutions Architect with 15+ years.\n\nCore areas: Payments."
    pos = [i for i in items.values() if i["section"] == "Experience"]
    assert pos[0]["title"] == "Solutions Architect / Business Analyst Specialist" and pos[0]["start"] == "05/2020" and pos[0]["end"] == "Present"
    assert pos[0]["text"] == "• Architected solution designs for 50+ capabilities.\n• Ran current state assessments."
    certs = [i["title"] for i in items.values() if i["section"].startswith("Licenses")]
    assert certs == ["AWS Certified Cloud Practitioner", "AWS Certified AI Business Strategist"]       # active only
    ex = li.parse_export(EXPORT, "export.zip")
    assert ex["headline"] == "Solutions Architect | Billing" and "address" not in json.dumps(ex).lower()
    d = li.drift(ex, MASTER, fam["headline"])
    assert not d["headline"]["same"]
    assert [c["name"] for c in d["certs_missing_in_master"]] == ["Scrum Master"]
    assert [c["name"] for c in d["certs_missing_on_linkedin"]] == ["AWS Certified AI Business Strategist"]
    assert d["skills_missing_in_master"] == ["Kubernetes"] and d["skills_missing_on_linkedin"] == ["Payment gateway integration"]
    issues = {p["linkedin"]["title"]: p["issue"] for p in d["positions"]}
    assert issues == {"Billing Consultant": "Title differs, end date differs", "Advisor": "On LinkedIn, not in your master"}
    assert d["roles_missing_on_linkedin"] == []


def _client(monkeypatch, tmp_path):
    path = tmp_path / "master.md"
    path.write_text(MASTER, encoding="utf-8")
    real = config_mod.load

    def loader():
        c = real()
        c.raw["profile"]["master_resume"] = str(path)
        return c
    monkeypatch.setattr(config_mod, "load", loader)
    return TestClient(web.create_app())


def test_linkedin_page_copied_state_and_import(env, monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    assert client.get("/settings/linkedin").status_code == 200
    data = web.settings_data(config_mod.load(), web.DB(load().db_path), None, "linkedin")
    assert all(i["state"] == "new" for i in data["items"])
    client.post("/api/linkedin/copied", json={"id": "headline", "hash": data["items"][0]["hash"]})
    data = web.settings_data(config_mod.load(), web.DB(load().db_path), None, "linkedin")
    assert data["items"][0]["state"] == "copied"
    client.post("/api/linkedin/family", json={"family": "Product Manager"})
    data = web.settings_data(config_mod.load(), web.DB(load().db_path), None, "linkedin")
    assert data["family"] == "Product Manager" and data["items"][0]["state"] == "changed"     # the headline text changed
    r = client.post("/api/linkedin/import", json={"name": "x.zip", "data": base64.b64encode(EXPORT).decode()}).json()
    assert r == {"saved": True, "found": ["certifications.csv", "positions.csv", "profile.csv", "skills.csv"], "positions": 3, "skills": 2, "certifications": 2, "courses": 0}
    stored = (config_mod.DATA_DIR / "linkedin_import.json").read_text()
    assert "Secret" not in stored and "1980" not in stored
    data = web.settings_data(config_mod.load(), web.DB(load().db_path), None, "linkedin")
    assert data["import"]["drift"]["skills_missing_in_master"] == ["Kubernetes"]
    assert client.post("/api/linkedin/import", json={"name": "x.zip", "data": base64.b64encode(_zip(**{"Other.csv": "a\n1"})).decode()}).status_code == 400


def test_advanced_settings(env, monkeypatch, tmp_path):
    client = _client(monkeypatch, tmp_path)
    assert client.get("/settings/advanced").status_code == 200
    body = {"scoring": {"fit_floor": "60", "max_revisions": "1", "guard_repair": False, "weights": {"ats": "0.6"}},
            "claude": {"model": "sonnet", "timeout_seconds": "300", "models": {"recruiter": "sonnet", "writer": "gpt"}},
            "pdf": {"default_template": "executive_one_page", "consulting_employers": ["McKinsey", "Bain"]},
            "notify": {"to": "me@example.com", "review_url": "http://localhost:8787"}}
    assert client.post("/api/settings/advanced", json=body).json()["saved"]
    cfg = load()
    assert cfg["scoring"]["fit_floor"] == 60 and cfg["scoring"]["max_revisions"] == 1 and cfg["scoring"]["guard_repair"] is False
    assert cfg["scoring"]["weights"] == {"ats": 0.6, "recruiter": 0.4}
    assert cfg["claude"]["models"]["recruiter"] == "sonnet" and cfg["claude"]["models"]["writer"] == "sonnet"   # "gpt" ignored, default kept
    assert cfg["claude"]["models"]["guard"] == "sonnet" and cfg["claude"]["timeout_seconds"] == 300
    assert cfg["pdf"]["default_template"] == "executive_one_page" and cfg["pdf"]["consulting_employers"] == ["McKinsey", "Bain"]
    assert cfg["notify"]["to"] == "me@example.com"
    assert client.post("/api/settings/advanced", json={"scoring": {"max_revisions": "5"}}).status_code == 400
    assert client.post("/api/settings/advanced", json={"notify": {"to": "not an email"}}).status_code == 400
    assert 'id="resetBtn"' in client.get("/settings/advanced").text
    client.post("/api/settings/reset", json={"area": "advanced"})
    cfg = load()
    assert cfg["scoring"]["fit_floor"] == 55 and cfg["claude"]["models"]["recruiter"] == "haiku" and cfg["claude"]["timeout_seconds"] == 240
