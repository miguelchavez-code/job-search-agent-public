"""Experience editor, role families and Reset to default."""
from fastapi.testclient import TestClient

from agent import config as config_mod, master_store as ms, user_settings, web
from agent.config import load
from agent.db import DB

MASTER = """# Miguel Chavez

## Headline Options (pick one per role family)

- Solutions Architect: Solutions Architect | Billing & Order to Cash
- Presales / Solutions Engineer: Presales Solutions Architect | Billing & Invoicing
- Product Manager: Product Manager | Billing & Payments

## Summary Bank (choose and adapt one)

**Solutions Architect (default).** Solutions Architect with 15+ years.

**Presales / Solutions Engineer.** Presales and solutions architect with 8+ years.

## Experience

### Amdocs Inc. · Philadelphia, PA
**Solutions Architect / Business Analyst Specialist** · 05/2020 to Present
Client: Comcast Business.

Architecture and delivery
- Architected solution designs for 50+ capabilities.
- Ran current state assessments.

**Billing Consultant / Business Analyst** · 04/2017 to 04/2020
- Served as subject matter expert on 100+ enhancements.

## Positioning by Role Family

- Partner, GTM and presales roles: lead with Huawei presales.
- Product roles: lead with roadmap ownership.

## Known Gaps (use in gap analysis; do not claim)

- No formal people management.
"""


def test_title_guesses_match_families_by_name():
    labels = ["Solutions Architect", "Presales / Solutions Engineer", "Product Manager", "Technical Product Manager",
              "Business / process analyst", "Solutions Consultant", "Wireless / telecom product"]
    g = {t: web.guess_family(t, labels) for t in ["solutions architect", "solution architect", "sales engineer", "presales",
         "technical product manager", "product manager", "senior business analyst", "implementation consultant",
         "business solution architect", "implementation architect"]}
    assert g == {"solutions architect": "Solutions Architect", "solution architect": "Solutions Architect",
                 "sales engineer": "Presales / Solutions Engineer", "presales": "Presales / Solutions Engineer",
                 "technical product manager": "Technical Product Manager", "product manager": "Product Manager",
                 "senior business analyst": "Business / process analyst", "implementation consultant": "Solutions Consultant",
                 "business solution architect": "Solutions Architect", "implementation architect": "Solutions Architect"}


def test_experience_and_role_sections_round_trip():
    for k in ("experience", "headlines", "summaries", "positioning"):
        assert ms.write_section(MASTER, k, ms.read_section(MASTER, k)) == MASTER, k
    exp = ms.experience(MASTER)
    role = exp["employers"][0]["roles"][0]
    assert [l["k"] for l in role["lines"]] == ["t", "e", "t", "b", "b", "e"]
    role["lines"].insert(4, {"k": "b", "t": "Led AI proofs of concept."})
    new = ms.write_section(MASTER, "experience", exp)
    assert "- Architected solution designs for 50+ capabilities.\n- Led AI proofs of concept.\n- Ran current" in new
    assert new.split("## Positioning")[1] == MASTER.split("## Positioning")[1]


def _setup(monkeypatch, tmp_path):
    cfg = load()
    path = tmp_path / "resume" / "master_resume.md"
    path.parent.mkdir()
    path.write_text(MASTER, encoding="utf-8")
    real = config_mod.load

    def loader():
        c = real()
        c.raw["profile"]["master_resume"] = str(path)
        return c
    monkeypatch.setattr(config_mod, "load", loader)
    return path, TestClient(web.create_app())


def test_role_families_page_and_save(env, monkeypatch, tmp_path):
    path, client = _setup(monkeypatch, tmp_path)
    page = client.get("/settings/roles")
    assert page.status_code == 200 and "were matched to families by name" in page.text
    data = web.role_families(load(), MASTER)
    fams = {f["label"]: f for f in data["families"]}
    assert fams["Solutions Architect"]["summary"] == "Solutions Architect (default)"      # linked by name
    assert "solutions architect" in fams["Solutions Architect"]["titles"] and "presales" in fams["Presales / Solutions Engineer"]["titles"]
    # edit: new family with its own headline, summary and title; drop a title; rename a headline
    body = {"families": data["families"] + [{"label": "AI Solutions Architect", "headline": "AI Solutions Architect | Agentic AI",
                                             "summary": "AI Solutions Architect", "positioning": "", "titles": ["ai solutions architect"]}],
            "summaries": data["summaries"] + [{"label": "AI Solutions Architect", "text": "Architect of agentic AI proofs of concept."}],
            "positioning": data["positioning"], "unassigned": [t for t in data["unassigned"] if t != "business systems analyst"],
            "base": ms.fingerprint(MASTER)}
    pv = client.post("/api/roles/preview", json=body).json()
    assert pv["titles"]["added"] == ["ai solutions architect"] and pv["titles"]["removed"] == ["business systems analyst"]
    assert "added AI Solutions Architect" in pv["summary"]
    r = client.post("/api/roles/save", json=body).json()
    assert r["saved"] and r["version"]
    text = path.read_text()
    assert "- AI Solutions Architect: AI Solutions Architect | Agentic AI" in text
    assert "**AI Solutions Architect.** Architect of agentic AI proofs of concept.\n\n## Experience" in text
    cfg = load()
    assert "ai solutions architect" in cfg["search"]["target_titles"] and "business systems analyst" not in cfg["search"]["target_titles"]
    again = {f["label"]: f for f in web.role_families(cfg, text)["families"]}
    assert again["AI Solutions Architect"]["titles"] == ["ai solutions architect"] and not web.role_families(cfg, text)["guessed"]
    dup = {**body, "families": body["families"] + [{"label": "payments", "headline": "x", "titles": []}, {"label": "Payments", "headline": "y", "titles": []}]}
    assert client.post("/api/roles/preview", json=dup).status_code == 400
    # deleting a family later removes its stored mapping, in one history entry
    fams2 = [f for f in web.role_families(cfg, text)["families"] if f["label"] != "AI Solutions Architect"]
    n = len(user_settings.history(1000))
    client.post("/api/roles/save", json={**body, "families": fams2, "base": ms.fingerprint(text), "unassigned": ["ai solutions architect"]})
    assert "AI Solutions Architect" not in (user_settings.read().get("role_families") or {}) and len(user_settings.history(1000)) == n + 1


def test_experience_save_and_reset_to_default(env, monkeypatch, tmp_path):
    path, client = _setup(monkeypatch, tmp_path)
    assert client.get("/settings/experience").status_code == 200
    exp = ms.experience(MASTER)
    exp["employers"][0]["roles"][1]["lines"].insert(1, {"k": "b", "t": "Mentored 10+ teams."})   # before the blank line, as the page does
    r = client.post("/api/master/save", json={"section": "experience", "data": exp, "base": ms.fingerprint(MASTER)}).json()
    assert r["saved"] and r["summary"].startswith("Experience: 1 bullet added")
    assert "- Served as subject matter expert on 100+ enhancements.\n- Mentored 10+ teams." in path.read_text()
    assert 'id="resetBtn"' not in client.get("/settings/filters").text
    client.post("/api/filters", json={"min_base_pay": "180000"})
    page = client.get("/settings/filters").text
    assert 'id="resetBtn"' in page and "Changed here" in page
    client.post("/api/settings/reset", json={"area": "filters"})
    assert load()["validation"]["min_base_pay"] == 160000 and 'id="resetBtn"' not in client.get("/settings/filters").text
    assert user_settings.history()[0]["summary"] == "Filters: reset to the defaults in config"
