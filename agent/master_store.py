"""The master resume, edited section by section from the Settings pages.

The file stays Markdown (the agent's prompts read it as is, and you can still edit it by hand). A screen changes only
the body of its own "## " section; every other byte of the file is kept. Each save copies the whole file to
resume/versions/ and records a version (number, time, note, a fingerprint per section) in the database, so drafts can
tell which master they came from and which sections changed since.

Sections a screen can edit: Certifications, Skills, Education, Languages, Key figures, Known gaps."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

# section key -> how its "## " heading starts (lower case)
SECTIONS = {"certifications": "certifications", "skills": "skills", "education": "education", "languages": "languages",
            "figures": "key figures", "gaps": "known gaps", "headlines": "headline options", "summaries": "summary bank",
            "experience": "experience", "contact": "contact", "rules": "agent rules", "positioning": "positioning",
            "builds": "ai and technical builds", "honors": "honors"}
LABELS = {"certifications": "Certifications", "skills": "Skills", "education": "Education", "languages": "Languages",
          "figures": "Key figures", "gaps": "Known gaps"}
# Sections that never reach a resume (gap analysis only): a change there leaves drafts current.
NOT_ON_RESUMES = {"known gaps"}
# Sections a quick update can patch into existing resumes without Claude.
QUICK = {"certifications"}
STATUS_PREFIX = {"in_progress": "In progress, list only once earned: ", "lapsed": "Lapsed, do not list as active: "}
COURSE_PREFIX = "Course: "                    # a course you completed, as opposed to a certification you earned
KINDS = ("certification", "course")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fingerprint(text: str) -> str:
    return hashlib.sha1((text or "").encode()).hexdigest()[:16]


# ---------- sections ----------
def split(md: str) -> list[dict]:
    """[{"heading": "## Title" or "" for the preamble, "title": lower case title, "body": [lines]}], in file order."""
    blocks = [{"heading": "", "title": "", "body": []}]
    for line in (md or "").split("\n"):
        if line.startswith("## "):
            blocks.append({"heading": line, "title": line[3:].strip().lower(), "body": []})
        else:
            blocks[-1]["body"].append(line)
    return blocks


def join(blocks: list[dict]) -> str:
    out = []
    for b in blocks:
        if b["heading"]:
            out.append(b["heading"])
        out.extend(b["body"])
    return "\n".join(out)


def find(blocks: list[dict], key: str) -> dict | None:
    start = SECTIONS[key]
    return next((b for b in blocks if b["title"].startswith(start)), None)


def section_hashes(md: str) -> dict:
    """{section title: fingerprint of its body} for every "## " section. For certifications only the active ones
    count, since in progress and lapsed ones never reach a resume."""
    out = {}
    for b in split(md):
        if not b["heading"]:
            continue
        body = b["body"]
        if b["title"].startswith(SECTIONS["certifications"]):
            body = sorted(cert_text({**c, "raw": ""}) for c in (parse_cert(t) for t in _items(body)[1]) if c["status"] == "active")
        out[b["title"]] = fingerprint("\n".join(body).strip())
    return out


def _items(body: list[str]) -> tuple[list[str], list[str], list[str]]:
    """(lines before the first bullet, bullet texts, lines after the last bullet), so notes around a list survive."""
    idx = [i for i, l in enumerate(body) if l.startswith("- ")]
    if not idx:
        return body, [], []
    return body[:idx[0]], [body[i][2:] for i in idx], body[idx[-1] + 1:]


# ---------- certifications ----------
DATE = re.compile(r"\s*\((?:earned\s+)?((?:[A-Z][a-z]{2,8}\.?\s+)?\d{4})\)\s*$")


def parse_cert(text: str) -> dict:
    status, body = "active", text
    for st, prefix in STATUS_PREFIX.items():
        if text.lower().startswith(prefix.lower()):
            status, body = st, text[len(prefix):]
    kind = "certification"
    if body.lower().startswith(COURSE_PREFIX.lower()):
        kind, body = "course", body[len(COURSE_PREFIX):]
    m = DATE.search(body)
    date = m.group(1) if m else ""
    core = body[:m.start()] if m else body
    name, issuer = core, ""
    if status == "active":
        depth, cut = 0, -1
        for i, ch in enumerate(core):                 # the last ", " outside parentheses separates the issuer
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and core[i:i + 2] == ", ":
                cut = i
        if cut > 0:
            head, tail = core[:cut], core[cut + 2:]
            if not re.search(r"\d", tail) and len(tail) <= 40:
                name, issuer = head, tail
    return {"raw": text, "name": name.strip(), "issuer": issuer.strip(), "date": date, "status": status, "kind": kind}


def cert_text(c: dict) -> str:
    """The master line for a certification; an entry you did not change keeps its exact original text."""
    c = {**c, "kind": c.get("kind") if c.get("kind") in KINDS else "certification"}
    if c.get("raw") and parse_cert(c["raw"]) == {**{k: c.get(k, "") for k in ("name", "issuer", "date", "status", "kind")}, "raw": c["raw"]}:
        return c["raw"]
    core = (COURSE_PREFIX if c["kind"] == "course" else "") + c["name"].strip() + (f", {c['issuer'].strip()}" if c.get("issuer", "").strip() else "")
    if c.get("date", "").strip():
        core += f" ({c['date'].strip()})"
    return STATUS_PREFIX.get(c.get("status", "active"), "") + core


def certs(md: str) -> list[dict]:
    b = find(split(md), "certifications")
    return [parse_cert(t) for t in _items(b["body"])[1]] if b else []


def active_certs(md: str) -> list[dict]:
    return [c for c in certs(md) if c["status"] == "active"]


# ---------- skills, education, languages, key figures, gaps ----------
SKILL = re.compile(r"^\*\*(.+?):\*\*\s*(.*)$")


def skills(md: str) -> list[dict]:
    b = find(split(md), "skills")
    out = []
    for line in (b["body"] if b else []):
        m = SKILL.match(line.strip())
        if m:
            out.append({"name": m.group(1).strip(), "items": [x.strip() for x in re.split(r"\s+•\s+", m.group(2)) if x.strip()]})
    return out


def figures(md: str) -> list[dict]:
    b = find(split(md), "figures")
    out = []
    for line in (b["body"] if b else []):
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        if len(cells) >= 2 and not set(cells[0]) <= set("-: ") and cells[0].lower() != "figure":
            out.append({"figure": cells[0], "what": cells[1]})
    return out


def bullets(md: str, key: str) -> list[str]:
    b = find(split(md), key)
    return _items(b["body"])[1] if b else []


def languages(md: str) -> list[str]:
    b = find(split(md), "languages")
    line = next((l for l in (b["body"] if b else []) if l.strip()), "")
    return [x.strip() for x in re.split(r"\s+•\s+", line) if x.strip()]


def read_section(md: str, key: str):
    return {"certifications": certs, "skills": skills, "figures": figures, "languages": languages}.get(
        key, lambda m: bullets(m, key))(md)


def write_section(md: str, key: str, data) -> str:
    """The whole master with only this section's body replaced by data (lines around a list are kept)."""
    blocks = split(md)
    b = find(blocks, key)
    if not b:
        raise KeyError(f"No {LABELS.get(key, key)} section in the master resume")
    body = b["body"]
    if key == "skills":
        rows = [f"**{s['name'].strip()}:** " + " • ".join(i.strip() for i in s["items"] if i.strip())
                for s in data if s.get("name", "").strip()]
        first = next((i for i, l in enumerate(body) if SKILL.match(l.strip())), len(body))
        last = max((i for i, l in enumerate(body) if SKILL.match(l.strip())), default=first - 1)
        new = body[:first] + rows + body[last + 1:]
        if first == len(body):
            new = [""] + rows + [""]
    elif key == "figures":
        first = next((i for i, l in enumerate(body) if l.strip().startswith("|")), None)
        last = max((i for i, l in enumerate(body) if l.strip().startswith("|")), default=None)
        table = ["| Figure | What it measures |", "|---|---|"] + [f"| {f['figure'].strip()} | {f['what'].strip()} |"
                                                                  for f in data if f.get("figure", "").strip()]
        new = (body[:first] + table + body[last + 1:]) if first is not None else ([""] + table + [""])
    elif key == "languages":
        idx = next((i for i, l in enumerate(body) if l.strip()), None)
        line = " • ".join(x.strip() for x in data if x.strip())
        new = list(body)
        if idx is None:
            new = ["", line, ""]
        else:
            new[idx] = line
    else:
        texts = [cert_text(c) for c in data] if key == "certifications" else [t.strip() for t in data if t.strip()]
        before, _, after = _items(body)
        if not _items(body)[1]:
            before, after = (body if body and body[-1] == "" else body + [""]), [""]
            if before and before[-1].strip() == "":
                before = before[:-1] + [""]
        new = before + [f"- {t}" for t in texts] + after
    b["body"] = new
    return join(blocks)


# ---------- versions ----------
def versions_dir(master_path: Path) -> Path:
    return master_path.parent / "versions"


def record_version(db, master_path: Path, md: str, note: str, changed: list[str] | None = None) -> int:
    """Copies the file to resume/versions/ (when the folder is writable) and records the version. Returns its id."""
    ts = _now()
    fname = None
    try:
        d = versions_dir(master_path)
        d.mkdir(exist_ok=True)
        fname = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}.md"   # unique even within one second
        (d / fname).write_text(md, encoding="utf-8")
    except OSError:
        fname = None                      # the scheduled-run container mounts the folder read only
    with db.conn() as c:
        return c.execute("INSERT INTO master_version (ts, hash, sections, changed, note, file) VALUES (?,?,?,?,?,?)",
                         (ts, fingerprint(md), json.dumps(section_hashes(md)), json.dumps(changed or []), note, fname)).lastrowid


def latest(db):
    with db.conn() as c:
        return c.execute("SELECT * FROM master_version ORDER BY id DESC LIMIT 1").fetchone()


def version(db, vid: int):
    with db.conn() as c:
        return c.execute("SELECT * FROM master_version WHERE id=?", (vid,)).fetchone()


def all_versions(db) -> list:
    with db.conn() as c:
        return c.execute("SELECT * FROM master_version ORDER BY id DESC").fetchall()


def current_version(db, master_path: Path, md: str) -> int:
    """The version id of the master as it is now. The first call records it ("Imported"); a file edited outside the
    app since the last version is recorded as a new version."""
    last = latest(db)
    if last and last["hash"] == fingerprint(md):
        return last["id"]
    if not last:
        return record_version(db, master_path, md, "Imported: the master resume as it was when versions started")
    old = json.loads(last["sections"] or "{}")
    now = section_hashes(md)
    changed = sorted(t for t in set(old) | set(now) if old.get(t) != now.get(t))
    return record_version(db, master_path, md, "Edited outside the app", changed)


def save(db, master_path: Path, base_hash: str, new_md: str, note: str, changed: list[str]) -> int:
    """Writes the master (refusing when the file changed since you opened the page) and records the version."""
    cur = master_path.read_text(encoding="utf-8")
    if fingerprint(cur) != base_hash:
        raise RuntimeError("The master resume changed since you opened this page (another tab or a hand edit). Reload and try again.")
    current_version(db, master_path, cur)                    # make sure the version before this save is on record
    tmp = master_path.with_suffix(".md.saving")
    tmp.write_text(new_md, encoding="utf-8")
    tmp.replace(master_path)
    return record_version(db, master_path, new_md, note, changed)


def stale_sections(db, draft_version: int | None) -> list[str]:
    """Titles of master sections that changed since the version a draft was made from (only sections that reach a
    resume). A draft from before versions existed counts as made from the first recorded version."""
    last = latest(db)
    if not last:
        return []
    base = version(db, draft_version) if draft_version else None
    if base is None:
        with db.conn() as c:
            base = c.execute("SELECT * FROM master_version ORDER BY id LIMIT 1").fetchone()
    if base["id"] == last["id"]:
        return []
    a, b = json.loads(base["sections"] or "{}"), json.loads(last["sections"] or "{}")
    return sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t) and not any(t.startswith(x) for x in NOT_ON_RESUMES))


def is_quick(titles: list[str]) -> bool:
    return bool(titles) and all(any(t.startswith(SECTIONS[k]) for k in QUICK) for t in titles)


# ---------- quick update: certifications in an existing resume ----------
def _cert_key(c: dict) -> str:
    return re.sub(r"\s+", " ", re.split(r",\s|\s\(", c["name"])[0]).strip().lower()


def quick_update(resume_md: str, old_master: str | None, new_master: str) -> tuple[str, list[str]]:
    """Adds active certifications the resume does not list yet and removes ones no longer active.
    Returns (new markdown, notes). Only the resume's Certifications section changes."""
    lines = resume_md.split("\n")
    start = next((i for i, l in enumerate(lines) if l.startswith("## ") and l[3:].strip().lower().startswith("certification")), None)
    if start is None:
        return resume_md, ["This resume has no Certifications section; redraft it instead"]
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    section = "\n".join(lines[start + 1:end]).lower()
    notes = []
    now = active_certs(new_master)
    gone = [c for c in (active_certs(old_master) if old_master else []) if _cert_key(c) not in {_cert_key(x) for x in now}]
    body = lines[start + 1:end]
    for c in gone:                                            # no longer active: take it out
        k = _cert_key(c)
        for i, l in enumerate(body):
            if k in l.lower():
                parts = re.split(r"\s+·\s+", l[2:] if l.startswith("- ") else l)
                keep = [p for p in parts if k not in p.lower()]
                body[i] = (("- " if l.startswith("- ") else "") + " · ".join(keep)) if keep else None
                notes.append(f"removed {c['name']}")
        body = [l for l in body if l is not None]
    add = [c for c in now if _cert_key(c) not in section]
    if add:
        last = max((i for i, l in enumerate(body) if l.startswith("- ")), default=None)
        dated = bool(re.search(r"\((?:[A-Z][a-z]{2,8}\.?\s+)?\d{4}\)", section, re.I))   # match the resume's style
        new_lines = [f"- {COURSE_PREFIX if c.get('kind') == 'course' else ''}{c['name']}" + (f", {c['issuer']}" if c["issuer"] else "") + (f" ({c['date']})" if dated and c["date"] else "")
                     for c in add]
        if last is None:
            body = [""] + new_lines + [""] + [l for l in body if l.strip()]
        else:
            body = body[:last + 1] + new_lines + body[last + 1:]
        notes += [f"added {c['name']}" for c in add]
        if any(c.get("kind") == "course" for c in add) and "course" not in lines[start].lower():
            lines[start] = "## Certifications & Courses"
    return "\n".join(lines[:start + 1] + body + lines[end:]), notes


# ---------- headlines, summary bank, positioning (role families) ----------
LABELED = re.compile(r"^(.+?):\s(.*)$")
SUMMARY = re.compile(r"^\*\*(.+?)\.\*\*\s*(.*)$")


def labeled(md: str, key: str) -> list[dict]:
    """Headline options and positioning lines: "- Label: text"."""
    out = []
    for t in bullets(md, key):
        m = LABELED.match(t)
        out.append({"label": m.group(1).strip(), "text": m.group(2).strip()} if m else {"label": "", "text": t})
    return out


def summaries(md: str) -> list[dict]:
    b = find(split(md), "summaries")
    out = []
    for line in (b["body"] if b else []):
        m = SUMMARY.match(line.strip())
        if m:
            out.append({"label": m.group(1).strip(), "text": m.group(2).strip()})
    return out


def _write_labeled(body: list[str], data: list[dict]) -> list[str]:
    before, _, after = _items(body)
    rows = [f"- {d['label'].strip()}: {d['text'].strip()}" if d.get("label", "").strip() else f"- {d['text'].strip()}"
            for d in data if d.get("text", "").strip()]
    return before + rows + after


def _write_summaries(body: list[str], data: list[dict]) -> list[str]:
    idx = [i for i, l in enumerate(body) if SUMMARY.match(l.strip())]
    before = body[:idx[0]] if idx else [""]
    after = body[idx[-1] + 1:] if idx else [""]
    rows = []
    for d in data:
        if d.get("label", "").strip() and d.get("text", "").strip():
            rows += [f"**{d['label'].strip()}.** {d['text'].strip()}", ""]
    return before + rows[:-1] + after if rows else before + after


# ---------- experience: employers, roles and their lines ----------
def experience(md: str) -> list[dict]:
    """[{"header": "### Company · City", "pre": [lines], "roles": [{"header": "**Title** · dates", "lines":
    [{"k": "b" bullet | "t" text | "e" empty, "t": text}]}]}]"""
    b = find(split(md), "experience")
    emps, cur_e, cur_r = [], None, None
    lead = []
    for line in (b["body"] if b else []):
        if line.startswith("### "):
            cur_e, cur_r = {"header": line, "pre": [], "roles": []}, None
            emps.append(cur_e)
        elif cur_e is None:
            lead.append(line)
        elif line.startswith("**") and "**" in line[2:] and not line.startswith("- "):
            cur_r = {"header": line, "lines": []}
            cur_e["roles"].append(cur_r)
        elif cur_r is None:
            cur_e["pre"].append(line)
        else:
            cur_r["lines"].append({"k": "b", "t": line[2:]} if line.startswith("- ") else
                                  {"k": "e", "t": ""} if not line.strip() else {"k": "t", "t": line})
    return {"lead": lead, "employers": emps}


def _write_experience(data: dict) -> list[str]:
    out = list(data.get("lead") or [])
    for e in data.get("employers") or []:
        out.append(e["header"])
        out += e.get("pre") or []
        for r in e.get("roles") or []:
            out.append(r["header"])
            for l in r.get("lines") or []:
                if l["k"] == "b":
                    if l["t"].strip():
                        out.append("- " + l["t"].strip())
                elif l["k"] == "e":
                    out.append("")
                else:
                    out.append(l["t"])
    return out


_read_base, _write_base = read_section, write_section


def read_section(md: str, key: str):
    if key in ("headlines", "positioning"):
        return labeled(md, key)
    if key == "summaries":
        return summaries(md)
    if key == "experience":
        return experience(md)
    return _read_base(md, key)


def write_section(md: str, key: str, data) -> str:
    if key not in ("headlines", "positioning", "summaries", "experience"):
        return _write_base(md, key, data)
    blocks = split(md)
    b = find(blocks, key)
    if not b:
        raise KeyError(f"No {key} section in the master resume")
    b["body"] = (_write_labeled(b["body"], data) if key in ("headlines", "positioning") else
                 _write_summaries(b["body"], data) if key == "summaries" else _write_experience(data))
    return join(blocks)
