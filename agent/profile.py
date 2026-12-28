"""Compact views of the master resume, rebuilt only when the master file changes.

The master resume stays the fact bank: the writer picks from it and the accuracy guard checks against it.
Comparing a job description with the whole master inflates every match (it lists everything you ever did),
and sending 30 KB to every recruiter call wastes Pro usage. So one Claude call derives:

  skills index   every skill, tool, method, domain and certification, with recency (current role, recent,
                 older), depth (led, hands on, exposure) and a quote of the master line that proves it.
                 Entries whose quote is not found in the master are dropped, so the index cannot invent.
  profile card   a short summary for the recruiter: role families, years, top quantified wins, gaps.

Both are cached in data/profile.json with the master's hash; data/skills_index.md is a readable copy."""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from .llm import ask_json

log = logging.getLogger(__name__)

GENERIC = {"solution", "solutions", "system", "systems", "platform", "platforms", "tool", "tools", "experience",
           "design", "development", "integration", "integrations", "implementation", "implementations", "software",
           "technology", "technologies", "skills", "knowledge", "and", "or", "of", "the", "a", "with", "for",
           "process", "processes", "best", "practices", "strategy", "api", "apis", "cloud", "erp"}
RECENCY_WEIGHT = {"current": 1.0, "recent": 0.8, "older": 0.5}
DEPTH_WEIGHT = {"led": 1.0, "hands_on": 1.0, "exposure": 0.7}

SCHEMA = {
    "type": "object",
    "properties": {
        "skills": {"type": "array", "maxItems": 120, "items": {"type": "object", "properties": {
            "term": {"type": "string"},
            "synonyms": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
            "kind": {"type": "string", "enum": ["skill", "tool", "method", "domain", "certification"]},
            "recency": {"type": "string", "enum": ["current", "recent", "older"]},
            "depth": {"type": "string", "enum": ["led", "hands_on", "exposure"]},
            "evidence": {"type": "string"}},
            "required": ["term", "synonyms", "kind", "recency", "depth", "evidence"]}},
        "card": {"type": "object", "properties": {
            "headline": {"type": "string"},
            "years_total": {"type": "integer"},
            "role_families": {"type": "array", "items": {"type": "string"}},
            "domains": {"type": "array", "items": {"type": "string"}},
            "top_achievements": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
            "certifications": {"type": "array", "items": {"type": "string"}},
            "education": {"type": "array", "items": {"type": "string"}},
            "gaps": {"type": "array", "items": {"type": "string"}}},
            "required": ["headline", "years_total", "role_families", "domains", "top_achievements",
                         "certifications", "education", "gaps"]},
    },
    "required": ["skills", "card"],
}

PROMPT = """Build a compact index of the candidate's master resume below. It is used to match job descriptions,
so be precise and complete, and never add anything the master resume does not state.

skills: 60 to 120 entries covering hard skills, tools and platforms, methods, business and industry domains,
and certifications. One concept per entry, named the way job descriptions usually write it, with up to 5
common variants or abbreviations in synonyms.
  recency: "current" if used in the current role, "recent" if within the last 6 years, else "older".
  depth: "led" if the candidate owned or led it, "hands_on" if did it, "exposure" if only worked alongside it.
  evidence: copy an exact phrase of 4 to 15 words from the master resume that proves it (verbatim).
card: a short profile a recruiter would read first. top_achievements must keep the master's exact figures.
  gaps: the honest gaps the master states (for example under Known Gaps), plus none you invent.
If the master has an "Agent Rules" section, respect it (for example approved wording for tenure).

<master_resume>
{master}
</master_resume>"""


def master_hash(master: str) -> str:
    return hashlib.sha256(master.encode("utf-8")).hexdigest()[:16]


def _norm(s: str) -> str:
    s = s.lower().replace("-", " ").replace("/", " ").replace("&", " and ")
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9+#.$% ]", " ", s)).strip()


MAX_SKIPPED_WORDS = 3   # a quote may leave out up to 3 words of the master's sentence, never add or reorder any


def _words(s: str) -> list[str]:
    """Words with sentence punctuation trimmed, so 'management.' at the end of a sentence matches 'management'."""
    return [w for w in (t.strip(".") for t in s.split()) if w]


def _quote_found(ev: str, master_words: list[str], master_text: str) -> bool:
    """True when the quote is in the master verbatim, or its words appear in the same order in one stretch of the
    master with at most MAX_SKIPPED_WORDS words left out (Claude often drops an adjective when quoting)."""
    if not ev:
        return False
    if ev in master_text:
        return True
    words = _words(ev)
    if len(words) < 4:
        return False
    for start, w in enumerate(master_words):
        if w != words[0]:
            continue
        i, skipped = start + 1, 0
        for target in words[1:]:
            while i < len(master_words) and master_words[i] != target and skipped <= MAX_SKIPPED_WORDS:
                i += 1
                skipped += 1
            if i >= len(master_words) or skipped > MAX_SKIPPED_WORDS:
                break
            i += 1
        else:
            return True
    return False


def _verified(skills: list[dict], master: str) -> tuple[list[dict], list[dict]]:
    m = _norm(master)
    mw = _words(m)
    keep, dropped = [], []
    for s in skills:
        ev = _norm(s.get("evidence", ""))
        (keep if _quote_found(ev, mw, m) else dropped).append(s)
    return keep, dropped


def _fake(master: str, vocab: dict) -> dict:
    """Offline stand in: vocabulary terms found in the master, with the line they appear on as evidence."""
    lines = [l.strip("-* ") for l in master.splitlines() if l.strip()]
    skills = []
    for t in vocab.get("terms", []):
        for w in [t["term"], *t.get("synonyms", [])]:
            hit = next((l for l in lines if re.search(rf"(?<![a-z0-9]){re.escape(_norm(w))}(?![a-z0-9])", _norm(l))), None)
            if hit:
                skills.append({"term": t["term"], "synonyms": t.get("synonyms", [])[:5], "kind": "skill",
                               "recency": "current", "depth": "hands_on", "evidence": hit[:120]})
                break
    return {"skills": skills, "card": {"headline": lines[1] if len(lines) > 1 else "", "years_total": 15,
                                       "role_families": [], "domains": [], "top_achievements": [],
                                       "certifications": [], "education": [], "gaps": []}}


def _paths(data_dir: Path) -> tuple[Path, Path]:
    return data_dir / "profile.json", data_dir / "skills_index.md"


def load_or_build(master: str, data_dir: Path, vocab: dict, model: str, timeout: int, force: bool = False) -> dict:
    path, md_path = _paths(data_dir)
    h = master_hash(master)
    if path.exists() and not force:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached.get("hash") == h:
            return cached
    log.info("Master resume changed; rebuilding the skills index and profile card")
    data = ask_json(PROMPT.format(master=master), SCHEMA, model=model, timeout=max(timeout, 300), task="profile",
                    fake=lambda: _fake(master, vocab))
    keep, dropped = _verified(data.get("skills", []), master)
    out = {"hash": h, "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "skills": keep, "card": data.get("card", {}), "dropped": dropped}
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    md_path.write_text(to_markdown(out), encoding="utf-8")
    if dropped:
        log.warning("Dropped %d index entries whose evidence is not in the master resume", len(dropped))
    return out


def to_markdown(p: dict) -> str:
    c = p.get("card", {})
    out = [f"# Skills index and profile card", f"Built {p['built_at']} from master resume {p['hash']}.", "",
           "## Profile card", f"**{c.get('headline', '')}**", f"Years: {c.get('years_total', '')}", ""]
    for label, key in (("Role families", "role_families"), ("Domains", "domains"), ("Top achievements", "top_achievements"),
                       ("Certifications", "certifications"), ("Education", "education"), ("Gaps", "gaps")):
        out.append(f"**{label}**")
        out += [f"- {x}" for x in c.get(key, [])] + [""]
    out += ["## Skills index", "", "| Term | Kind | Recency | Depth | Evidence |", "| --- | --- | --- | --- | --- |"]
    for s in sorted(p["skills"], key=lambda s: (s["kind"], s["term"].lower())):
        out.append(f"| {s['term']} | {s['kind']} | {s['recency']} | {s['depth']} | {s['evidence']} |")
    if p.get("dropped"):
        out += ["", "## Dropped (evidence not found in the master)", ""] + [f"- {s['term']}: {s.get('evidence', '')}" for s in p["dropped"]]
    return "\n".join(out) + "\n"


def card_text(p: dict) -> str:
    """The profile card plus a one line skills list, for recruiter and keyword prompts (about 1.5 to 3 KB)."""
    c = p.get("card", {})
    lines = [c.get("headline", ""), f"Total experience: {c.get('years_total', '')} years",
             "Role families: " + "; ".join(c.get("role_families", [])),
             "Domains: " + "; ".join(c.get("domains", [])), "Top achievements:"]
    lines += [f"- {a}" for a in c.get("top_achievements", [])]
    lines += ["Certifications: " + "; ".join(c.get("certifications", [])),
              "Education: " + "; ".join(c.get("education", [])),
              "Known gaps: " + "; ".join(c.get("gaps", []))]
    by = {"current": [], "recent": [], "older": []}
    for s in p.get("skills", []):
        by.setdefault(s["recency"], []).append(s["term"] + (" (led)" if s["depth"] == "led" else ""))
    lines += [f"Skills used in the current role: {', '.join(by['current'])}",
              f"Skills used recently: {', '.join(by['recent'])}",
              f"Skills used more than 6 years ago: {', '.join(by['older'])}"]
    return "\n".join(l for l in lines if l.strip())


def _matches(text: str, words: list[str]) -> bool:
    for w in words:
        w = _norm(w)
        if w and re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text):
            return True
    return False


def _covers(name: str, term: str) -> bool:
    """True when an index name and a keyword mean the same thing: one contains the other as whole words and
    the keyword adds only generic words. "Oracle Fusion" covers "Oracle Fusion Cloud
    ERP"; "network services" does not cover "managed network services"; "AI" does not cover "AI readiness"."""
    a, b = _norm(name), _norm(term)
    if not a or not b:
        return False
    if a == b:
        return True
    # The keyword may be shorter than the index name ("SASE" inside "SD-WAN and SASE design"), or longer only by
    # generic words ("REST API integration"). A qualifier that changes the meaning ("managed", "IT", "readiness")
    # makes it a different claim, so it does not count.
    if re.search(rf"(?<![a-z0-9]){re.escape(b)}(?![a-z0-9])", a):
        return True
    if not re.search(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])", b):
        return False
    extra = [w for w in b.split() if w not in a.split()]
    return all(w in GENERIC for w in extra)


def weight_for(term_words: list[str], p: dict) -> float:
    """0 when the index has no matching entry, else recency x depth weight of the best matching entry."""
    best = 0.0
    tw = [w for w in term_words if w]
    for s in p.get("skills", []):
        names = [s["term"], *s.get("synonyms", [])]
        if any(_covers(n, t) for n in names for t in tw):
            best = max(best, RECENCY_WEIGHT.get(s["recency"], 0.5) * DEPTH_WEIGHT.get(s["depth"], 1.0))
    return best


def supports(term: str, synonyms: list[str], p: dict) -> bool:
    """Deterministic: does the candidate have this keyword? Only the verified index counts. The raw master is not
    searched, because it also lists known gaps and things the candidate only worked near."""
    return weight_for([term, *synonyms], p) > 0
