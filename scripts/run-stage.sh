#!/bin/bash
# Runs one pipeline stage in Docker. Called by catch-up.sh on schedule, or by hand:
#   scripts/run-stage.sh discover
#   scripts/run-stage.sh draft
set -euo pipefail
STAGE="${1:?usage: run-stage.sh discover|draft|pdf}"
cd "$(dirname "$0")/.."
export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:$PATH"
mkdir -p data/logs data/state
LOG="data/logs/$(date +%Y-%m-%d)-$STAGE.log"
# Remember where this run starts in today's log, so we only inspect this run's lines afterwards.
START_LINE=$( (wc -l <"$LOG") 2>/dev/null || echo 0)

# The Monday of the current week (YYYY-MM-DD). Works with macOS date, falls back to GNU date.
week_monday() {
  local back=$(( $(date +%u) - 1 ))
  date -v-"${back}"d +%Y-%m-%d 2>/dev/null || date -d "-${back} days" +%Y-%m-%d
}

# Start Docker Desktop if it is not running, and wait up to 3 minutes for it.
if ! docker info >/dev/null 2>&1; then
  open -a Docker
  for _ in $(seq 1 36); do docker info >/dev/null 2>&1 && break; sleep 5; done
fi

docker compose up -d web >>"$LOG" 2>&1
# Keep the Mac awake until the stage finishes. Without this, macOS sleeps mid run and a 45 minute
# discover stretches to hours (the agent's own timers stop while the Mac sleeps, so the log shows long silent gaps).
caffeinate -i -s docker compose run --rm agent "$STAGE" >>"$LOG" 2>&1
echo "$(date) $STAGE finished" >>"$LOG"

# Weekly bookkeeping for catch-up.sh: mark this week's stage as done, but only if it really finished.
# (set -e means we never get here when the run failed.) A draft that stopped at the Claude usage
# limit still exits 0, so check this run's log lines and leave the week open for a retry.
if [ "$STAGE" = discover ] || [ "$STAGE" = draft ]; then
  if [ "$STAGE" = draft ] && tail -n +"$((START_LINE + 1))" "$LOG" | grep -q "Stopping: Claude usage limit"; then
    echo "$(date) draft stopped at the usage limit; week left open so it retries later" >>"$LOG"
  else
    printf '%s %s\n' "$(week_monday)" "$(date +%s)" >"data/state/$STAGE-done"
  fi
fi
