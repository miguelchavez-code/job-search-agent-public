import sys, types

from agent import browser


class _Err(Exception):
    pass


def _fake_playwright(goto):
    class Page:
        def goto(self, url, wait_until, timeout):
            return goto(wait_until)
        def wait_for_load_state(self, state, timeout):
            raise _Err("Timeout 8000ms exceeded.")
        def inner_text(self, sel):
            return "Principal Solutions Architect ICX  Apply now"
    class Ctx:
        def new_page(self):
            return Page()
    class Browser:
        def new_context(self, **k):
            return Ctx()
        def close(self):
            pass
    class PW:
        chromium = types.SimpleNamespace(launch=lambda: Browser())
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
    mod = types.ModuleType("playwright.sync_api")
    mod.Error = _Err
    mod.sync_playwright = lambda: PW()
    return mod


def test_page_that_never_goes_quiet_still_passes(monkeypatch):
    seen = []
    mod = _fake_playwright(lambda w: seen.append(w) or types.SimpleNamespace(status=200))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", mod)
    ok, ev = browser.page_check("https://jobs.sw.siemens.com/x", "Principal Solutions Architect ICX")
    assert ok, ev
    assert seen == ["domcontentloaded"]


def test_timeout_fails_the_role_instead_of_the_run(monkeypatch):
    def goto(w):
        raise _Err("Page.goto: Timeout 30000ms exceeded.\nCall log: ...")
    monkeypatch.setitem(sys.modules, "playwright.sync_api", _fake_playwright(goto))
    ok, ev = browser.page_check("https://jobs.sw.siemens.com/x", "Principal Solutions Architect ICX")
    assert not ok and "did not load" in ev and "Call log" not in ev
