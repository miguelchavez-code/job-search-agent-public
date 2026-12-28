#!/usr/bin/env python3
"""Find which job board each candidate company uses, so it can be added to config/config.yaml.

Run on the Mac (needs internet, no Claude usage, standard library only):
    python3 scripts/probe_companies.py           # telecom, billing and payments companies
    python3 scripts/probe_companies.py banks     # banks and financial services
Writes data/probe_results.json (or data/probe_results_banks.json) and prints a summary. Takes a few minutes.
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = {"User-Agent": "job-agent-probe/1.0", "Accept": "application/json"}
CTX = ssl.create_default_context()

# Company -> (slugs to try on Greenhouse/Lever/Ashby/SmartRecruiters, Workday tenants to try)
CANDIDATES = {
    "Charter (Spectrum)": (["charter", "spectrum", "chartercommunications"], ["charter", "spectrum"]),
    "AT&T": (["att", "attcareers"], ["att"]),
    "Lumen": (["lumen", "lumentechnologies"], ["lumen", "centurylink"]),
    "Cox Communications": (["cox", "coxcommunications", "coxenterprises", "CoxEnterprises2"], ["cox", "coxenterprises"]),
    "Frontier Communications": (["frontier", "frontiercommunications"], ["frontier", "ftr"]),
    "Altice USA (Optimum)": (["alticeusa", "altice", "optimum"], ["alticeusa", "altice"]),
    "Chargebee": (["chargebee"], ["chargebee"]),
    "Recurly": (["recurly"], ["recurly"]),
    "Maxio": (["maxio", "maxiohq"], ["maxio"]),
    "Metronome": (["metronome"], []),
    "BillingPlatform": (["billingplatform"], ["billingplatform"]),
    "Conga": (["conga", "congacareers"], ["conga"]),
    "Optiva": (["optiva", "optivainc"], ["optiva"]),
    "Avalara": (["avalara"], ["avalara"]),
    "Fiserv": ([], ["fiserv"]),
    "PayPal": ([], ["paypal"]),
    "Global Payments": (["globalpayments", "tsys"], ["tsys", "globalpayments"]),
    "Mastercard": ([], ["mastercard"]),
    "Boomi": (["boomi", "boomilp"], ["boomi"]),
    "Kaseya": (["kaseya"], ["kaseya"]),
    "Cartesian": (["cartesian", "cartesianinc"], ["cartesian"]),
    "Alvarez & Marsal": (["alvarezandmarsal", "alvarezmarsal", "am"], ["alvarezandmarsal", "alvarezmarsal"]),
    "Clarivate": (["clarivate"], ["clarivate"]),
}
# Banks and financial services (run with: python3 scripts/probe_companies.py banks)
BANKS = {
    "Bank of America": ([], ["ghr", "bankofamerica"]),
    "Wells Fargo": ([], ["wf", "wellsfargo"]),
    "Citi": ([], ["citi"]),
    "Capital One": ([], ["capitalone"]),
    "PNC": ([], ["pnc"]),
    "TD Bank": ([], ["td", "tdbank"]),
    "Truist": ([], ["truist"]),
    "U.S. Bank": ([], ["usbank"]),
    "Citizens": ([], ["citizensbank", "citizens"]),
    "M&T Bank": ([], ["mtb", "mtbank"]),
    "Santander US": ([], ["santander", "santanderus"]),
    "Morgan Stanley": ([], ["ms", "morganstanley"]),
    "BNY": ([], ["bnymellon", "bny"]),
    "State Street": ([], ["statestreet"]),
    "Fifth Third": ([], ["fifththird", "53"]),
    "Ally": (["ally"], ["ally"]),
    "American Express": (["americanexpress", "amex"], ["aexp", "americanexpress"]),
    "Discover": ([], ["discover"]),
    "Vanguard": ([], ["vanguard"]),
    "Synchrony": ([], ["synchronyfinancial", "synchrony"]),
    "Customers Bank": (["customersbank", "customers"], ["customersbank"]),
    "Chime": (["chime"], ["chime"]),
    "SoFi": (["sofi"], ["sofi"]),
}
GROUPS = {"companies": CANDIDATES, "banks": BANKS}
# Known from public job links (checked 2026-11-10)
KNOWN_WORKDAY = {
    "Bank of America": [("ghr.wd1.myworkdayjobs.com", "ghr", "Lateral-US")],
    "Wells Fargo": [("wd1.myworkdaysite.com", "wf", "WellsFargoJobs"), ("wf.wd1.myworkdayjobs.com", "wf", "WellsFargoJobs")],
    "Citi": [("citi.wd5.myworkdayjobs.com", "citi", "2")],
    "Capital One": [("capitalone.wd12.myworkdayjobs.com", "capitalone", "Capital_One"),
                    ("capitalone.wd1.myworkdayjobs.com", "capitalone", "Capital_One")],
    "PNC": [("pnc.wd5.myworkdayjobs.com", "pnc", "External")],
    "TD Bank": [("td.wd3.myworkdayjobs.com", "td", "TD_Bank_Careers")],
    "U.S. Bank": [("usbank.wd1.myworkdayjobs.com", "usbank", "US_Bank_Careers")],
    "Morgan Stanley": [("ms.wd5.myworkdayjobs.com", "ms", "External")],
    "M&T Bank": [("mtb.wd5.myworkdayjobs.com", "mtb", "MTB")],
    "State Street": [("statestreet.wd1.myworkdayjobs.com", "statestreet", "Global")],
    "BNY": [("bnymellon.wd5.myworkdayjobs.com", "bnymellon", "BNY_Careers")],
    "Fifth Third": [("fifththird.wd5.myworkdayjobs.com", "fifththird", "53")],
    "Truist": [("truist.wd1.myworkdayjobs.com", "truist", "Careers")],
    "Vanguard": [("vanguard.wd5.myworkdayjobs.com", "vanguard", "vanguard_external")],
    "Fiserv": [("fiserv.wd5.myworkdayjobs.com", "fiserv", "EXT")],
    "PayPal": [("paypal.wd1.myworkdayjobs.com", "paypal", "jobs")],
    "Mastercard": [("mastercard.wd1.myworkdayjobs.com", "mastercard", "CorporateCareers")],
}
WD_HOSTS = ["wd1", "wd5", "wd3", "wd12"]
WD_SITES = ["External", "Careers", "External_Careers", "ExternalCareers", "careers", "jobs", "EXT", "Search",
            "{t}", "{T}", "{T}_Careers", "{T}Careers", "{T}_External"]


def get(url, data=None, timeout=12):
    body = json.dumps(data).encode() if data is not None else None
    headers = dict(UA, **({"Content-Type": "application/json"} if body else {}))
    req = urllib.request.Request(url, data=body, headers=headers, method="POST" if body else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace") or "null")
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def try_boards(slug):
    out = []
    s, j = get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    if s == 200 and isinstance(j, dict) and j.get("jobs") is not None:
        out.append({"type": "greenhouse", "slug": slug, "jobs": len(j["jobs"])})
    s, j = get(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    if s == 200 and isinstance(j, list) and j:
        out.append({"type": "lever", "slug": slug, "jobs": len(j)})
    s, j = get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    if s == 200 and isinstance(j, dict) and j.get("jobs"):
        out.append({"type": "ashby", "slug": slug, "jobs": len(j["jobs"])})
    s, j = get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1")
    if s == 200 and isinstance(j, dict) and j.get("totalFound"):
        out.append({"type": "smartrecruiters", "slug": slug, "jobs": j["totalFound"]})
    return out


def try_workday(host, tenant, site):
    s, j = get(f"https://{host}/wday/cxs/{tenant}/{site}/jobs", {"limit": 1, "offset": 0, "searchText": "", "appliedFacets": {}})
    if s == 200 and isinstance(j, dict) and j.get("total"):
        return {"type": "workday", "host": host, "tenant": tenant, "site": site, "jobs": j["total"]}
    return None


def probe(name):
    slugs, tenants = ALL[name]
    found = []
    for slug in slugs:
        found += try_boards(slug)
    combos = list(KNOWN_WORKDAY.get(name, []))
    for t in tenants:
        for h in WD_HOSTS:
            for site in WD_SITES:
                combos.append((f"{t}.{h}.myworkdayjobs.com", t,
                               site.replace("{t}", t).replace("{T}", t.capitalize())))
    with ThreadPoolExecutor(max_workers=10) as ex:
        hits = [h for h in ex.map(lambda c: try_workday(*c), combos) if h]
    if hits:
        found.append(max(hits, key=lambda h: h["jobs"]))
    return name, found


ALL = {**CANDIDATES, **BANKS}


def main():
    args = sys.argv[1:]
    group = args[0] if len(args) == 1 and args[0] in GROUPS else None
    names = list(GROUPS[group]) if group else (args or list(CANDIDATES))
    results = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for name, found in ex.map(probe, names):
            results[name] = found
            best = max(found, key=lambda f: f["jobs"]) if found else None
            print(f"{'FOUND' if best else 'none '}  {name:<26} " +
                  (f"{best['type']} {best.get('slug') or best['host'] + '/' + best['site']} ({best['jobs']} jobs)" if best else
                   "no supported job board found (may use its own career site)"))
    fname = f"probe_results_{group}.json" if group and group != "companies" else "probe_results.json"
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", fname)
    with open(out, "w") as f:
        json.dump(results, f, indent=2)
    print(f"\nSaved {os.path.normpath(out)}")


if __name__ == "__main__":
    main()
