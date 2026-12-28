"""Tailored resume compared with the master resume, line by line, for review in suggestion mode.

The master resume is a bank (headline options, a summary bank, every bullet per employer, a skills index), so each
tailored line is matched with its closest master line: bullets within the same employer, the headline with the
headline options, the summary with the summary bank. Only what changed is shown. Rejecting a change restores the
master wording (or removes a line the master does not have). A "verify" marker sits on every line the accuracy check
flagged and every line with a figure that is not literally in the master; markers must be cleared before approval.
Nothing here calls Claude."""
from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher

SAME, REWORDED = 0.93, 0.45
DATE = re.compile(r"\b\d{1,2}/\d{4}\b|\b(?:19|20)\d{2}\b")
FIG = re.compile(r"\$?\d[\d,.]*\s?(?:%|\+|[KMB]\+?)?")


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*`]", "", t or "")).strip().lower()


def _id(kind: str, text: str) -> str:
    return hashlib.sha1(f"{kind}|{_norm(text)}".encode()).hexdigest()[:12]


def _words(t: str) -> list[str]:
    return re.findall(r"\w+|[^\w\s]", (t or "").lower())


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _words(a), _words(b), autojunk=False).ratio()


def word_diff(old: str, new: str) -> list[list[str]]:
    """[[op, text], ...] with op eq, del or ins, word by word, like suggestion mode."""
    a, b = re.findall(r"\s+|[^\s]+", old or ""), re.findall(r"\s+|[^\s]+", new or "")
    out: list[list[str]] = []
    for op, i1, i2, j1, j2 in SequenceMatcher(None, [x.lower() for x in a], [x.lower() for x in b], autojunk=False).get_opcodes():
        if op == "equal":
            out.append(["eq", "".join(b[j1:j2])])
        else:
            if i2 > i1 and "".join(a[i1:i2]).strip():
                out.append(["del", "".join(a[i1:i2])])
            if j2 > j1 and "".join(b[j1:j2]).strip():
                out.append(["ins", "".join(b[j1:j2])])
            elif j2 > j1:
                out.append(["eq", "".join(b[j1:j2])])
    return out


# ---------- master resume ----------
def parse_master(master: str) -> dict:
    """headlines, summaries, bullets by employer (lower case company name), skill items and the full text."""
    out = {"headlines": [], "summaries": [], "bullets": {}, "skills": set(), "text": master or "", "lines": set(),
           "exp_lines": []}
    sec, company = "", ""
    for raw in (master or "").splitlines():
        line = raw.strip()
        if line.startswith("## "):
            sec, company = line[3:].lower(), ""
            continue
        if line.startswith("### "):
            company = _company(line)
            continue
        if not line or line.startswith("<!--"):
            continue
        out["lines"].add(_norm(line))
        if sec.startswith("headline") and line.startswith("- "):
            out["headlines"].append(line[2:].split(": ", 1)[-1].strip())
        elif sec.startswith("summary") and not line.startswith("- "):
            out["summaries"].append(re.sub(r"^\*\*[^*]+\*\*\s*", "", line).strip())
        elif sec.startswith("experience") and line.startswith("- "):
            out["bullets"].setdefault(company, []).append(line[2:].strip())
        elif sec.startswith("experience"):
            out["exp_lines"].append(line)
        elif sec.startswith(("skills", "ai and technical")):
            body = line.split(":**", 1)[-1] if ":**" in line else line.lstrip("- ")
            for item in re.split(r"\s+•\s+|;\s+", body):
                if item.strip():
                    out["skills"].add(_norm(item.strip(" .")))
    out["figures"] = {f.replace(" ", "").rstrip(".,") for f in FIG.findall(master or "") if re.search(r"\d", f)}
    return out


def _company(header: str) -> str:
    return _norm(header.lstrip("#").split("·")[0])


def _figures_missing(text: str, m: dict) -> list[str]:
    """Figures in a line that are not literally in the master (dates and years are not figures here)."""
    text = DATE.sub(" ", text)
    out = []
    for f in FIG.findall(text):
        f = f.replace(" ", "").rstrip(".,")
        if not re.search(r"\d", f) or (len(re.sub(r"\D", "", f)) == 1 and not re.search(r"[$%+KMB]", f)):
            continue                                  # single digits like "3 engagements" are too common to flag
        if f not in m["figures"] and f.lower() not in m["text"].lower():
            out.append(f)
    return out


def _guard_hits(line: str, findings: list[str]) -> list[str]:
    """Accuracy check findings that quote this line ('Unsupported: "<line start>" (why)')."""
    out, body = [], _norm(line.lstrip("- "))
    for f in findings or []:
        m = re.match(r'Unsupported: "(.+?)"\s*\((.*)\)\s*$', f)
        if m:
            quote = _norm(m.group(1).rstrip(".").lstrip("- "))
            if quote and (body.startswith(quote[:80]) or quote[:80] in body):
                out.append(m.group(2) or "Not supported by the master resume")
    return out


# ---------- tailored resume ----------
def _best(text: str, pool: list[str]) -> tuple[str | None, float]:
    best, score = None, 0.0
    for cand in pool:
        r = similarity(text, cand)
        if r > score:
            best, score = cand, r
    return best, score


def compare(md: str, master: str, findings: list[str] | None = None, state: dict | None = None) -> dict:
    """Sections of changes, counts, and the list of verify markers still open."""
    m = parse_master(master)
    state = state or {}
    accepted, verified = set(state.get("accepted", [])), set(state.get("verified", []))
    lines = (md or "").splitlines()
    sections: list[dict] = []
    cur = None
    sec, company, role = "", "", ""
    used: dict[str, set] = {}
    seen_head = False

    def new_section(title: str, key: str) -> dict:
        nonlocal cur
        cur = {"title": title, "key": key, "changes": [], "unchanged": 0, "unused": [], "company": company}
        sections.append(cur)
        return cur

    def add(kind: str, idx: int, text: str, master_text: str | None, ratio: float, *, part: str, can_reject: bool = True,
            item: str | None = None) -> None:
        cid = _id(part, item if item is not None else text)
        verify = [f'Figure "{f}" is not in your master resume' for f in _figures_missing(item or text, m)]
        verify += _guard_hits(text, findings or [])
        if kind == "same" and not verify:
            cur["unchanged"] += 1
            return
        cur["changes"].append({
            "id": cid, "kind": kind, "line": idx, "part": part, "text": item if item is not None else text,
            "master": master_text, "ratio": round(ratio, 2),
            "diff": word_diff(master_text, text) if master_text and kind == "reworded" else None,
            "verify": verify, "verified": cid in verified, "accepted": cid in accepted, "can_reject": can_reject,
            "reject_label": ("Restore master wording" if master_text and kind == "reworded" else
                             "Remove this skill" if part == "skill" else "Remove this line")})

    def _header(s: str, i: int) -> None:
        """Role, date and client lines: compared for information, never restored (the master has notes on them)."""
        best, r = _best(s, m["exp_lines"])
        kind = "same" if r >= 0.8 or _norm(s) in m["lines"] else "reworded" if r >= REWORDED else "new"
        add(kind, i, s, best if kind == "reworded" else None, r, part="header", can_reject=False)

    for i, raw in enumerate(lines):
        line = raw.rstrip()
        s = line.strip()
        if s.startswith("# "):
            continue
        if not seen_head and s and not s.startswith("#"):
            seen_head = True                                     # line 2: the headline
            new_section("Headline", "headline")
            best, r = _best(s, m["headlines"])
            add("same" if r >= SAME else "reworded" if r >= REWORDED else "new", i, s, best, r, part="headline")
            continue
        if s.startswith("## "):
            sec = s[3:].lower()
            title = {"summary": "Summary", "skills": "Skills"}.get(sec.split()[0], None)
            if title:
                new_section(title, sec.split()[0])
            else:
                cur = None
            continue
        if s.startswith("### "):
            company, role, cur = _company(s), "", None
            continue
        if not s or cur is None and not sec.startswith("experience"):
            continue
        if sec.startswith("summary"):
            best, r = _best(s, m["summaries"])
            add("same" if r >= SAME else "reworded" if r >= REWORDED else "new", i, s, best, r, part="summary")
        elif sec.startswith("experience"):
            if s.startswith("**"):
                role = re.sub(r"\*", "", s.split("·")[0]).strip()
                new_section(f"{role} · {company.title() if company else ''}".strip(" ·"), f"role:{company}:{role}")
                cur["company"] = company
                _header(s, i)
                continue
            if cur is None:
                new_section(company.title() or "Experience", f"co:{company}")
                cur["company"] = company
            if s.startswith("- "):
                pool = m["bullets"].get(company) or [b for bs in m["bullets"].values() for b in bs]
                body = s[2:].strip()
                best, r = _best(body, pool)
                if best and r >= REWORDED:
                    used.setdefault(company, set()).add(best)
                add("same" if r >= SAME else "reworded" if r >= REWORDED else "new", i, body, best if r >= REWORDED else None,
                    r, part="bullet")
            else:
                _header(s, i)                                            # Client: line or other text
        elif sec.startswith("skills"):
            body = s.split(":**", 1)[-1] if ":**" in s else s
            for item in [x.strip(" .") for x in re.split(r"\s+•\s+", body) if x.strip()]:
                n = _norm(item)
                known = n in m["skills"] or n in m["text"].lower()
                add("same" if known else "new", i, s, None, 0.0, part="skill", item=item)

    # master bullets for each employer in the resume that the resume does not use
    for sec_ in sections:
        co = sec_.get("company")
        if sec_["key"].startswith("role:") and co in m["bullets"]:
            first = next(x for x in sections if x.get("company") == co and x["key"].startswith("role:"))
            if first is sec_:
                sec_["unused"] = [{"id": _id("unused", b), "text": b} for b in m["bullets"][co] if b not in used.get(co, set())]
    changes = [c for x in sections for c in x["changes"]]
    open_verify = [c for c in changes if c["verify"] and not c["verified"]]
    return {"sections": [x for x in sections if x["changes"] or x["unused"] or x["unchanged"]],
            "counts": {"changes": sum(1 for c in changes if c["kind"] != "same"),
                       "to_review": sum(1 for c in changes if c["kind"] != "same" and not c["accepted"]),
                       "verify": len(open_verify), "unchanged": sum(x["unchanged"] for x in sections)}}


def find(result: dict, cid: str) -> dict | None:
    return next((c for s in result["sections"] for c in s["changes"] if c["id"] == cid), None)


def find_unused(result: dict, uid: str) -> tuple[dict | None, dict | None]:
    for s in result["sections"]:
        for u in s["unused"]:
            if u["id"] == uid:
                return s, u
    return None, None


def apply(md: str, master: str, action: str, cid: str, text: str | None = None) -> str:
    """New markdown after reject (restore master wording, or remove), edit (replace the line text) or add_back (an
    unused master bullet appended to that employer's first role)."""
    res = compare(md, master)
    lines = md.splitlines()
    if action == "add_back":
        sec, u = find_unused(res, cid)
        if not u:
            raise KeyError(cid)
        idx = _role_end(lines, sec)
        lines.insert(idx, f"- {u['text']}")
        return "\n".join(lines) + ("\n" if md.endswith("\n") else "")
    c = find(res, cid)
    if not c:
        raise KeyError(cid)
    i, raw = c["line"], lines[c["line"]]
    prefix = "- " if raw.lstrip().startswith("- ") else ""
    if action == "reject":
        if not c["can_reject"]:
            raise ValueError("This line has no master version to restore")
        if c["part"] == "skill":
            lines[i] = _drop_item(raw, c["text"])
        elif c["master"] and c["kind"] == "reworded":
            lines[i] = prefix + c["master"]
        else:
            lines[i] = None
    elif action == "edit":
        new = (text or "").strip()
        if c["part"] == "skill":
            lines[i] = raw.replace(c["text"], new) if new else _drop_item(raw, c["text"])
        else:
            lines[i] = (prefix + new.lstrip("- ")) if new else None
    else:
        raise ValueError(action)
    out = "\n".join(x for x in lines if x is not None)
    return out + ("\n" if md.endswith("\n") else "")


def _drop_item(line: str, item: str) -> str | None:
    head, _, body = line.partition(":**")
    items = [x for x in re.split(r"\s+•\s+", body if _ else line) if x.strip() and x.strip(" .") != item]
    if not items:
        return None
    joined = " • ".join(x.strip() for x in items)
    return f"{head}:** {joined}" if _ else joined


def _role_end(lines: list[str], sec: dict) -> int:
    """Index just after the last bullet of the role block a section stands for."""
    role = sec["key"].split(":", 2)[-1]
    start = next((i for i, l in enumerate(lines) if l.strip().startswith("**") and role in re.sub(r"\*", "", l)), 0)
    end = start + 1
    for j in range(start + 1, len(lines)):
        s = lines[j].strip()
        if s.startswith(("## ", "### ")) or (s.startswith("**") and j > start):
            break
        if s.startswith("- "):
            end = j + 1
    return end
