from agent import writer


def test_hyphenate_compounds():
    t = ("Led quote to cash and order to cash design for mid market customers; C level presales; "
         "usage based billing; event driven, cloud native, API first; cross functional teams; end to end.")
    out = writer.hyphenate(t)
    for w in ["quote-to-cash", "order-to-cash", "mid-market", "C-level", "usage-based", "event-driven",
              "cloud-native", "API-first", "cross-functional", "end-to-end"]:
        assert w in out, w


def test_hyphenate_keeps_case_and_leaves_the_rest():
    assert writer.hyphenate("Quote to Cash & Revenue") == "Quote-to-Cash & Revenue"
    assert writer.hyphenate("Order to cash dependencies") == "Order-to-cash dependencies"
    assert writer.hyphenate("Already end-to-end and quote-to-cash") == "Already end-to-end and quote-to-cash"
    assert writer.hyphenate("Went to market research") == "Went to market research"     # not "go to market"
    assert writer.hyphenate("real time pricing, reported in real time") == "real-time pricing, reported in real time"
    assert writer.hyphenate("Solutions Architect / Business Analysis Specialist · 05/2020 to Present") == \
        "Solutions Architect / Business Analysis Specialist · 05/2020 to Present"


def test_writer_results_are_hyphenated(monkeypatch):
    monkeypatch.setattr(writer, "ask_json", lambda *a, **k: {
        "markdown": "- Led end to end order to cash work", "highlights": [{"figure": "3", "label": "C level engagements"}],
        "gap": {}})
    d = writer.draft("SA", "Co", "jd", "master", "m", 1)
    assert d["markdown"] == "- Led end-to-end order-to-cash work"
    assert d["highlights"][0]["label"] == "C-level engagements"
    assert writer.style_findings(d["markdown"]) == []


def test_rules_ask_for_compound_hyphens():
    r = writer.rules(False)
    assert "end-to-end" in r and "as punctuation" in r
    assert "Write \"end to end\"" not in r


def test_hyphenate_added_terms_and_open_uses():
    out = writer.hyphenate("Use SQL based analysis; AI driven assistant; API first and microservices based patterns; "
                           "external facing docs; a large scale, multiyear program; full lifecycle billing; "
                           "bill to bill, side by side biller comparison; a web based tool.")
    for w in ["SQL-based", "AI-driven", "microservices-based", "external-facing", "large-scale,", "full-lifecycle",
              "bill-to-bill", "side-by-side biller", "web-based"]:
        assert w in out, w
    assert writer.hyphenate("Network Management System based on SNMP") == "Network Management System based on SNMP"
    assert writer.hyphenate("Billing at very large scale.") == "Billing at very large scale."
    assert writer.hyphenate("Both billers ran side by side.") == "Both billers ran side by side."
