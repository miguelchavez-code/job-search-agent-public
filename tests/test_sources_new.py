"""Amazon source and the Workday title prefilter, with stubbed HTTP."""
from agent import http
from agent.config import load
from agent.sources import amazon, workday
from agent import validate


class Resp:
    def __init__(self, status, payload=None, text="", url=""):
        self.status_code, self._p, self.text, self.url = status, payload, text, url

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


AMZ = [
    {"id_icims": "3070001", "title": "Sr. Solutions Architect, Telecom", "city": "Philadelphia", "state": "PA",
     "country_code": "USA", "normalized_location": "Philadelphia, Pennsylvania, USA", "posted_date": "October  9, 2026",
     "job_path": "/en/jobs/3070001/sr-solutions-architect-telecom",
     "description": "<p>Lead telecom BSS migrations to AWS.</p>",
     "basic_qualifications": "<p>10+ years. The base pay ranges from $165,000/year up to $286,000/year.</p>"},
    {"id_icims": "3070002", "title": "Software Development Engineer", "city": "Seattle", "state": "WA",
     "country_code": "USA", "posted_date": "October 1, 2026", "job_path": "/en/jobs/3070002/sde"},
    {"id_icims": "3070003", "title": "Solutions Architect, Media", "normalized_location": "Virtual, USA",
     "country_code": "USA", "posted_date": "October 10, 2026", "job_path": "/en/jobs/3070003/sa-media"},
]


def test_amazon_list_and_check(env, monkeypatch):
    cfg = load()

    def fake_get(url, **kw):
        if url.endswith("search.json"):
            return Resp(200, {"jobs": AMZ if kw["params"]["offset"] == 0 else []})
        if "3070001" in url:
            return Resp(200, text="<h1>Sr. Solutions Architect, Telecom</h1><a>Apply now</a>", url=url)
        return Resp(404, url="https://www.amazon.jobs/en/search")

    monkeypatch.setattr(http, "get", fake_get)
    posts = amazon.list_postings({"name": "Amazon", "search": ["solutions architect"]},
                                 title_ok=lambda t: validate.title_relevant(t, cfg.raw))
    by_id = {p.ats_job_id: p for p in posts}
    assert set(by_id) == {"3070001", "3070003"}          # the engineering role is skipped
    p = by_id["3070001"]
    assert p.location == "Philadelphia, PA, United States"
    assert p.first_published and p.first_published.day == 9
    assert (p.pay_min, p.pay_max) == (165000, 286000)
    assert by_id["3070003"].is_remote
    assert amazon.check_open(p)[0] is True
    assert amazon.check_open(by_id["3070003"])[0] is False
    assert validate.g1_source(p).passed


def test_workday_skips_details_for_other_titles(env, monkeypatch):
    cfg = load()
    detail_calls = []

    def fake_post(url, **kw):
        return Resp(200, {"total": 2, "jobPostings": [
            {"title": "Principal Solution Architect", "externalPath": "/job/PA/Principal-SA_R1", "postedOn": "Posted 2 Days Ago"},
            {"title": "Retail Sales Associate", "externalPath": "/job/PA/Retail_R2", "postedOn": "Posted Today"}]})

    def fake_get(url, **kw):
        detail_calls.append(url)
        return Resp(200, {"jobPostingInfo": {"title": "Principal Solution Architect", "jobReqId": "R1",
                                             "location": "Philadelphia, PA", "jobDescription": "<p>x</p>"}})

    monkeypatch.setattr(http, "post", fake_post)
    monkeypatch.setattr(http, "get", fake_get)
    c = {"name": "Acme", "host": "acme.wd1.myworkdayjobs.com", "tenant": "acme", "site": "Careers", "search": ["architect"]}
    posts = workday.list_postings(c, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
    assert [p.requisition_id for p in posts] == ["R1"]
    assert len(detail_calls) == 1


def test_workday_us_facet_found_flat_and_nested():
    flat = [{"facetParameter": "locationCountry", "values": [
        {"descriptor": "Canada", "id": "ca1"}, {"descriptor": "United States of America", "id": "us1", "count": 90}]}]
    nested = [{"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": "locations", "values": [{"descriptor": "Philadelphia, PA", "id": "phl"}]},
        {"facetParameter": "Location_Country", "values": [{"descriptor": "United States", "id": "us2"}]}]}]
    assert workday.find_us_facet(flat) == {"locationCountry": ["us1"]}
    assert workday.find_us_facet(nested) == {"Location_Country": ["us2"]}
    assert workday.find_us_facet([{"facetParameter": "jobFamily", "values": [{"descriptor": "Sales", "id": "x"}]}]) == {}
    assert workday.find_us_facet(None) == {}


def test_workday_asks_for_us_jobs_and_skips_listings_abroad(env, monkeypatch):
    cfg = load()
    workday._us_facets.clear()
    posts_sent, detail_calls = [], []

    def fake_post(url, **kw):
        posts_sent.append(kw["json"]["appliedFacets"])
        if kw["json"]["limit"] == 1:                       # the one time read of the site's filters
            return Resp(200, {"total": 500, "jobPostings": [], "facets": [{"facetParameter": "locationCountry",
                              "values": [{"descriptor": "United States of America", "id": "us1"}]}]})
        return Resp(200, {"total": 3, "jobPostings": [
            {"title": "Principal Solution Architect", "externalPath": "/job/PA/SA_R1", "locationsText": "Philadelphia, PA",
             "postedOn": "Posted 2 Days Ago"},
            {"title": "Solution Architect", "externalPath": "/job/IN/SA_R2", "locationsText": "Bangalore, India",
             "postedOn": "Posted Today"},
            {"title": "Senior Solution Architect", "externalPath": "/job/X/SA_R3", "locationsText": "2 Locations",
             "postedOn": "Posted Today"}]})

    def fake_get(url, **kw):
        detail_calls.append(url)
        rid = "R1" if "R1" in url else "R3"
        return Resp(200, {"jobPostingInfo": {"title": "Solution Architect", "jobReqId": rid,
                                             "location": "Philadelphia, PA", "jobDescription": "<p>x</p>"}})

    monkeypatch.setattr(http, "post", fake_post)
    monkeypatch.setattr(http, "get", fake_get)
    c = {"name": "Bank", "host": "bank.wd1.myworkdayjobs.com", "tenant": "bank", "site": "Careers", "search": ["architect"]}
    posts = workday.list_postings(c, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
    assert posts_sent[0] == {} and posts_sent[1] == {"locationCountry": ["us1"]}     # filter read once, then used
    assert sorted(p.requisition_id for p in posts) == ["R1", "R3"]                   # India skipped, unclear kept
    assert not any("R2" in u for u in detail_calls)                                  # no detail request for India
    workday.list_postings(c, title_ok=lambda t: validate.title_relevant(t, cfg.raw))
    assert sum(1 for f in posts_sent if f == {}) == 1                                # filter not read again this run
