"""Deterministic ATS match score (0 to 100), repeatable run to run.

Weights: required skills 40, title 15, preferred skills 15, domain 15, certifications 10, years 5. A category the
job never mentions (no preferred section, no certifications, no years) is left out and the remaining weights are
scaled to 100. It is never awarded full marks: that used to add up to 30 free points and pushed every job to 72+.

Known gaps (skills.yaml "gaps", taken from the master resume's Known Gaps) that appear in the job's requirements
count as missing required skills, so a job that needs people management or ad tech no longer scores 100.

Discovery scores a job against the skills index (see profile.py), not the raw master resume: each JD term the
candidate has counts by recency and depth (current role 1.0, recent 0.8, older 0.5; exposure only x0.7), so a
skill last used ten years ago no longer counts the same as one used today."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import profile as profile_mod
from .text import parse_years

PREFERRED_HEAD = re.compile(r"\n\s*(?:-\s*)?(preferred|nice to have|bonus|desired|pluses|a plus)\b[^\n]*\n", re.I)


@dataclass
class AtsResult:
    score: float
    matched: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    parts: dict[str, float] = field(default_factory=dict)


def _norm(s: str) -> str:
    s = s.lower().replace("-", " ").replace("/", " / ")
    return re.sub(r"\s+", " ", s)


def _has(text: str, term: dict) -> bool:
    for w in [term["term"], *term.get("synonyms", [])]:
        w = _norm(w)
        if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text):
            return True
    return False


def split_required_preferred(jd: str) -> tuple[str, str]:
    m = PREFERRED_HEAD.search("\n" + jd)
    if not m:
        return jd, ""
    i = m.start() - 1
    return jd[: max(i, 0)], jd[max(i, 0):]


def title_alignment(title: str, targets: list[str]) -> float:
    t = set(re.findall(r"[a-z]+", title.lower()))
    best = 0.0
    for target in targets:
        words = set(target.split())
        best = max(best, len(t & words) / len(words))
    return best


def score(jd: str, title: str, resume: str, skills: dict, targets: list[str], years_have: int,
          index: dict | None = None) -> AtsResult:
    jd_n, cv_n = _norm(jd), _norm(resume)
    req_text, pref_text = split_required_preferred(jd_n)
    terms = skills["terms"]
    req = [t for t in terms if _has(req_text, t)]
    pref = [t for t in terms if _has(pref_text, t) and t not in req]
    dom = [t for t in terms if t.get("domain") and _has(jd_n, t)]
    certs = [c for c in skills["certifications"] if _has(jd_n, c)]
    # Known gaps named in the requirements (or anywhere, when the job has no preferred section).
    gaps = [g["term"] for g in skills.get("gaps", []) if _has(req_text, g)]

    def cover(items: list[dict]) -> tuple[float | None, list[str], list[str]]:
        if not items:
            return None, [], []
        if index is not None:
            w = {i["term"]: profile_mod.weight_for([i["term"], *i.get("synonyms", [])], index) for i in items}
            hit = [t for t, v in w.items() if v > 0]
            return sum(w.values()) / len(items), hit, [t for t, v in w.items() if v == 0]
        hit = [i["term"] for i in items if _has(cv_n, i)]
        miss = [i["term"] for i in items if i["term"] not in hit]
        return len(hit) / len(items), hit, miss

    r_cov, r_hit, r_miss = cover(req)
    if gaps:  # each known gap is a required skill the candidate does not have
        n = len(req) + len(gaps)
        r_cov = ((r_cov or 0.0) * len(req)) / n
        r_miss = r_miss + gaps
    p_cov, p_hit, p_miss = cover(pref)
    d_cov, d_hit, _ = cover(dom)
    if d_cov is None:
        d_cov = 0.0  # no shared domain terms means no domain fit (counted, not skipped)
    c_cov, c_hit, c_miss = cover(certs)
    years_req = parse_years(jd)
    y_cov = None if not years_req else (1.0 if years_have >= years_req else years_have / years_req)
    t_cov = title_alignment(title, targets)
    weights = {"required": 40, "title": 15, "preferred": 15, "domain": 15, "certifications": 10, "years": 5}
    covs = {"required": r_cov if r_cov is not None else 0.0, "title": t_cov, "preferred": p_cov, "domain": d_cov,
            "certifications": c_cov, "years": y_cov}
    present = {k: v for k, v in covs.items() if v is not None}
    scale = 100.0 / sum(weights[k] for k in present)
    parts = {k: weights[k] * v * scale for k, v in present.items()}
    total = round(sum(parts.values()), 1)
    return AtsResult(total, sorted(set(r_hit + p_hit + d_hit + c_hit)), sorted(set(r_miss + p_miss + c_miss)),
                     {k: round(v, 1) for k, v in parts.items()})
