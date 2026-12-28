"""LinkedIn as a published copy of the master resume.

The master is the source of truth. This module turns it into copy-ready text for each LinkedIn profile section
(within LinkedIn's length limits) and compares it with the data download LinkedIn gives you (Settings > Data privacy >
Get a copy of your data), so you can see what is missing or different on either side. Nothing is sent to LinkedIn and
nothing from LinkedIn enters the master without you adding it. No Claude usage."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
from difflib import SequenceMatcher

from . import master_store as ms

LIMITS = {"headline": 220, "about": 2600, "position": 2000, "skill": 80}
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _h(text: str) -> str:
    return hashlib.sha1((text or "").encode()).hexdigest()[:12]


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", re.split(r",\s|\s\(", (text or "").lower())[0]).strip()


def _full(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _plain(text: str) -> str:
    return re.sub(r"\*\*", "", text or "").strip()


def _fit(parts: list[str], limit: int, sep: str) -> tuple[str, int]:
    """Joins whole parts until the limit; returns (text, parts used)."""
    out, used = "", 0
    for p in parts:
        cand = (out + sep + p) if out else p
        if len(cand) > limit:
            break
        out, used = cand, used + 1
    return out, used


def profile(md: str, family: dict | None, summary_text: str | None) -> dict:
    """Copy-ready LinkedIn sections from the master. Each item has an id and a hash so the page can tell what is new
    or changed since you last copied it."""
    items = []
    head = (family or {}).get("headline") or (ms.labeled(md, "headlines")[0]["text"] if ms.labeled(md, "headlines") else "")
    items.append({"id": "headline", "section": "Headline", "title": "Headline", "text": head[:LIMITS["headline"]],
                  "limit": LIMITS["headline"], "over": len(head) > LIMITS["headline"]})
    summ = summary_text or (ms.summaries(md)[0]["text"] if ms.summaries(md) else "")
    cats = [s["name"] for s in ms.skills(md)]
    about = summ + (("\n\nCore areas: " + ", ".join(cats) + ".") if cats else "")
    if len(about) > LIMITS["about"]:
        about = summ[:LIMITS["about"]]
    items.append({"id": "about", "section": "About", "title": "About", "text": about, "limit": LIMITS["about"]})
    for e in ms.experience(md)["employers"]:
        company, _, place = e["header"].lstrip("# ").partition("·")
        for r in e["roles"]:
            title, _, rest = _plain(r["header"]).partition("·")
            dates = re.search(r"(\d{2}/\d{4})\s+to\s+(\d{2}/\d{4}|Present)", rest)
            bullets = [l["t"].strip() for l in r["lines"] if l["k"] == "b" and l["t"].strip()]
            text, used = _fit(["• " + b for b in bullets], LIMITS["position"], "\n")
            items.append({"id": "pos:" + _key(company) + ":" + _key(title), "section": "Experience", "title": title.strip(),
                          "company": company.strip(), "location": place.strip(), "start": dates.group(1) if dates else "",
                          "end": dates.group(2) if dates else "", "text": text, "limit": LIMITS["position"],
                          "note": f"{used} of {len(bullets)} bullets fit LinkedIn's {LIMITS['position']:,} characters" if used < len(bullets) else ""})
    skills = [i for s in ms.skills(md) for i in s["items"] if len(i) <= LIMITS["skill"]]
    items.append({"id": "skills", "section": "Skills", "title": f"Skills ({len(skills)})", "text": "\n".join(skills),
                  "list": skills, "note": "LinkedIn shows up to 100 skills; add the ones that matter most first." if len(skills) > 100 else ""})
    for c in ms.active_certs(md):
        if c.get("kind") == "course":                    # LinkedIn has a separate Courses section (name and number)
            items.append({"id": "course:" + _key(c["name"]), "section": "Courses", "title": c["name"],
                          "issuer": c["issuer"], "date": c["date"], "text": c["name"]})
        else:
            items.append({"id": "cert:" + _key(c["name"]), "section": "Licenses & certifications", "title": c["name"],
                          "issuer": c["issuer"], "date": c["date"], "text": c["name"]})
    order = ["Headline", "About", "Experience", "Skills", "Licenses & certifications", "Courses"]
    items.sort(key=lambda it: order.index(it["section"]))          # stable: keeps the master's order inside a section
    for it in items:
        it["hash"] = _h(it["text"] + it.get("issuer", "") + it.get("date", "") + it.get("start", "") + it.get("end", ""))
    return {"items": items}


# ---------- LinkedIn data download ----------
def _rows(text: str) -> list[dict]:
    """CSV rows with lower case keys. LinkedIn exports sometimes start with note lines before the header."""
    lines = text.lstrip("﻿").splitlines()
    start = next((i for i, l in enumerate(lines) if "," in l and not l.lower().startswith("notes")), 0)
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(io.StringIO("\n".join(lines[start:])))]


def parse_export(data: bytes, filename: str = "") -> dict:
    """The parts of a LinkedIn data download the agent compares: headline, about, positions, skills, certifications
    and courses.
    Address, birth date and everything else in the download are ignored."""
    files: dict[str, str] = {}
    if filename.lower().endswith(".zip") or data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for n in z.namelist():
                base = n.rsplit("/", 1)[-1].lower()
                if base in ("profile.csv", "positions.csv", "skills.csv", "certifications.csv", "courses.csv"):
                    files[base] = z.read(n).decode("utf-8", "replace")
    else:
        files[filename.rsplit("/", 1)[-1].lower()] = data.decode("utf-8", "replace")
    if not files:
        raise ValueError("No Profile, Positions, Skills, Certifications or Courses file found. Upload the zip LinkedIn emails you.")
    prof = (_rows(files["profile.csv"]) or [{}])[0] if "profile.csv" in files else {}
    return {"headline": prof.get("headline", ""), "summary": prof.get("summary", ""),
            "positions": [{"company": r.get("company name", ""), "title": r.get("title", ""), "start": r.get("started on", ""),
                           "end": r.get("finished on", "")} for r in _rows(files.get("positions.csv", ""))],
            "skills": [r.get("name", "") for r in _rows(files.get("skills.csv", "")) if r.get("name")],
            "certifications": [{"name": r.get("name", ""), "issuer": r.get("authority", ""), "date": r.get("started on", "")}
                               for r in _rows(files.get("certifications.csv", "")) if r.get("name")],
            "courses": [{"name": r.get("name", ""), "number": r.get("number", "")}
                        for r in _rows(files.get("courses.csv", "")) if r.get("name")],
            "found": sorted(files)}


def _ym(text: str) -> tuple[int, int] | None:
    """(year, month) from "05/2020", "May 2020" or "2020"."""
    t = (text or "").strip().lower()
    m = re.match(r"(\d{1,2})/(\d{4})", t)
    if m:
        return int(m.group(2)), int(m.group(1))
    m = re.match(r"([a-z]{3})[a-z]*\.?\s+(\d{4})", t)
    if m and m.group(1) in MONTHS:
        return int(m.group(2)), MONTHS[m.group(1)]
    m = re.search(r"(\d{4})", t)
    return (int(m.group(1)), 0) if m else None


def drift(export: dict, md: str, headline: str) -> dict:
    """What differs between LinkedIn and the master, in both directions."""
    certs_all = ms.certs(md)
    keys_all = {_key(c["name"]) for c in certs_all}
    kind_of = {_key(c["name"]): c.get("kind", "certification") for c in certs_all}
    li_cert_keys = {_key(c["name"]) for c in export.get("certifications", [])}
    li_course_keys = {_key(c["name"]) for c in export.get("courses", [])}
    active = ms.active_certs(md)
    type_differs = [{"name": c["name"], "linkedin": "certification", "master": "course"}
                    for c in export.get("certifications", []) if kind_of.get(_key(c["name"])) == "course"] + \
                   [{"name": c["name"], "linkedin": "course", "master": "certification"}
                    for c in export.get("courses", []) if kind_of.get(_key(c["name"])) == "certification"]
    master_text = (md or "").lower()
    skill_items = [i for s in ms.skills(md) for i in s["items"]]
    li_sk = {s.lower() for s in export.get("skills", [])}
    roles = []
    for e in ms.experience(md)["employers"]:
        company = e["header"].lstrip("# ").split("·")[0].strip()
        for r in e["roles"]:
            title, _, rest = _plain(r["header"]).partition("·")
            d = re.search(r"(\d{2}/\d{4})\s+to\s+(\d{2}/\d{4}|Present)", rest)
            roles.append({"company": company, "title": title.strip(), "start": d.group(1) if d else "", "end": d.group(2) if d else ""})
    positions, matched = [], set()
    for p in export.get("positions", []):
        best, score = None, 0.0
        for r in roles:
            s = SequenceMatcher(None, _key(p["title"]), _key(r["title"])).ratio() + \
                (0.5 if _key(r["company"]).split()[:1] == _key(p["company"]).split()[:1] else 0)
            if s > score:
                best, score = r, s
        if not best or score < 0.9:
            positions.append({"linkedin": p, "master": None, "issue": "On LinkedIn, not in your master"})
            continue
        matched.add(best["title"])
        issues = []
        if _key(p["title"]) != _key(best["title"]):
            issues.append("title differs")
        if _ym(p["start"]) and _ym(best["start"]) and _ym(p["start"]) != _ym(best["start"]):
            issues.append("start date differs")
        end_li, end_m = p["end"], best["end"]
        if (not end_li) != (end_m.lower() == "present") or (_ym(end_li) and _ym(end_m) and _ym(end_li) != _ym(end_m)):
            issues.append("end date differs")
        if issues:
            positions.append({"linkedin": p, "master": best, "issue": ", ".join(issues).capitalize()})
    return {
        "headline": {"linkedin": export.get("headline", ""), "master": headline,
                     "same": _full(export.get("headline", "")) == _full(headline)},
        "certs_missing_in_master": [c for c in export.get("certifications", []) if _key(c["name"]) not in keys_all],
        "certs_missing_on_linkedin": [c for c in active if c.get("kind") != "course"
                                      and _key(c["name"]) not in li_cert_keys | li_course_keys],
        "courses_missing_in_master": [c for c in export.get("courses", []) if _key(c["name"]) not in keys_all],
        "courses_missing_on_linkedin": [c for c in active if c.get("kind") == "course"
                                        and _key(c["name"]) not in li_cert_keys | li_course_keys],
        "type_differs": type_differs,
        "skills_missing_in_master": [s for s in export.get("skills", []) if s.lower() not in master_text],
        "skills_missing_on_linkedin": [s for s in skill_items if s.lower() not in li_sk][:30],
        "skills_missing_on_linkedin_count": sum(1 for s in skill_items if s.lower() not in li_sk),
        "positions": positions,
        "roles_missing_on_linkedin": [r for r in roles if r["title"] not in matched],
    }
