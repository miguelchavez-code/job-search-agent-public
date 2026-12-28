"""Background work for the review page. Approving a role queues its PDF; up to two build at once in worker threads
while the page keeps working. A role approved before it was drafted is drafted first (one at a time, since drafting
uses Claude), then its PDF is queued. Each job is a row in the job table, so the page can poll its status and a reload
picks it up."""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from .db import DB, now

log = logging.getLogger(__name__)


class PdfQueue:
    def __init__(self, ctx: Callable, workers: int = 2, on_drafted: Callable | None = None):
        """ctx returns (cfg, db) and is called in each worker so every build reads the current config.
        on_drafted(key) runs after a successful on demand draft (the page uses it to queue the PDF)."""
        self.ctx = ctx
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pdf")
        self.drafts = ThreadPoolExecutor(max_workers=1, thread_name_prefix="draft")
        self.lock = threading.Lock()
        self.on_drafted = on_drafted

    def submit_draft(self, key: str) -> dict:
        """Queues an on demand draft for the role, or returns the one already queued or running."""
        from . import pipeline
        cfg, db = self.ctx()
        with self.lock:
            cur = db.latest_job(key, "draft")
            if cur and cur["status"] in ("queued", "building"):
                return dict(cur)
            row = db.posting(key)
            if not row:
                raise KeyError(key)
            job_id = db.create_job("draft", key, row["fingerprint"])
        self.drafts.submit(self._run_draft, job_id, key, pipeline)
        return dict(db.job(job_id))

    def _run_draft(self, job_id: int, key: str, pipeline) -> None:
        cfg, db = self.ctx()
        db.update_job(job_id, status="building", started_at=now())
        try:
            res = pipeline.draft_one(cfg, db, key)
            if res.get("ok"):
                db.update_job(job_id, status="ready", finished_at=now())
                if self.on_drafted:
                    self.on_drafted(key)
            else:
                db.update_job(job_id, status="failed", error=(res.get("reason") or "The draft failed")[:300], finished_at=now())
        except Exception as e:
            log.exception("Draft failed for %s", key)
            db.update_job(job_id, status="failed", error=f"Draft error: {e}"[:300], finished_at=now())

    def submit(self, key: str) -> dict:
        """Queues a build for the role, or returns the build already queued or running for it."""
        from . import pipeline
        cfg, db = self.ctx()
        with self.lock:
            cur = db.latest_job(key)
            if cur and cur["status"] in ("queued", "building"):
                return dict(cur)
            row = db.posting(key)
            if not row:
                raise KeyError(key)
            job_id = db.create_job("pdf", key, row["fingerprint"])
        self.pool.submit(self._run, job_id, key, pipeline)
        return dict(db.job(job_id))

    def _run(self, job_id: int, key: str, pipeline) -> None:
        cfg, db = self.ctx()
        db.update_job(job_id, status="building", started_at=now())
        try:
            ok, result, h = pipeline.build_pdf(cfg, db, key)
            if ok:
                db.update_job(job_id, status="ready", pdf_path=result, md_hash=h, finished_at=now())
            else:
                db.update_job(job_id, status="failed", error=result, md_hash=h, finished_at=now())
        except Exception as e:      # a crash in one build never stops the others
            log.exception("PDF build failed for %s", key)
            db.update_job(job_id, status="failed", error=f"Build error: {e}"[:300], finished_at=now())
