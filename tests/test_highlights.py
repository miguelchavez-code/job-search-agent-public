"""The four highlight boxes: role relevant, money figures only where selling is the job, figures from the master."""
from agent import writer

MASTER = """Closed $60M+ in contracts with 2 major operators. Reached 120% of annual sales quota.
15+ years in telecom BSS/OSS and billing. Delivered 50+ billing capabilities. Cut cycle time by 30%.
Holds 9 certifications."""

MONEY = [{"figure": "$60M+", "label": "Closed contracts with major operators"},
         {"figure": "120%", "label": "Annual sales quota attainment"},
         {"figure": "$20M+", "label": "Technical bids led in presales"},
         {"figure": "15+ years", "label": "Telecom BSS/OSS and billing experience"}]


def test_role_detection():
    assert writer.is_sales_role("Senior Solutions Engineer, Payments")
    assert writer.is_sales_role("Presales Solution Architect")
    assert writer.is_sales_role("Partner Solutions Architect")
    assert not writer.is_sales_role("Principal Solutions Architect, Billing")
    assert not writer.is_sales_role("Technical Product Manager")
    assert not writer.is_sales_role("Senior Business Analyst")


def test_non_sales_role_flags_money_heavy_boxes():
    f = writer.highlight_findings(MONEY, "Technical Product Manager", MASTER)
    assert any("3 of the boxes are money" in x for x in f)          # $60M+, 120% quota, $20M+
    assert any('"$20M+" is not in the master' in x for x in f)
    assert not writer.highlight_findings(MONEY[:2], "Senior Solutions Engineer", MASTER)


def test_fix_highlights_keeps_relevant_boxes():
    kept = writer.fix_highlights(MONEY, "Principal Solutions Architect", MASTER)
    assert [h["figure"] for h in kept] == ["$60M+", "15+ years"]
    kept = writer.fix_highlights(MONEY, "Presales Engineer", MASTER)
    assert [h["figure"] for h in kept] == ["$60M+", "120%", "15+ years"]


def test_prompt_rule_depends_on_role():
    assert "NOT a sales role" in writer.highlight_rule("Technical Product Manager", ["API", "billing"])
    assert "API, billing" in writer.highlight_rule("Technical Product Manager", ["API", "billing"])
    assert "customer facing selling role" in writer.highlight_rule("Solutions Engineer", [])
