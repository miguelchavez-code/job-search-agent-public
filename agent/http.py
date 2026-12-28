"""Shared HTTP session with a clear user agent, timeouts and polite retries."""
from __future__ import annotations

import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

UA = "job-search-agent/1.0 (personal use; contact via config profile email)"

_session: requests.Session | None = None


def session() -> requests.Session:
    global _session
    if _session is None:
        s = requests.Session()
        retry = Retry(total=3, backoff_factor=1.5, status_forcelist=(429, 500, 502, 503, 504),
                      allowed_methods=("GET", "POST"))
        s.mount("https://", HTTPAdapter(max_retries=retry))
        s.headers.update({"User-Agent": UA, "Accept": "application/json"})
        _session = s
    return _session


def get(url: str, **kw) -> requests.Response:
    kw.setdefault("timeout", 30)
    time.sleep(0.4)  # stay well under any rate limit
    return session().get(url, **kw)


def post(url: str, **kw) -> requests.Response:
    kw.setdefault("timeout", 30)
    time.sleep(0.4)
    return session().post(url, **kw)
