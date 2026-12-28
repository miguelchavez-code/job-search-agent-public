import logging

from agent.__main__ import RedactSecrets


def test_api_key_is_hidden_in_retry_warnings():
    r = logging.LogRecord("urllib3.connectionpool", logging.WARNING, "x", 1,
                          "Retrying after %s: %s", ("ReadTimeoutError", "/search.json?engine=google_jobs&q=sa&api_key=abc123def&hl=en"), None)
    RedactSecrets().filter(r)
    msg = r.getMessage()
    assert "abc123def" not in msg and "api_key=[hidden]&hl=en" in msg and "q=sa" in msg


def test_plain_lines_are_untouched():
    r = logging.LogRecord("agent", logging.INFO, "x", 1, "SerpApi %s: %d results", ("sa", 10), None)
    RedactSecrets().filter(r)
    assert r.getMessage() == "SerpApi sa: 10 results"
