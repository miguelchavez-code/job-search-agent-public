"""The normalized posting every source produces."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass
class Posting:
    company: str
    ats_type: str               # greenhouse | lever | ashby | workday | amazon | smartrecruiters | web
    ats_job_id: str
    title: str
    location: str
    description: str            # plain text
    apply_url: str
    first_published: datetime | None = None
    updated_at: datetime | None = None
    requisition_id: str | None = None
    is_remote: bool = False
    pay_min: int | None = None
    pay_max: int | None = None
    source: str = "ats"         # ats | serpapi
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def work_mode(self) -> str:
        """remote, hybrid, onsite or unknown (see text.work_mode)."""
        from .text import work_mode
        return work_mode(self.location, self.description, str(self.extra.get("remote_type") or ""), self.is_remote)

    @property
    def normalized_title(self) -> str:
        t = self.title.lower()
        t = re.sub(r"\(.*?\)", " ", t)
        t = re.sub(r"\b(sr|snr)\b\.?", "senior", t)
        t = re.sub(r"[^a-z0-9 ]+", " ", t)
        return re.sub(r"\s+", " ", t).strip()

    @property
    def fingerprint(self) -> str:
        loc = re.sub(r"[^a-z]", "", self.location.lower())[:40]
        base = f"{self.company.lower()}|{self.normalized_title}|{loc}"
        return hashlib.sha1(base.encode()).hexdigest()[:16]

    @property
    def key(self) -> str:
        return f"{self.ats_type}:{self.company.lower()}:{self.ats_job_id}"
