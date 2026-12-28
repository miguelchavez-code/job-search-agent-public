#!/bin/bash
# Weekly catch-up. launchd calls this at login and every 30 minutes (see install-schedule.sh).
# It runs this week's stages only when they are due and not done yet, so a Mac that was shut down
# on Monday morning still runs discover (then draft) once it is turned on, even on a later day.
#   discover: due after Monday 6:45 AM
#   draft:    due after Monday 12:45 PM, once discover is done, and at least 5 hours after discover
#             finished (gives the Claude Pro usage limit time to reset)
#   recheck:  once a day after 8:00 AM, when this week's discover and draft are done: confirms each
#             shortlisted role is still open and marks closed ones on the review page (no Claude usage)
# run-stage.sh writes data/state/<stage>-done (the week's Monday + finish time) when a stage really finishes.
set -uo pipefail
cd "$(dirname "$0")/.."
export PATH="/usr/local/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin:$PATH"
mkdir -p data/state data/logs
CLOG=data/logs/catch-up.log
log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >>"$CLOG"; }

DISCOVER_AFTER=0645
DRAFT_AFTER=1245
DRAFT_GAP_HOURS=5

week_monday() {
  local back=$(( $(date +%u) - 1 ))
  date -v-"${back}"d +%Y-%m-%d 2>/dev/null || date -d "-${back} days" +%Y-%m-%d
}
# CU_* variables exist only for testing; normally they are unset and the real clock is used.
MONDAY="${CU_MONDAY:-$(week_monday)}"
TODAY="${CU_TODAY:-$(date +%Y-%m-%d)}"
NOW_HM="${CU_NOW_HM:-$(date +%H%M)}"
NOW="${CU_NOW:-$(date +%s)}"
RUN="${CU_RUN:-scripts/run-stage.sh}"

# True when HHMM on this week's Monday has passed (any later day counts as passed).
passed() { [ "$TODAY" != "$MONDAY" ] || [ "$((10#$NOW_HM))" -ge "$((10#$1))" ]; }
# True when the stage's marker says it finished for this week's Monday.
done_week() { [ -f "data/state/$1-done" ] && [ "$(cut -d' ' -f1 "data/state/$1-done")" = "$MONDAY" ]; }
# True when today's recheck already ran (or the draft ran today, which checks every role itself).
recheck_today() { [ -f data/state/recheck-done ] && [ "$(cat data/state/recheck-done)" = "$TODAY" ]; }

# Nothing to do right now: exit before touching Docker or the lock.
if done_week discover && done_week draft && recheck_today; then exit 0; fi

# Only one catch-up at a time. The lock holds the PID, so a lock left behind by a shutdown is ignored.
LOCK=data/state/catch-up.lock
if ! mkdir "$LOCK" 2>/dev/null; then
  pid=$(cat "$LOCK/pid" 2>/dev/null || echo "")
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then exit 0; fi
  log "taking over a stale lock (pid ${pid:-none} is gone)"
  rm -rf "$LOCK"; mkdir "$LOCK" || exit 0
fi
echo $$ >"$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

# Don't start anything while a stage is already running (for example one you started by hand).
if [ -z "${CU_RUN:-}" ] && docker ps -q --filter "name=job-agent-agent-run" 2>/dev/null | grep -q .; then
  exit 0
fi

if ! done_week discover; then
  passed "$DISCOVER_AFTER" || exit 0
  log "discover due for the week of $MONDAY; starting"
  if "$RUN" discover; then log "discover finished"; else log "discover failed (exit $?); retrying on a later check"; fi
  exit 0   # draft waits for a later check because of the 5 hour gap
fi

if ! done_week draft; then
  passed "$DRAFT_AFTER" || exit 0
  ended=$(cut -d' ' -f2 data/state/discover-done)
  wait_left=$(( ended + DRAFT_GAP_HOURS * 3600 - NOW ))
  [ "$wait_left" -gt 0 ] && exit 0
  log "draft due for the week of $MONDAY; starting"
  if "$RUN" draft; then
    if done_week draft; then
      log "draft finished"
      echo "$TODAY" >data/state/recheck-done   # the draft just checked every role is open
    else
      log "draft stopped at the usage limit; retrying on a later check"
    fi
  else
    log "draft failed (exit $?); retrying on a later check"
  fi
  exit 0
fi

# Daily recheck of the shortlist (this week's discover and draft are done at this point).
if ! recheck_today; then
  [ "$((10#$NOW_HM))" -ge 800 ] || exit 0
  log "daily recheck starting"
  if "$RUN" recheck; then
    echo "$TODAY" >data/state/recheck-done
    log "daily recheck finished"
  else
    log "daily recheck failed (exit $?); retrying on a later check"
  fi
fi
