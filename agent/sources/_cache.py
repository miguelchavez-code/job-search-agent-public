"""Job detail cache. A posting's description rarely changes, so the weekly run reuses details fetched in the
last 14 days and only fetches jobs it has not seen. Open or closed status is never cached: gates 2 and 9
always ask the live system."""
from __future__ import annotations

from typing import Any, Callable

_db = None
MAX_AGE_DAYS = 14
stats = {"hit": 0, "miss": 0}


def use(db, max_age_days: float = 14) -> None:
    global _db, MAX_AGE_DAYS
    _db, MAX_AGE_DAYS = db, max_age_days
    stats.update(hit=0, miss=0)


def get(key: str) -> Any:
    if _db is None:
        return None
    v = _db.cache_get("detail:" + key, MAX_AGE_DAYS)
    stats["hit" if v is not None else "miss"] += 1
    return v


def put(key: str, value: Any) -> None:
    if _db is not None and value is not None:
        _db.cache_put("detail:" + key, value)


def get_or_fetch(key: str, fetch: Callable[[], Any]) -> Any:
    v = get(key)
    if v is None:
        v = fetch()
        put(key, v)
    return v
