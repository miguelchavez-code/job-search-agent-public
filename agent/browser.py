"""Real-browser checks with Playwright Chromium, used where an ATS API cannot answer
(Workday sites that block their JSON endpoints) and for the apply-link check."""
from __future__ import annotations

import re

CLOSED = re.compile(
    r"no longer (?:accepting|available)|position has been filled|job (?:is )?(?:closed|expired)|"
    r"this job (?:posting )?is no longer|page (?:you are looking for )?(?:can.t be|cannot be|could not be) found|"
    r"job not found|this (?:job|posting|position) (?:has been|was) removed", re.I)
SETTLE_MS = 8000   # extra wait for scripts after the page loads
APPLY = re.compile(r"\bapply\b|submit application|start your application", re.I)


def page_check(url: str, title: str, job_id: str | None = None, timeout_ms: int = 30000) -> tuple[bool, str]:
    """Opens the apply link and returns (ok, evidence). ok means: page loads, shows this job, offers an apply
    action and has no closed wording."""
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                from .sources.web import UA
                page = browser.new_context(user_agent=UA, locale="en-US").new_page()
                # Wait for the page itself, then give scripts a short time to render the job. Waiting for the
                # network to go quiet never ends on sites with constant analytics traffic (jobs.sw.siemens.com).
                resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
                except PlaywrightError:
                    pass
                status = resp.status if resp else 0
                text = page.inner_text("body")[:200000]
            finally:
                browser.close()
    except PlaywrightError as e:
        # One slow site must not stop the whole run: the role fails this check and the run goes on.
        return False, f"Apply link did not load in the browser: {str(e).splitlines()[0][:160]}"
    if status >= 400:
        return False, f"HTTP {status} at apply link"
    m = CLOSED.search(text)
    if m:
        return False, f'Page says "{m.group(0)}"'
    words = [w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 3]
    shows_job = (job_id and job_id in text) or (words and sum(w in text.lower() for w in words) >= max(1, len(words) - 1))
    if not shows_job:
        return False, "Apply link opens a page that does not show this job (generic careers page)"
    if not APPLY.search(text):
        return False, "No apply action on the page"
    return True, "Browser found the job and an apply action"
