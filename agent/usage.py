"""Token usage report from data/llm_usage.jsonl (one line per Claude call, written by llm.py).

On Claude Pro you pay the plan, not per token; what the agent spends is your usage allowance. The report shows
tokens by task and model, plus the API equivalent cost Claude Code reports (what the same calls would cost on
the pay as you go API), which is the clearest way to compare runs and to see what a setting change saves."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ORDER = ["profile", "recruiter", "ats_keywords", "write", "revise", "repair", "guard", "other"]


def load(path: Path, days: int) -> list[dict]:
    if not path.exists():
        return []
    since = datetime.now() - timedelta(days=days)
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if datetime.fromisoformat(e["ts"]) >= since:
            out.append(e)
    return out


def report(path: Path, days: int = 7) -> str:
    rows = load(path, days)
    if not rows:
        return (f"No Claude calls recorded in the last {days} days. Usage is recorded from this version on; "
                "run discover or draft, then try again.")
    agg: dict[tuple, dict] = defaultdict(lambda: defaultdict(float))
    for e in rows:
        a = agg[(e.get("task", "other"), e.get("model", "?"))]
        a["calls"] += 1
        a["fail"] += 0 if e.get("ok", True) else 1
        a["in"] += e.get("input_tokens", 0) + e.get("cache_write_tokens", 0)
        a["cached"] += e.get("cache_read_tokens", 0)
        a["out"] += e.get("output_tokens", 0)
        a["usd"] += e.get("api_equivalent_usd", 0) or 0
        a["sec"] += e.get("seconds", 0)
    lines = [f"Claude usage, last {days} days ({len(rows)} calls)", "",
             f"{'task':<13}{'model':<8}{'calls':>6}{'input':>10}{'cached':>10}{'output':>9}{'avg s':>7}{'API $':>9}"]
    tot = defaultdict(float)
    for (task, model), a in sorted(agg.items(), key=lambda kv: (ORDER.index(kv[0][0]) if kv[0][0] in ORDER else 99, kv[0][1])):
        lines.append(f"{task:<13}{model:<8}{int(a['calls']):>6}{int(a['in']):>10,}{int(a['cached']):>10,}"
                     f"{int(a['out']):>9,}{a['sec'] / a['calls']:>7.0f}{a['usd']:>9.2f}")
        for k in ("calls", "in", "cached", "out", "usd", "fail"):
            tot[k] += a[k]
    lines.append(f"{'total':<21}{int(tot['calls']):>6}{int(tot['in']):>10,}{int(tot['cached']):>10,}"
                 f"{int(tot['out']):>9,}{'':>7}{tot['usd']:>9.2f}")
    by_day: dict[str, float] = defaultdict(float)
    for e in rows:
        by_day[e["ts"][:10]] += (e.get("input_tokens", 0) + e.get("cache_write_tokens", 0) + e.get("output_tokens", 0))
    lines += ["", "Tokens by day (input + output, cached reads excluded):"]
    lines += [f"  {d}  {int(v):>10,}" for d, v in sorted(by_day.items())]
    if tot["fail"]:
        lines += ["", f"{int(tot['fail'])} calls failed (timeouts or usage limit)."]
    lines += ["", "input = new prompt tokens; cached = repeated prompt tokens read from cache (much cheaper);",
              "API $ = what the same calls would cost on the pay as you go API. On Claude Pro you pay the plan;",
              "these numbers show how much of your allowance each step uses."]
    return "\n".join(lines)


# ---------- data for the /usage page ----------

PROCESSES = [("discover", "Discover", "Monday morning: recruiter review of the top roles"),
             ("draft", "Draft", "Monday midday: tailored resumes, ATS loop and accuracy checks"),
             ("setup", "Setup", "Skills index and profile card, rebuilt when the master changes")]
ACTIVITY = {"recruiter": "Recruiter review and ATS keywords", "ats_keywords": "ATS keywords (fallback)",
            "write": "Write first draft", "revise": "ATS revision rounds", "repair": "Accuracy repair",
            "guard": "Accuracy guard", "profile": "Skills index and profile card", "other": "Other"}
TASK_STAGE = {"recruiter": "discover", "profile": "setup"}


def _stage(e: dict) -> str:
    return e.get("stage") or TASK_STAGE.get(e.get("task", ""), "draft")


def _blank() -> dict:
    return {"calls": 0, "fail": 0, "input": 0, "cached": 0, "output": 0, "usd": 0.0, "seconds": 0.0}


def _add(a: dict, e: dict) -> None:
    a["calls"] += 1
    a["fail"] += 0 if e.get("ok", True) else 1
    a["input"] += e.get("input_tokens", 0) + e.get("cache_write_tokens", 0)
    a["cached"] += e.get("cache_read_tokens", 0)
    a["output"] += e.get("output_tokens", 0)
    a["usd"] += e.get("api_equivalent_usd", 0) or 0
    a["seconds"] += e.get("seconds", 0) or 0


def summarize(path: Path, days: int | None) -> dict:
    rows = load(path, days if days else 36500)
    total = _blank()
    procs: dict[str, dict] = {}
    roles: dict[tuple, dict] = {}
    runs: dict[tuple, dict] = {}
    daily: dict[str, dict] = defaultdict(lambda: defaultdict(int))
    for e in rows:
        st = _stage(e)
        _add(total, e)
        pr = procs.setdefault(st, {"total": _blank(), "acts": {}})
        _add(pr["total"], e)
        key = (e.get("task", "other"), e.get("model", "?"))
        _add(pr["acts"].setdefault(key, _blank()), e)
        if e.get("role"):
            r = roles.setdefault((st, e["role"]), {**_blank(), "tasks": defaultdict(int)})
            _add(r, e)
            r["tasks"][e.get("task", "other")] += 1
        rk = (e.get("run_id"), st)
        rr = runs.setdefault(rk, {**_blank(), "first": e["ts"], "last": e["ts"]})
        _add(rr, e)
        rr["first"], rr["last"] = min(rr["first"], e["ts"]), max(rr["last"], e["ts"])
        daily[e["ts"][:10]][st] += e.get("input_tokens", 0) + e.get("cache_write_tokens", 0) + e.get("output_tokens", 0)
    processes = []
    for code, name, blurb in PROCESSES + [(k, k.title(), "") for k in procs if k not in {p[0] for p in PROCESSES}]:
        if code not in procs:
            continue
        pr = procs[code]
        acts = [{"label": ACTIVITY.get(t, t), "task": t, "model": m, **a,
                 "share": (a["usd"] / pr["total"]["usd"] * 100) if pr["total"]["usd"] else 0}
                for (t, m), a in sorted(pr["acts"].items(), key=lambda kv: -kv[1]["usd"])]
        processes.append({"code": code, "name": name, "blurb": blurb, "total": pr["total"], "acts": acts,
                          "share": (pr["total"]["usd"] / total["usd"] * 100) if total["usd"] else 0})
    per_role = sorted(({"stage": st, "role": role, **a, "tasks": dict(a["tasks"])} for (st, role), a in roles.items()
                       if st == "draft"), key=lambda r: -r["usd"])
    run_rows = sorted(({"run_id": rid, "stage": st, **a} for (rid, st), a in runs.items()),
                      key=lambda r: r["first"], reverse=True)
    peak = max((sum(v.values()) for v in daily.values()), default=0)
    days_rows = [{"day": d, "by": dict(v), "total": sum(v.values()), "pct": (sum(v.values()) / peak * 100) if peak else 0}
                 for d, v in sorted(daily.items(), reverse=True)]
    seen = total["input"] + total["cached"]
    return {"total": total, "processes": processes, "roles": per_role, "runs": run_rows, "days": days_rows,
            "cached_share": (total["cached"] / seen * 100) if seen else 0, "count": len(rows),
            "avg_role_usd": (sum(r["usd"] for r in per_role) / len(per_role)) if per_role else 0}
