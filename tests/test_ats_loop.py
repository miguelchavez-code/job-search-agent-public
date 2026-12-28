"""ATS agent scoring, layout checks, the revise loop, and the list rendering fix."""
from agent import ats_agent, pdf, pipeline, writer
from agent.config import load

KW = [
    {"term": "order to cash", "synonyms": ["O2C"], "importance": "required", "supported": True, "evidence": "x"},
    {"term": "REST API", "synonyms": ["REST APIs"], "importance": "required", "supported": True, "evidence": "x"},
    {"term": "Kubernetes", "synonyms": [], "importance": "required", "supported": False, "evidence": ""},
    {"term": "Oracle Fusion", "synonyms": [], "importance": "preferred", "supported": True, "evidence": "x"},
]
MASTER = "Solutions Architect. Order to cash. REST APIs. Oracle Fusion Cloud ERP. Billing."

GOOD = """# Miguel Chavez
Solutions Architect | Billing
Philadelphia, PA · (555) 010-0100 · me@x.com · linkedin.com/in/x

## Summary
Solutions architect for order to cash platforms using REST APIs and Oracle Fusion.

## Experience
### Amdocs · Philadelphia, PA
**Solutions Architect** · 05/2020 to Present
Client: Comcast Business
- Designed REST API integrations for billing.
- Automated 10 manual financial flows.

## Skills
**Integration:** REST APIs • Oracle Fusion

## Education
- MBA, Imperial College
"""


def test_score_and_ceiling():
    chk = ats_agent.score(GOOD, "Billing Solutions Architect", KW, MASTER)
    # 6 of 7 keyword weight points (Kubernetes is unsupported) plus full title alignment
    assert chk.score == round(85 * 5 / 7 + 15, 1)
    assert chk.ceiling == chk.score
    assert chk.missing_unsupported == ["Kubernetes"] and chk.missing_supported == []
    weak = ats_agent.score(GOOD.replace("Oracle Fusion", "ERP").replace("order to cash", "billing"),
                           "Billing Solutions Architect", KW, MASTER)
    assert weak.score < chk.score and set(weak.missing_supported) == {"order to cash", "Oracle Fusion"}


def test_structure_findings():
    assert writer.structure_findings(GOOD) == []
    long = GOOD.replace("- Automated 10 manual financial flows.",
                        "\n".join(f"- Bullet number {i} about billing work." for i in range(9)))
    long += "\n## Agent Rules\n- never copy\n"
    found = " | ".join(writer.structure_findings(long))
    assert "Role 1 has 10 bullets" in found and 'Unexpected section "agent rules"' in found


def test_bullets_under_role_and_client_lines_render_as_lists():
    html = pdf.to_html(GOOD.split("## Summary", 1)[1])
    assert html.count("<li>") == 3
    assert '<p class="client">Client: Comcast Business</p>' in html


def test_tailor_loop_revises_until_target(env, monkeypatch):
    cfg = load()
    cfg.raw["scoring"].update(ats_target=80, max_revisions=2)
    monkeypatch.setattr(ats_agent, "extract", lambda *a, **k: KW[:2] + KW[3:])   # all supported
    first = {"markdown": GOOD.replace("order to cash", "billing").replace("Oracle Fusion", "ERP"),
             "highlights": [], "gap": {}}
    calls = []
    monkeypatch.setattr(writer, "draft", lambda *a, **k: first)

    def revise(current, *a, **k):
        calls.append(a[-2])          # missing keywords passed to the writer
        return {**current, "markdown": GOOD}

    monkeypatch.setattr(writer, "revise", revise)
    row = {"title": "Billing Solutions Architect", "company": "Acme", "description": "jd"}
    d, ats = pipeline.tailor(cfg, row, MASTER, one_page=False)
    assert calls == [["order to cash", "Oracle Fusion"]]
    assert ats["status"] == "met" and ats["final"] >= 80 and len(ats["rounds"]) == 2
