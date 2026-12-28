"""Text helpers: HTML to text, pay ranges, years, travel, state eligibility, dates."""
from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timedelta, timezone

from bs4 import BeautifulSoup

US_STATES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado",
    "CT": "connecticut", "DE": "delaware", "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho",
    "IL": "illinois", "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana",
    "ME": "maine", "MD": "maryland", "MA": "massachusetts", "MI": "michigan", "MN": "minnesota",
    "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska", "NV": "nevada",
    "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania",
    "RI": "rhode island", "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas",
    "UT": "utah", "VT": "vermont", "VA": "virginia", "WA": "washington", "WV": "west virginia",
    "WI": "wisconsin", "WY": "wyoming", "DC": "district of columbia",
}


def html_to_text(raw: str | None) -> str:
    if not raw:
        return ""
    # Greenhouse returns HTML that is itself entity-escaped.
    if "&lt;" in raw and "<" not in raw:
        raw = html_lib.unescape(raw)
    soup = BeautifulSoup(raw, "html.parser")
    for li in soup.find_all("li"):
        li.insert_before("\n- ")
    for tag in soup.find_all(["p", "br", "div", "h1", "h2", "h3", "h4", "ul", "ol"]):
        tag.insert_after("\n")
    text = soup.get_text()
    text = re.sub(r"[ \t ]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


_MONEY = r"\$\s?(\d{2,3}(?:,\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK])"


def _to_int(s: str) -> int:
    s = s.replace(",", "").replace(" ", "")
    if s.lower().endswith("k"):
        return int(float(s[:-1]) * 1000)
    return int(float(s))


def parse_pay(text: str) -> tuple[int | None, int | None]:
    """Finds annual base pay ranges like $160,000 - $210,000 or $160K to $210K. Returns (min, max) across ranges."""
    pairs = re.findall(_MONEY + r"\s*(?:-|–|—|to)\s*(?:USD\s*)?" + _MONEY, text)
    # Amazon style: "ranges from $165,000/year in our lowest geographic market up to $286,000/year"
    pairs += re.findall(_MONEY + r"\s*(?:/\s*year|per year)[^$]{0,80}?\bup to\s*" + _MONEY, text, re.I)
    vals: list[tuple[int, int]] = []
    for a, b in pairs:
        lo, hi = _to_int(a), _to_int(b)
        if 40_000 <= lo <= hi <= 1_500_000:
            vals.append((lo, hi))
    if not vals:
        return None, None
    return min(v[0] for v in vals), max(v[1] for v in vals)


def parse_years(text: str) -> int | None:
    nums = [int(n) for n in re.findall(r"(\d{1,2})\s*\+?\s*(?:or more\s+)?years", text, re.I)]
    nums = [n for n in nums if 1 <= n <= 30]
    return max(nums) if nums else None


def parse_travel(text: str) -> int | None:
    m = re.findall(r"(\d{1,3})\s*%\s*(?:of\s+the\s+time\s+)?travel|travel[^.\n]{0,40}?(\d{1,3})\s*%", text, re.I)
    vals = [int(a or b) for a, b in m if (a or b)]
    return max(vals) if vals else None


def excluded_states(text: str) -> set[str]:
    """Reads sentences like 'not eligible to be hired in CA, CT, NJ, NY, PA' and returns state codes."""
    out: set[str] = set()
    for m in re.finditer(r"not (?:be )?eligible (?:to be hired |for hire |for employment )?in ([^.\n]{2,220})", text, re.I):
        chunk = m.group(1)
        for code, name in US_STATES.items():
            if re.search(rf"\b{code}\b", chunk) or name in chunk.lower():
                out.add(code)
    return out


def mentions_state(location: str, code: str) -> bool:
    return bool(re.search(rf"\b{code}\b", location)) or US_STATES[code] in location.lower()


def is_remote_text(location: str, text: str = "") -> bool:
    loc = location.lower()
    return "remote" in loc or "anywhere" in loc or bool(re.search(r"\bfully remote\b|\b100% remote\b", text.lower()))


# ---------- Work mode (remote, hybrid, onsite or unknown) ----------
# "hybrid" also describes technology (hybrid cloud), so plain wording only counts when it is about the job.
_HYBRID_TEXT = re.compile(
    r"\bhybrid (?:work|working|schedule|role|position|model|arrangement|opportunity|basis|setting|policy|job)\b"
    r"|\b(?:this|the) (?:role|position|job) is (?:a )?hybrid\b|\bhybrid\s*[(:,-]?\s*\d\s*days"
    r"|\b\d\s*\+?\s*days?\s+(?:a|per|each)\s+week\s+(?:in|at|on|from)\s+(?:the |our |an |a )?(?:office|site|campus)"
    r"|\b(?:in[- ]office|on[- ]?site)\s+\d\s*\+?\s*days|\bin (?:the |our )?office \d\s*\+?\s*days")
_FIVE_DAYS = re.compile(r"\b5\s*days?\s+(?:a|per|each)\s+week\s+(?:in|at|on)\s+(?:the |our )?(?:office|site)"
                        r"|\b(?:in[- ]office|on[- ]?site)\s+5\s*days")
_ONSITE_TEXT = re.compile(r"\b(?:this|the) (?:role|position|job) is (?:fully |100% )?(?:on[- ]?site|in[- ]office)\b"
                          r"|\b(?:fully|100%) (?:on[- ]?site|in[- ]office)\b|\bon[- ]?site (?:role|position)\b")
_REMOTE_TEXT = re.compile(r"\bfully remote\b|\b100% remote\b|\bremote[- ]first\b|\bwork from anywhere\b")
WORK_MODES = ("remote", "hybrid", "onsite", "unknown")


def _single_place(location: str) -> bool:
    """True when the location names one city or site, for example "Charlotte, North Carolina"."""
    loc = (location or "").strip()
    if not loc or re.search(r"[;|\n]|\s(?:or|and)\s|\bmultiple\b|\blocations\b", loc, re.I):
        return False
    return not re.fullmatch(r"(?:usa?|u\.s\.?|united states(?: of america)?)", loc.strip(" ."), re.I)


def work_mode(location: str, text: str = "", hint: str = "", source_remote: bool = False) -> str:
    """remote, hybrid, onsite or unknown, from the strongest signal first:
    1. the LinkedIn tags employers add to the description (#LI-Hybrid, #LI-Onsite, #LI-Remote),
    2. the job site's own field (hint: Workday remoteType, Ashby or Lever workplaceType),
    3. the location text, 4. wording in the description (hybrid schedule, in office 3 days, fully remote),
    5. the job site's remote flag (source_remote), 6. a single city with no remote wording (onsite)."""
    t, loc, h = (text or "").lower(), (location or "").lower(), (hint or "").lower()
    if re.search(r"#li-hybrid\b", t):
        return "hybrid"
    if re.search(r"#li-on-?site\b", t):
        return "onsite"
    if re.search(r"#li-remote\b", t):
        return "remote"
    if "hybrid" in h:
        return "hybrid"
    if "remote" in h:
        return "remote"
    if re.search(r"on[- ]?site|in[- ]office|office", h):
        return "onsite"
    if "hybrid" in loc:
        return "hybrid"
    if "remote" in loc or "anywhere" in loc:
        return "remote"
    if re.search(r"\bon[- ]?site\b", loc):
        return "onsite"
    if _FIVE_DAYS.search(t):
        return "onsite"
    if _HYBRID_TEXT.search(t):
        return "hybrid"
    if _REMOTE_TEXT.search(t):
        return "remote"
    if source_remote:
        return "remote"
    if _ONSITE_TEXT.search(t) or _single_place(location):
        return "onsite"
    return "unknown"


def pay_status(pay_min: int | None, pay_max: int | None, target: int | float) -> str:
    """meets (bottom of the range at or above target), partial (target inside the range), below (top of the
    range under target) or unknown (no pay posted)."""
    lo, hi = pay_min or pay_max, pay_max or pay_min
    if not lo or not target:
        return "unknown"
    if lo >= target:
        return "meets"
    if hi < target:
        return "below"
    return "partial"


# ---------- United States check ----------
# Country names and foreign cities that appear in job locations. Two letter country codes are not used: IN (India),
# CA (Canada), DE (Germany), IL (Israel) and PA (Panama) collide with US state codes.
FOREIGN_COUNTRIES = (
    "canada", "mexico", "united kingdom", "england", "scotland", "wales", "northern ireland", "ireland", "germany",
    "deutschland", "france", "spain", "portugal", "italy", "netherlands", "belgium", "luxembourg", "switzerland",
    "austria", "poland", "czech", "czechia", "slovakia", "romania", "hungary", "bulgaria", "croatia", "serbia",
    "greece", "sweden", "norway", "denmark", "finland", "estonia", "latvia", "lithuania", "ukraine", "turkey",
    "turkiye", "israel", "india", "pakistan", "sri lanka", "bangladesh", "china", "hong kong", "taiwan", "japan",
    "korea", "singapore", "malaysia", "indonesia", "philippines", "vietnam", "thailand", "australia", "new zealand",
    "brazil", "brasil", "argentina", "colombia", "chile", "peru", "uruguay", "costa rica", "guatemala", "panama",
    "dominican republic", "puerto rico", "united arab emirates", "uae", "saudi arabia", "qatar", "egypt",
    "south africa", "nigeria", "kenya", "morocco", "emea", "apac", "latam", "europe", "asia pacific")
FOREIGN_CITIES = (
    "toronto", "vancouver", "montreal", "ottawa", "calgary", "edmonton", "waterloo", "mexico city", "guadalajara",
    "monterrey", "edinburgh", "glasgow", "belfast", "cork", "galway", "amsterdam", "rotterdam", "madrid",
    "barcelona", "lisbon", "milan", "munich", "frankfurt", "hamburg", "stuttgart", "dusseldorf", "zurich", "geneva",
    "vienna", "warsaw", "krakow", "wroclaw", "prague", "bucharest", "budapest", "sofia", "stockholm", "oslo",
    "copenhagen", "helsinki", "tallinn", "kyiv", "istanbul", "tel aviv", "herzliya", "haifa", "bengaluru",
    "bangalore", "hyderabad", "pune", "chennai", "mumbai", "gurgaon", "gurugram", "noida", "new delhi", "delhi",
    "kolkata", "ahmedabad", "beijing", "shanghai", "shenzhen", "tokyo", "osaka", "seoul", "sydney", "brisbane",
    "perth", "auckland", "sao paulo", "são paulo", "bogota", "bogotá", "medellin", "buenos aires", "santiago",
    "lima", "manila", "kuala lumpur", "jakarta", "bangkok", "ho chi minh", "dubai", "abu dhabi", "riyadh",
    "cairo", "johannesburg", "cape town", "lagos", "nairobi", "midrand", "berlin", "wien", "warszawa", "yokohama",
    "ontario", "quebec", "british columbia", "alberta", "manitoba", "nova scotia", "uk", "great britain")
# Major US cities and their short forms, so "NYC, SF" or "Redwood City" count as US without a state.
US_CITIES = (
    "new york", "nyc", "manhattan", "brooklyn", "san francisco", "sf", "bay area", "silicon valley", "seattle", "sea",
    "chicago", "chi", "atlanta", "boston", "austin", "dallas", "houston", "los angeles", "la", "denver",
    "philadelphia", "washington dc", "washington, dc", "d.c.", "miami", "palo alto", "redwood city", "menlo park",
    "mountain view", "sunnyvale", "san mateo", "santa clara", "san diego", "portland", "raleigh", "charlotte",
    "nashville", "phoenix", "salt lake city", "minneapolis", "detroit", "pittsburgh", "hoboken", "jersey city",
    "princeton", "alpharetta", "ashburn", "reston", "mclean", "plano", "irving", "new jersey", "amer")
# Country codes that never collide with a US state code (CA, IN, DE, IL, PA, CO, ID, AR and others are left out).
FOREIGN_CC = ("GB", "UK", "FR", "JP", "SG", "BR", "BG", "SE", "NL", "ES", "IT", "AU", "NZ", "MX", "CN", "KR", "PL",
              "CH", "AT", "BE", "DK", "NO", "FI", "IE", "PT", "CZ", "RO", "HU", "AE", "SA", "ZA", "CL", "PE", "PH",
              "MY", "TH", "VN", "TW", "HK", "IND", "GBR", "IRL", "CAN", "MEX", "DEU", "FRA", "ESP", "NLD", "AUS",
              "JPN", "SGP", "BRA", "ISR", "POL", "CHN")
# Foreign city names that are also US cities: foreign unless a US state follows (Dublin, OH; Paris, TX).
AMBIGUOUS_CITIES = ("london", "dublin", "paris", "manchester", "cambridge", "melbourne", "athens",
                    "rome", "birmingham", "san jose", "kingston", "hamilton", "victoria", "richmond")
CANADA_PROVINCES = ("ON", "QC", "BC", "AB", "MB", "SK", "NS", "NB", "NL", "PE")
US_WORDS = re.compile(r"united states|\busa\b|\bu\.s\.a?\.?|\bus\b(?![\w-]*\.(?:com|io))|\bus-|\bamericas?\b(?! latina)", re.I)


def _has(words, text: str) -> str | None:
    for w in words:
        if re.search(rf"(?<![\w]){re.escape(w)}(?![\w])", text):
            return w
    return None


def _state_in(part: str) -> bool:
    if any(re.search(rf"(?<![\w]){name}(?![\w])", part.lower()) for name in US_STATES.values()):
        return True
    return any(re.search(rf"(?:^|[,\s(-]){code}(?:$|[\s,).;-])", part) for code in US_STATES)


def _part_status(part: str) -> str:
    low = part.lower().strip()
    if not low:
        return "unknown"
    if any(re.search(rf"(?:,|\s){code}(?:$|[\s,).])", part) for code in CANADA_PROVINCES):
        return "non_us"
    rep = re.search(r",\s?([A-Z]{2}),\s?\1\b", part)          # Workday style "KA,IN, IN" = region, country
    if rep and rep.group(1) != "US":
        return "non_us"
    if _has(FOREIGN_COUNTRIES, low) and not re.search(r"united states|\busa\b", low):
        # "Georgia" is a US state; "Georgia (country)" never shows up in this search, so no special case.
        return "non_us"
    if US_WORDS.search(part) or _has(US_CITIES, low):
        return "us"
    if any(re.search(rf"(?<![A-Za-z]){cc}(?![A-Za-z])", part) for cc in FOREIGN_CC):
        return "non_us"
    if _has(FOREIGN_CITIES, low):
        return "non_us"
    if _has(AMBIGUOUS_CITIES, low):
        return "us" if _state_in(part) else "non_us"
    if _state_in(part):
        return "us"
    return "unknown"


def us_status(location: str, text: str = "") -> str:
    """'us' when at least one listed location is in the United States, 'non_us' when every listed location is
    abroad, 'unknown' when the location gives no country (bare "Remote", "Hybrid", "Multiple locations").
    For unknown locations the job text decides: an explicit US mention makes it 'us'."""
    parts = [x for x in re.split(r"[;|\n]|\s/\s|\bor\b", location or "") if x.strip()]
    statuses = [_part_status(x) for x in parts] or ["unknown"]
    if "us" in statuses:
        return "us"
    if "non_us" in statuses:
        return "non_us"
    body = (text or "")[:8000]
    if re.search(r"united states|\bu\.s\.(?:\s|-)?based|\bus(?:-|\s)based|within the (?:us|u\.s\.)|"
                 r"\b(?:us|u\.s\.) (?:only|residents|citizens|candidates)|anywhere in the (?:us|u\.s\.)", body, re.I):
        return "us"
    return "unknown"


def is_us_location(location: str) -> bool:
    loc = location.lower()
    if any(w in loc for w in ("united states", "usa", "u.s.", "us-", " us", "remote - us", "north america")):
        return True
    return any(re.search(rf"\b{c}\b", location) for c in US_STATES) or any(n in loc for n in US_STATES.values())


def parse_date(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        # Lever uses milliseconds since epoch
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, tz=timezone.utc)
    s = str(value).strip()
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    s = re.sub(r"\s+", " ", s)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_workday_posted_on(text: str, now: datetime | None = None) -> datetime | None:
    """Workday list items say 'Posted Today', 'Posted Yesterday', 'Posted 5 Days Ago', 'Posted 30+ Days Ago'."""
    now = now or datetime.now(timezone.utc)
    t = (text or "").lower()
    if "today" in t:
        return now
    if "yesterday" in t:
        return now - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*days? ago", t)
    if m:
        return now - timedelta(days=int(m.group(1)) + (1 if "+" in t else 0))
    return None
