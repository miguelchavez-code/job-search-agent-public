"""Calls Claude through the Claude Code CLI in non-interactive mode, billed to your Claude plan.

Auth: CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token` (Pro, Max, Team or Enterprise).
Each call runs with no tools, in an empty working directory, and returns schema-checked JSON.
Set AGENT_FAKE_LLM=1 to run the pipeline offline with canned answers (used by tests)."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time

log = logging.getLogger(__name__)

NO_TOOLS = "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Task,Agent,TodoWrite,Skill"


class LLMError(RuntimeError):
    pass


# What the pipeline is doing right now (stage, run_id, role); copied into every usage record.
CONTEXT: dict = {}


def _record(entry: dict) -> None:
    """Appends one line per Claude call to data/llm_usage.jsonl (read by the `usage` command)."""
    try:
        from .config import DATA_DIR
        with open(DATA_DIR / "llm_usage.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        log.warning("Could not record usage: %s", e)


def ask_json(prompt: str, schema: dict, model: str = "sonnet", timeout: int = 240, fake=None, task: str = "other") -> dict:
    if os.environ.get("AGENT_FAKE_LLM") == "1":
        if fake is None:
            raise LLMError("No fake answer provided")
        return fake() if callable(fake) else fake
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and not os.environ.get("ANTHROPIC_API_KEY"):
        raise LLMError("CLAUDE_CODE_OAUTH_TOKEN is not set. Run `claude setup-token` on your Mac and put it in .env")
    cmd = ["claude", "-p", "--output-format", "json", "--json-schema", json.dumps(schema), "--model", model,
           "--disallowedTools", NO_TOOLS, "--permission-mode", "dontAsk"]
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as cwd:
        try:
            proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        except subprocess.TimeoutExpired as e:
            raise LLMError(f"Claude ({model}) did not answer within {timeout}s") from e
    seconds = time.monotonic() - started
    out = proc.stdout.strip()
    try:
        data = json.loads(out)
    except json.JSONDecodeError as e:
        _record({**CONTEXT, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task, "model": model, "seconds": round(seconds, 1),
                 "ok": False, "prompt_chars": len(prompt)})
        raise LLMError(f"Claude returned non-JSON output (exit {proc.returncode}): {out[:400]} {proc.stderr[:400]}") from e
    u = data.get("usage") or {}
    entry = {**CONTEXT, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task, "model": model, "seconds": round(seconds, 1),
             "ok": not data.get("is_error") and proc.returncode == 0, "prompt_chars": len(prompt),
             "input_tokens": u.get("input_tokens", 0), "output_tokens": u.get("output_tokens", 0),
             "cache_write_tokens": u.get("cache_creation_input_tokens", 0),
             "cache_read_tokens": u.get("cache_read_input_tokens", 0),
             "api_equivalent_usd": data.get("total_cost_usd", 0.0), "turns": data.get("num_turns")}
    _record(entry)
    log.info("Claude %s (%s) answered in %.0fs: %s in, %s out, %s cached", model, task, seconds,
             entry["input_tokens"] + entry["cache_write_tokens"], entry["output_tokens"], entry["cache_read_tokens"])
    if data.get("is_error") or proc.returncode != 0:
        msg = str(data.get("result"))
        if "limit" in msg.lower():
            raise LLMError(f"Claude Pro usage limit reached; rerun later and it continues where it stopped ({msg[:200]})")
        raise LLMError(f"Claude call failed: {msg[:400]}")
    result = data.get("structured_output")
    if result is None:
        try:
            result = json.loads(data.get("result", ""))
        except (TypeError, json.JSONDecodeError) as e:
            raise LLMError("Claude did not return structured output") from e
    return result
