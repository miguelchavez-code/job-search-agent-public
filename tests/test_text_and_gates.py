from datetime import datetime, timedelta, timezone

from agent import validate
from agent.config import load
from agent.models import Posting
from agent.text import excluded_states, html_to_text, parse_pay, parse_travel, parse_workday_posted_on


def P(**kw):
    base = dict(company="Acme", ats_type="greenhouse", ats_job_id="1", title="Senior Solutions Architect",
                location="Philadelphia, PA", description="Billing BSS architecture.", apply_url="https://x",
                first_published=datetime.now(timezone.utc) - timedelta(days=5))
    base.update(kw)
    return Posting(**base)


def test_parse_pay_variants():
    assert parse_pay("The range is $160,000 - $210,000 per year") == (160000, 210000)
    assert parse_pay("$150K to $190K base") == (150000, 190000)
    assert parse_pay("No pay here") == (None, None)


def test_excluded_states_twilio_style():
    text = "This role will be remote, but is not eligible to be hired in CA, CT, NJ, NY, PA, WA."
    assert "PA" in excluded_states(text)
    assert "TX" not in excluded_states(text)


def test_html_to_text_handles_escaped_greenhouse_html():
    assert "Required" in html_to_text("&lt;p&gt;&lt;strong&gt;Required&lt;/strong&gt;&lt;/p&gt;")


def test_travel_and_workday_dates():
    assert parse_travel("approximately 25% travel is anticipated") == 25
    now = datetime(2026, 10, 15, tzinfo=timezone.utc)
    assert parse_workday_posted_on("Posted 30+ Days Ago", now) == now - timedelta(days=31)
    assert parse_workday_posted_on("Posted Today", now) == now


def test_gate3_rejects_stale(env):
    cfg = load().raw
    assert validate.g3_fresh(P(), cfg).passed
    r = validate.g3_fresh(P(first_published=datetime.now(timezone.utc) - timedelta(days=200)), cfg)
    assert not r.passed and "200 days" in r.reason


def test_gate4_evergreen_and_reposts(env):
    cfg = load().raw
    assert not validate.g4_not_evergreen(P(description="Join our talent community"), cfg, 1).passed
    assert not validate.g4_not_evergreen(P(), cfg, 5).passed
    assert validate.g4_not_evergreen(P(), cfg, 1).passed


def test_gate6_lanes(env):
    cfg = load().raw
    r, lane = validate.g6_location(P(location="King of Prussia, PA"), cfg)
    assert r.passed and lane == "local"
    r, lane = validate.g6_location(P(location="Remote - US", is_remote=True), cfg)
    assert r.passed and lane == "remote"
    r, _ = validate.g6_location(P(location="Remote - US", is_remote=True,
                                  description="This role will be remote, but is not eligible to be hired in NJ, PA."), cfg)
    assert not r.passed and "PA" in r.reason
    r, _ = validate.g6_location(P(location="Poland - Remote", is_remote=True), cfg)
    assert not r.passed
    r, _ = validate.g6_location(P(location="Dallas, TX"), cfg)
    assert not r.passed


def test_gate7_pay_and_clearance(env):
    cfg = load().raw
    assert not validate.g7_filters(P(pay_min=110000, pay_max=150000), cfg).passed
    assert validate.g7_filters(P(pay_min=150000, pay_max=200000), cfg).passed
    assert not validate.g7_filters(P(description="Must hold an active clearance."), cfg).passed


def test_relevance(env):
    cfg = load().raw
    assert validate.relevant(P(title="Sr. Solutions Architect, Billing"), cfg)
    assert not validate.relevant(P(title="Associate Solutions Engineer"), cfg)
    assert not validate.relevant(P(title="Software Engineer II"), cfg)


def test_title_filter_narrows_product_manager(env):
    from agent.config import load
    from agent.validate import title_relevant
    cfg = load().raw
    keep = ["Senior Product Manager, Billing Platform", "Principal Solutions Architect", "Product Manager, Payments APIs",
            "Technical Product Manager", "Sr. Product Manager - Wireless Connectivity", "Internal Tools Solutions Engineer"]
    drop = ["Product Manager | Growth", "Product Manager, Buyer Cloud", "Sr. Product Manager (Reporting)",
            "Senior Product Manager, Consumer Ads", "Solutions Architect Intern", "Account Executive"]
    assert [t for t in keep if not title_relevant(t, cfg)] == []
    assert [t for t in drop if title_relevant(t, cfg)] == []


def test_three_lanes_local_remote_and_nynj(env):
    from agent.config import load
    from agent.models import Posting
    from agent.validate import lane_for
    cfg = load().raw
    mk = lambda loc, desc="", remote=False: Posting(company="A", ats_type="amazon", ats_job_id="1", title="SA",
                                                   location=loc, description=desc, apply_url="u", is_remote=remote)
    onsite = "Five days a week in our Manhattan office."
    assert lane_for(mk("New York, NY, United States", onsite), cfg) == "nynj"
    assert lane_for(mk("Basking Ridge, NJ", onsite), cfg) == "nynj"                 # any New Jersey location
    assert lane_for(mk("Blue Bell, Pennsylvania", onsite), cfg) == "local"          # local: on site counts
    assert lane_for(mk("Philadelphia, PA", "Remote friendly", remote=True), cfg) == "local"   # and remote too
    assert lane_for(mk("California, USA, Remote; New York, USA, Remote", remote=True), cfg) == "remote"
    assert lane_for(mk("Remote, New Jersey", remote=True), cfg) == "nynj"                 # NY/NJ can be remote
    assert lane_for(mk("New Jersey - New York City Metro - Remote", remote=True), cfg) == "nynj"
    assert lane_for(mk("New York, NY; Remote", remote=True), cfg) == "nynj"
    assert lane_for(mk("Remote - US", "Anywhere in the United States", remote=True), cfg) == "remote"
    assert lane_for(mk("Seattle, WA, United States", onsite), cfg) is None
    cfg["search"]["lanes"]["nynj"]["require_hybrid"] = True                        # the stricter setting still works
    assert lane_for(mk("New York, NY", onsite), cfg) is None
    assert lane_for(mk("New York, NY", "This is a hybrid role, 3 days in office."), cfg) == "nynj"


def test_us_status_on_real_location_formats():
    from agent.text import us_status
    us = ["San Francisco, CA", "NYC, SF, Chi, Remote", "Remote - US", "US-Remote, US-Chicago", "Plano, TX,US, US",
          "Remote, Pennsylvania", "New York City, Toronto, Chicago, or Remote", "Dublin, OH", "Cambridge, MA",
          "Georgia; Illinois; New York", "Redwood City", "USA - PA - Oaks"]
    abroad = ["London, UK", "Dublin, Ireland", "Bengaluru, KA,IN, IN", "Toronto, ON,CA, CA", "Remote - Canada",
              "IL-Israel-Remote", "DE-Berlin-Trion Building", "GBR LNDN 25 Walbrook FL5", "Remote UK", "Mexico City",
              "Germany, Remote; France, Remote", "Melbourne, Australia", "Tel Aviv, IL", "Singapore, SG"]
    assert [l for l in us if us_status(l) != "us"] == []
    assert [l for l in abroad if us_status(l) != "non_us"] == []
    assert us_status("Remote") == "unknown"
    assert us_status("Remote", "Open to candidates anywhere in the US.") == "us"


def test_gate6_rejects_non_us_before_freshness(env):
    from agent.models import Posting
    from agent.validate import local_gates
    cfg = load().raw
    p = Posting(company="Acme", ats_type="greenhouse", ats_job_id="9", title="Solutions Architect", location="London, UK",
                description="Remote role.", apply_url="u", is_remote=True)
    results, lane = local_gates(p, cfg, 1, set(), set())
    assert lane is None and results[-1].gate == "6 location" and "Outside the United States" in results[-1].reason
    bare = Posting(company="Acme", ats_type="greenhouse", ats_job_id="10", title="Solutions Architect", location="Remote",
                   description="Work from anywhere.", apply_url="u", is_remote=True)
    assert "no US location" in local_gates(bare, cfg, 1, set(), set())[0][-1].reason


def test_dedup_is_by_job_id_not_title():
    from agent.models import Posting
    from agent.validate import g8_history
    mk = lambda jid: Posting(company="Amazon", ats_type="amazon", ats_job_id=jid, title="Solutions Architect",
                             location="New York, NY", description="", apply_url="u")
    a, b = mk("111"), mk("222")                         # same title, company and city, different job IDs
    seen = {a.key}
    assert g8_history(b, set(), seen).passed            # a different job ID is a different job
    assert not g8_history(mk("111"), set(), seen).passed
    assert not g8_history(b, {b.key}, set()).passed     # already applied or rejected


def test_gate3_posted_or_updated_within_limit(env):
    from datetime import timedelta
    from agent.models import Posting
    from agent.validate import g3_fresh, now
    cfg = load().raw
    cfg["validation"]["max_age_days"] = 21              # pinned: the assertions below assume a 21 day limit

    def mk(posted_days, updated_days=None):
        return Posting(company="Acme", ats_type="greenhouse", ats_job_id="1", title="Solutions Architect", location="Remote",
                       description="x", apply_url="u",
                       first_published=now() - timedelta(days=posted_days) if posted_days is not None else None,
                       updated_at=now() - timedelta(days=updated_days) if updated_days is not None else None)
    assert g3_fresh(mk(10), cfg).passed                       # posted 10 days ago
    assert not g3_fresh(mk(25), cfg).passed                   # posted 25 days ago, never updated
    r = g3_fresh(mk(40, 5), cfg)                              # old posting, updated 5 days ago: counts as fresh
    assert r.passed and "updated" in r.evidence
    r = g3_fresh(mk(40, 30), cfg)                             # both dates older than 21 days
    assert not r.passed and "limit 21" in r.reason
    assert g3_fresh(mk(None, 3), cfg).passed                  # only an updated date
    assert not g3_fresh(mk(None, None), cfg).passed           # no date at all


def test_off_domain_title_words_are_excluded(env):
    cfg = load().raw
    for t in ["Senior Product Manager, AI Physics", "Product Manager, AI for Quantum", "Ataccama Solution Architect",
              "PTC Windchill Solution Architect", "Resident Solution Architect (Databricks)",
              "Principal Solution Architect, ITSM", "Solutions Engineer, SMB - Phoenix Market Remote",
              "Senior Principal Inbound Product Manager, CRM Voice AI", "Product Solutions Architect - FinOps"]:
        assert not validate.title_relevant(t, cfg), t
    for t in ["Partner Solutions Architect, Global Partner Development", "Senior Billing Solution Architect",
              "Sr Solutions Architect, Media and Entertainment, AGS TMEGS", "Solutions Engineer, Wireless",
              "Principal Architect - Sales Engineer", "Technical Product Manager, Payments Platform"]:
        assert validate.title_relevant(t, cfg), t
