from agent import ats_score, writer
from agent.config import load

from conftest import FIX

JD = """Senior Billing Solution Architect
Responsibilities
- Design end to end billing and revenue management solutions across the BSS stack
- Integrate with CRM, order management, product catalog and financial systems using REST APIs
Requirements
- 7+ years of experience with service provider BSS, invoicing and order management
Preferred
- Experience with wireless service providers and TM Forum eTOM
- Salesforce CPQ
"""


def test_ats_score_rewards_domain_match(env):
    cfg = load()
    master = (FIX / "master_resume.md").read_text()
    r = ats_score.score(JD, "Senior Billing Solution Architect", master, cfg.skills, cfg["search"]["target_titles"], 15)
    assert r.score >= 70
    assert "billing" in r.matched
    assert "crm" in r.missing  # Salesforce CPQ is not in the resume


def test_style_guard():
    assert writer.style_findings("Owned end to end delivery") == []
    assert writer.style_findings("Owned end-to-end delivery") == []          # compound words keep hyphens
    assert writer.style_findings("Delivered value — fast")
    assert writer.style_findings("Delivered value - fast")                   # a hyphen used as a dash
    assert writer.style_findings("- Led C-level presales\n- Built APIs") == []   # bullets are not dashes
    assert writer.style_findings("Designed SD-WAN specifications") == []


def test_number_guard_catches_invented_metrics():
    master = (FIX / "master_resume.md").read_text()
    assert writer.number_findings("Drove $60M+ in contracts across 3M+ accounts", master) == []
    assert writer.number_findings("Cut costs by 47% for 12M users", master)


def test_no_free_points_and_known_gaps(env):
    from agent import ats_score
    from agent.config import load
    cfg = load()
    skills = {"terms": [{"term": "rest api", "synonyms": ["api"]}, {"term": "billing", "domain": True, "synonyms": []}],
              "certifications": [{"term": "mba", "synonyms": []}],
              "gaps": [{"term": "people management", "synonyms": ["direct reports"]}]}
    index = {"skills": [{"term": "REST API", "synonyms": [], "recency": "current", "depth": "hands_on"},
                        {"term": "billing", "synonyms": [], "recency": "current", "depth": "hands_on"}]}
    jd = "Requirements:\n- REST API integrations for billing.\n"
    r = ats_score.score(jd, "Solutions Architect", "", skills, ["solutions architect"], 15, index=index)
    assert "preferred" not in r.parts and "certifications" not in r.parts and "years" not in r.parts   # left out
    assert r.score == 100.0
    gap = ats_score.score(jd + "- 3+ years managing direct reports.\n", "Solutions Architect", "", skills,
                          ["solutions architect"], 15, index=index)
    assert gap.score < r.score and "people management" in gap.missing
