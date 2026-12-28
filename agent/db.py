"""SQLite storage: postings, validation results, scores, drafts, decisions, runs."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS run (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  stage TEXT, started_at TEXT, finished_at TEXT, status TEXT,
  found INTEGER DEFAULT 0, passed INTEGER DEFAULT 0, note TEXT
);
CREATE TABLE IF NOT EXISTS posting (
  key TEXT PRIMARY KEY,
  run_id INTEGER, company TEXT, ats_type TEXT, ats_job_id TEXT, title TEXT, location TEXT,
  lane TEXT, apply_url TEXT, first_published TEXT, requisition_id TEXT,
  pay_min INTEGER, pay_max INTEGER, fingerprint TEXT, description TEXT,
  status TEXT,              -- passed | filtered | shortlisted
  failed_gate TEXT, reason TEXT, evidence TEXT, verified_at TEXT, verified_via TEXT,
  ats_score REAL, ats_detail TEXT, recruiter_score REAL, recruiter_detail TEXT, combined REAL,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS requisition_seen (
  company TEXT, requisition_id TEXT, ats_job_id TEXT, first_seen TEXT,
  PRIMARY KEY (company, requisition_id, ats_job_id)
);
CREATE TABLE IF NOT EXISTS posting_seen (
  key TEXT PRIMARY KEY, company TEXT, first_seen TEXT, baseline INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cache (
  key TEXT PRIMARY KEY, value TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS draft (
  key TEXT PRIMARY KEY, run_id INTEGER, markdown TEXT, highlights TEXT, gap TEXT,
  guard_status TEXT, guard_findings TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS decision (
  fingerprint TEXT PRIMARY KEY, key TEXT, decision TEXT, pdf INTEGER DEFAULT 0,
  pdf_path TEXT, pdf_status TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS job (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, key TEXT, fingerprint TEXT, status TEXT, error TEXT,
  md_hash TEXT, pdf_path TEXT, created_at TEXT, started_at TEXT, finished_at TEXT
);
CREATE INDEX IF NOT EXISTS job_key ON job(key, id);
CREATE TABLE IF NOT EXISTS master_version (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, hash TEXT, sections TEXT, changed TEXT, note TEXT, file TEXT
);
CREATE TABLE IF NOT EXISTS master_queue (
  term TEXT PRIMARY KEY, key TEXT, company TEXT, title TEXT, added_at TEXT
);
"""


def effective(draft: sqlite3.Row | None) -> tuple[str, str, list]:
    """(markdown, status, findings) that the page shows and the PDF uses: your edit when there is one."""
    if not draft:
        return "", "missing", []
    keys = draft.keys()
    if "edited_markdown" in keys and draft["edited_markdown"]:
        return draft["edited_markdown"], draft["edit_status"] or "clean", json.loads(draft["edit_findings"] or "[]")
    return draft["markdown"] or "", draft["guard_status"] or "missing", json.loads(draft["guard_findings"] or "[]")


def md_hash(md: str, highlights: str | None = "") -> str:
    """Fingerprint of the resume a PDF is built from, so an edit after the build marks the PDF outdated."""
    return hashlib.sha1(f"{md or ''}\n{highlights or ''}".encode()).hexdigest()[:16]


def pdf_ready(status: str) -> bool:
    return status in ("pass", "clean")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(draft)")}
            for col, typ in (("ats_score", "REAL"), ("ats_detail", "TEXT"), ("edited_markdown", "TEXT"),
                             ("edited_at", "TEXT"), ("edit_status", "TEXT"), ("edit_findings", "TEXT")):
                if col not in cols:  # databases created before the ATS loop existed
                    c.execute(f"ALTER TABLE draft ADD COLUMN {col} {typ}")
            pcols = {r[1] for r in c.execute("PRAGMA table_info(posting)")}
            for col in ("ats_keywords", "source", "pay_estimate", "work_mode"):
                if col not in pcols:
                    c.execute(f"ALTER TABLE posting ADD COLUMN {col} TEXT")
            dcols = {r[1] for r in c.execute("PRAGMA table_info(decision)")}
            for col in ("applied_at", "pdf_hash"):
                if col not in dcols:
                    c.execute(f"ALTER TABLE decision ADD COLUMN {col} TEXT")
            dcols2 = {r[1] for r in c.execute("PRAGMA table_info(draft)")}
            if "review" not in dcols2:
                c.execute("ALTER TABLE draft ADD COLUMN review TEXT")      # accepted and verified resume changes
            if "master_version" not in dcols2:
                c.execute("ALTER TABLE draft ADD COLUMN master_version INTEGER")   # the master version it came from
            if "applied_copy" not in {r[1] for r in c.execute("PRAGMA table_info(decision)")}:
                c.execute("ALTER TABLE decision ADD COLUMN applied_copy TEXT")   # frozen copy of what you sent
            if "serpapi" not in {r[1] for r in c.execute("PRAGMA table_info(run)")}:
                c.execute("ALTER TABLE run ADD COLUMN serpapi TEXT")   # what Google Jobs returned in this run

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # runs
    def start_run(self, stage: str) -> int:
        with self.conn() as c:
            cur = c.execute("INSERT INTO run(stage, started_at, status) VALUES (?,?,?)", (stage, now(), "running"))
            return int(cur.lastrowid)

    def finish_run(self, run_id: int, status: str, found: int = 0, passed: int = 0, note: str = "",
                   serpapi: dict | None = None) -> None:
        with self.conn() as c:
            c.execute("UPDATE run SET finished_at=?, status=?, found=?, passed=?, note=?, serpapi=? WHERE id=?",
                      (now(), status, found, passed, note, json.dumps(serpapi) if serpapi else None, run_id))

    def last_run(self, stage: str | None = None) -> sqlite3.Row | None:
        with self.conn() as c:
            if stage:
                return c.execute("SELECT * FROM run WHERE stage=? ORDER BY id DESC LIMIT 1", (stage,)).fetchone()
            return c.execute("SELECT * FROM run ORDER BY id DESC LIMIT 1").fetchone()

    # small key value cache: job detail pages, recruiter reviews
    def cache_get(self, key: str, max_age_days: float | None = None) -> Any:
        with self.conn() as c:
            row = c.execute("SELECT value, created_at FROM cache WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        if max_age_days is not None:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"])).total_seconds() / 86400
            if age > max_age_days:
                return None
        return json.loads(row["value"])

    def cache_put(self, key: str, value: Any) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO cache(key, value, created_at) VALUES (?,?,?)",
                      (key, json.dumps(value), now()))

    def company_stats(self, good_floor: float, run_id: int | None = None) -> dict[str, dict]:
        """Per company. All runs: roles stored (target titles), roles with a keyword fit check, good fits (keyword
        fit at or above good_floor) and roles shortlisted. The run_* columns count the same things for run_id only.
        Roles shortlisted before the keyword fit check existed count as shortlisted but not as checked."""
        fit = "CASE WHEN json_valid(ats_detail) THEN json_extract(ats_detail, '$.keyword_fit') END"
        rid = -1 if run_id is None else int(run_id)
        q = (f"SELECT company, COUNT(*) AS stored, SUM({fit} IS NOT NULL) AS checked, "
             f"SUM(COALESCE({fit}, -1) >= ?) AS good, SUM(status = 'shortlisted') AS shortlisted, "
             f"SUM(run_id = ?) AS run_stored, SUM(run_id = ? AND {fit} IS NOT NULL) AS run_checked, "
             f"SUM(run_id = ? AND COALESCE({fit}, -1) >= ?) AS run_good, "
             f"SUM(run_id = ? AND status = 'shortlisted') AS run_shortlisted, "
             f"MAX(CASE WHEN status = 'shortlisted' THEN created_at END) AS last_shortlisted "
             f"FROM posting GROUP BY company")
        with self.conn() as c:
            return {r["company"]: dict(r) for r in c.execute(q, (good_floor, rid, rid, rid, good_floor, rid))}

    # first sightings, used as the date for career sites that show no posting date
    def companies_seen(self) -> set[str]:
        with self.conn() as c:
            return {r[0] for r in c.execute("SELECT DISTINCT company FROM posting_seen")}

    def note_seen(self, key: str, company: str, baseline: bool) -> tuple[str, bool]:
        """Records the first sighting. baseline marks jobs found on the first crawl of a company: their real age
        is unknown, so they are never treated as new."""
        with self.conn() as c:
            c.execute("INSERT OR IGNORE INTO posting_seen(key, company, first_seen, baseline) VALUES (?,?,?,?)",
                      (key, company, now(), int(baseline)))
            row = c.execute("SELECT first_seen, baseline FROM posting_seen WHERE key=?", (key,)).fetchone()
            return row[0], bool(row[1])

    # postings
    def upsert_posting(self, row: dict[str, Any]) -> None:
        row = {**row, "created_at": row.get("created_at") or now()}
        cols = ",".join(row)
        qs = ",".join("?" for _ in row)
        upd = ",".join(f"{k}=excluded.{k}" for k in row if k != "key")
        with self.conn() as c:
            c.execute(f"INSERT INTO posting({cols}) VALUES ({qs}) ON CONFLICT(key) DO UPDATE SET {upd}",
                      tuple(json.dumps(v) if isinstance(v, (dict, list)) else v for v in row.values()))

    def update_posting(self, key: str, **fields: Any) -> None:
        sets = ",".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in fields.values()]
        with self.conn() as c:
            c.execute(f"UPDATE posting SET {sets} WHERE key=?", (*vals, key))

    def set_pay_estimate(self, key: str, estimate: dict) -> None:
        with self.conn() as c:
            c.execute("UPDATE posting SET pay_estimate=? WHERE key=?", (json.dumps(estimate), key))

    def postings(self, run_id: int, status: str | None = None) -> list[sqlite3.Row]:
        with self.conn() as c:
            if status:
                return c.execute("SELECT * FROM posting WHERE run_id=? AND status=? ORDER BY combined DESC",
                                 (run_id, status)).fetchall()
            return c.execute("SELECT * FROM posting WHERE run_id=?", (run_id,)).fetchall()

    def posting(self, key: str) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM posting WHERE key=?", (key,)).fetchone()

    # requisition history for evergreen detection
    def note_requisition(self, company: str, req: str, job_id: str) -> int:
        """Records this job ID under its requisition and returns how many job IDs the requisition has had."""
        with self.conn() as c:
            c.execute("INSERT OR IGNORE INTO requisition_seen VALUES (?,?,?,?)", (company, req, job_id, now()))
            return int(c.execute("SELECT COUNT(*) FROM requisition_seen WHERE company=? AND requisition_id=?",
                                 (company, req)).fetchone()[0])

    # drafts
    def save_draft(self, key: str, run_id: int, markdown: str, highlights: list, gap: dict,
                   guard_status: str, guard_findings: list, ats_score: float | None = None,
                   ats_detail: dict | None = None) -> None:
        with self.conn() as c:
            c.execute("INSERT OR REPLACE INTO draft (key, run_id, markdown, highlights, gap, guard_status, "
                      "guard_findings, created_at, ats_score, ats_detail) VALUES (?,?,?,?,?,?,?,?,?,?)",
                      (key, run_id, markdown, json.dumps(highlights), json.dumps(gap), guard_status,
                       json.dumps(guard_findings), now(), ats_score, json.dumps(ats_detail or {})))

    def save_edit(self, key: str, markdown: str | None, status: str | None, findings: list | None) -> None:
        """Your own edit of a tailored resume. markdown None reverts to the AI draft."""
        with self.conn() as c:
            c.execute("UPDATE draft SET edited_markdown=?, edited_at=?, edit_status=?, edit_findings=? WHERE key=?",
                      (markdown, now() if markdown else None, status, json.dumps(findings or []) if markdown else None, key))

    def draft(self, key: str) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM draft WHERE key=?", (key,)).fetchone()

    # decisions (dedup history across runs)
    def decided_keys(self) -> set[str]:
        """Job IDs (posting keys) already marked Applied or Reject."""
        with self.conn() as c:
            return {r[0] for r in c.execute(
                "SELECT key FROM decision WHERE decision IN ('approved','applied','reject','not_applicable') AND key IS NOT NULL").fetchall()}

    def decided_fingerprints(self) -> set[str]:
        with self.conn() as c:
            return {r[0] for r in c.execute(
                "SELECT fingerprint FROM decision WHERE decision IN ('approved','applied','reject','not_applicable')").fetchall()}

    def decision(self, fingerprint: str) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM decision WHERE fingerprint=?", (fingerprint,)).fetchone()

    def set_decision(self, fingerprint: str, key: str, **fields: Any) -> None:
        cur = self.decision(fingerprint)
        data = {"decision": None, "pdf": 0, "pdf_path": None, "pdf_status": None, "applied_at": None, "pdf_hash": None,
                "applied_copy": None}
        if cur:
            data.update({k: cur[k] for k in data if k in cur.keys()})
        data.update(fields)
        if "decision" in fields:      # the date you marked a role applied
            data["applied_at"] = (data["applied_at"] or now()) if data["decision"] == "applied" else None
        data["pdf"] = int(bool(data["pdf"]))
        cols = ["fingerprint", "key", *data, "updated_at"]
        with self.conn() as c:
            c.execute(f"INSERT OR REPLACE INTO decision ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      (fingerprint, key, *data.values(), now()))

    # background PDF jobs
    def create_job(self, kind: str, key: str, fingerprint: str) -> int:
        with self.conn() as c:
            return c.execute("INSERT INTO job (kind, key, fingerprint, status, created_at) VALUES (?,?,?,?,?)",
                             (kind, key, fingerprint, "queued", now())).lastrowid

    def update_job(self, job_id: int, **fields: Any) -> None:
        sets = ",".join(f"{k}=?" for k in fields)
        with self.conn() as c:
            c.execute(f"UPDATE job SET {sets} WHERE id=?", (*fields.values(), job_id))

    def job(self, job_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()

    def latest_job(self, key: str, kind: str = "pdf") -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM job WHERE key=? AND kind=? ORDER BY id DESC LIMIT 1", (key, kind)).fetchone()

    def recent_jobs(self, since: str) -> list[sqlite3.Row]:
        """Jobs still queued or building, plus any that finished after since (ISO time)."""
        with self.conn() as c:
            return c.execute("SELECT * FROM job WHERE status IN ('queued','building') OR finished_at >= ? ORDER BY id",
                             (since,)).fetchall()

    def fail_interrupted_jobs(self) -> int:
        """Jobs left queued or building when the app stopped (a restart) are marked failed so they can be retried."""
        with self.conn() as c:
            return c.execute("UPDATE job SET status='failed', error='Interrupted by a restart of the agent', "
                             "finished_at=? WHERE status IN ('queued','building')", (now(),)).rowcount

    # resume review state: accepted and verified changes per draft
    def review_state(self, key: str) -> dict:
        d = self.draft(key)
        try:
            st = json.loads(d["review"]) if d and "review" in d.keys() and d["review"] else {}
        except (TypeError, ValueError):
            st = {}
        return {"accepted": list(st.get("accepted", [])), "verified": list(st.get("verified", []))}

    def save_review_state(self, key: str, state: dict) -> None:
        with self.conn() as c:
            c.execute("UPDATE draft SET review=? WHERE key=?", (json.dumps(state), key))

    # skills you said you have, queued for the master resume (never written to the master automatically)
    def queue_for_master(self, term: str, key: str, company: str, title: str) -> None:
        with self.conn() as c:
            c.execute("INSERT OR IGNORE INTO master_queue (term, key, company, title, added_at) VALUES (?,?,?,?,?)",
                      (term.strip(), key, company, title, now()))

    def unqueue_for_master(self, term: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM master_queue WHERE term=?", (term,))

    def master_queue(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM master_queue ORDER BY added_at").fetchall()
