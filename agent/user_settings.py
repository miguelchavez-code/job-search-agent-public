"""Settings you change on the review page, kept in one file (data/settings.yaml) on top of the defaults in
config/config.yaml and config/skills.yaml, which are never rewritten. Lists replace the default list; maps merge.
Every save is logged in data/settings_history.jsonl with the file before and after, so any save can be restored.

Older pages saved data/overrides.yaml and data/companies.yaml; they are read as part of these settings and folded
into settings.yaml (and renamed *.migrated) on the first save."""
from __future__ import annotations

import copy
import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import yaml

FILE = "settings.yaml"
HISTORY = "settings_history.jsonl"
LANE_FIELDS = ("label", "size", "places", "states", "require_hybrid", "radius_miles")


def _data_dir() -> Path:
    from . import config
    return config.DATA_DIR


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _legacy() -> dict:
    """overrides.yaml and companies.yaml from before settings.yaml existed, in the settings.yaml shape."""
    out: dict = {}
    d = _data_dir()
    ov = d / "overrides.yaml"
    if ov.exists():
        for k, v in (yaml.safe_load(ov.read_text(encoding="utf-8")) or {}).items():
            if k == "serpapi_paused":
                out.setdefault("discovery", {})["serpapi_paused"] = bool(v)
            elif k == "draft_min_score":
                out.setdefault("scoring", {})[k] = v
            else:
                out.setdefault("validation", {})[k] = v
    co = d / "companies.yaml"
    if co.exists():
        paused = (yaml.safe_load(co.read_text(encoding="utf-8")) or {}).get("paused") or []
        out.setdefault("companies", {})["paused"] = [str(n) for n in paused]
    return out


def merge(base: dict, patch: dict) -> dict:
    """Maps merge, anything else replaces; a None value removes the key."""
    out = copy.deepcopy(base)
    for k, v in (patch or {}).items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict):
            sub = merge(out[k] if isinstance(out.get(k), dict) else {}, v)
            if sub or not v:
                out[k] = sub
            else:
                out.pop(k, None)              # nothing left under this key (a reset of values never set)
        else:
            out[k] = copy.deepcopy(v)
    return out


def read() -> dict:
    p = _data_dir() / FILE
    current = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}) if p.exists() else {}
    return merge(_legacy(), current)


def _dump(s: dict) -> str:
    return ("# Settings changed on the review page (Settings). Defaults live in config/config.yaml and\n"
            "# config/skills.yaml. Safe to edit by hand; the page shows every save under Settings > Versions.\n"
            + yaml.safe_dump(s, sort_keys=False, allow_unicode=True))


def save(area: str, patch: dict, summary: str) -> dict:
    """Merges patch into the settings, writes them and logs the save. Returns the new settings."""
    d = _data_dir()
    before = read()
    after = merge(before, patch)
    if after == before:
        return after
    (d / FILE).write_text(_dump(after), encoding="utf-8")
    for legacy in ("overrides.yaml", "companies.yaml"):       # now folded into settings.yaml
        p = d / legacy
        if p.exists():
            p.rename(p.with_suffix(".yaml.migrated"))
    with (d / HISTORY).open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": uuid.uuid4().hex[:10], "ts": _now(), "area": area, "summary": summary,
                            "before": before, "after": after}) + "\n")
    return after


def history(limit: int = 100) -> list[dict]:
    p = _data_dir() / HISTORY
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return list(reversed(rows))[:limit]


def restore(entry_id: str, which: str = "before") -> dict:
    """Puts the settings back as they were before (or right after) a logged save, as a new save."""
    entry = next((h for h in history(10000) if h["id"] == entry_id), None)
    if not entry:
        raise KeyError(entry_id)
    target = entry[which]
    d = _data_dir()
    before = read()
    (d / FILE).write_text(_dump(target), encoding="utf-8")
    with (d / HISTORY).open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": uuid.uuid4().hex[:10], "ts": _now(), "area": entry["area"],
                            "summary": f"Restored: {entry['summary']} ({which} that save)", "before": before,
                            "after": target}) + "\n")
    return target


def apply(raw: dict, skills: dict, s: dict | None = None) -> None:
    """Layers the saved settings onto the loaded config.yaml (raw) and skills.yaml (skills), in place."""
    s = read() if s is None else s
    for k, v in (s.get("validation") or {}).items():
        if k in raw.get("validation", {}):
            raw["validation"][k] = v
    for k, v in (s.get("scoring") or {}).items():
        raw.setdefault("scoring", {})[k] = v
    for k, v in (s.get("discovery") or {}).items():
        raw.setdefault("discovery", {})[k] = v
    for area in ("claude", "pdf", "notify"):          # Advanced page
        if isinstance(s.get(area), dict):
            raw[area] = merge(raw.get(area) or {}, s[area])
    search = s.get("search") or {}
    for k in ("target_titles", "exclude_title_words", "qualified_targets"):
        if k in search:
            raw.setdefault("search", {})[k] = copy.deepcopy(search[k])
    for lane, fields in (search.get("lanes") or {}).items():
        if lane in raw.get("search", {}).get("lanes", {}):
            for f in LANE_FIELDS:
                if f in fields:
                    raw["search"]["lanes"][lane][f] = copy.deepcopy(fields[f])
    added = [c for c in ((s.get("companies") or {}).get("added") or []) if isinstance(c, dict) and c.get("name")]
    if added:
        known = {c.get("name") for c in raw.get("companies") or []}
        raw["companies"] = list(raw.get("companies") or []) + [dict(c, added_on_page=True) for c in added
                                                               if c["name"] not in known]
    terms = (s.get("skills") or {}).get("terms")
    if isinstance(terms, list) and terms:
        skills["terms"] = copy.deepcopy(terms)


# ---------- careers page links ----------
def detect_company(url: str) -> dict | None:
    """The job site and its fields from a careers page link, or None when the agent cannot read that site."""
    u = (url or "").strip()
    pats = [
        (r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([A-Za-z0-9_-]+)", "greenhouse", "slug"),
        (r"jobs\.lever\.co/([A-Za-z0-9_.-]+)", "lever", "slug"),
        (r"jobs\.ashbyhq\.com/([A-Za-z0-9_.%-]+)", "ashby", "slug"),
        (r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_-]+)", "smartrecruiters", "company_id"),
    ]
    for pat, typ, field in pats:
        m = re.search(pat, u, re.I)
        if m:
            return {"type": typ, field: m.group(1)}
    m = re.search(r"([a-z0-9-]+)\.(wd\d+)\.myworkday(?:jobs|site)\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?:recruiting/[a-z0-9-]+/)?([A-Za-z0-9_-]+)",
                  u, re.I)
    if m:
        tenant, wd, site = m.groups()
        host = m.group(0).split("/")[0]
        return {"type": "workday", "host": host, "tenant": tenant.lower(), "site": site}
    return None


DEFAULT_SEARCH = ["solution architect", "solutions engineer", "product manager", "technical product manager",
                  "business analyst"]
REQUIRED = {"greenhouse": ["slug"], "lever": ["slug"], "ashby": ["slug"], "smartrecruiters": ["company_id"],
            "workday": ["host", "tenant", "site"]}


def clean_company(body: dict) -> dict:
    """A company entry from the Add company form, checked. Raises ValueError with a plain message."""
    name = (body.get("name") or "").strip()
    typ = (body.get("type") or "").strip().lower()
    if not name:
        raise ValueError("Give the company a name")
    if typ not in REQUIRED:
        raise ValueError("Pick the job site: Greenhouse, Lever, Ashby, Workday or SmartRecruiters")
    c = {"name": name, "type": typ}
    for f in REQUIRED[typ]:
        v = (body.get(f) or "").strip()
        if not v:
            raise ValueError(f"Missing {f.replace('_', ' ')} for {typ.title()}")
        c[f] = v
    if typ in ("workday", "smartrecruiters"):
        search = [s.strip() for s in (body.get("search") or DEFAULT_SEARCH) if str(s).strip()]
        c["search"] = search or DEFAULT_SEARCH
    return c
