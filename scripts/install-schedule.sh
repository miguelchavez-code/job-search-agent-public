#!/bin/bash
# Installs one launchd job, com.miguel.jobagent.catchup, that runs scripts/catch-up.sh
#   - every time you log in (covers a Mac that was shut down on Monday morning), and
#   - every 30 minutes while the Mac is on.
# catch-up.sh decides what is due: discover after Monday 6:45 AM, draft after Monday 12:45 PM and
# at least 5 hours after discover. Each stage runs once per week; a missed Monday catches up on a later day.
# Also removes the old fixed-time Monday jobs (com.miguel.jobagent.discover and .draft).
set -euo pipefail
DIR="$(cd "$(dirname "$0")/.." && pwd)"
AGENTS="$HOME/Library/LaunchAgents"
DOMAIN="gui/$(id -u)"
mkdir -p "$AGENTS" "$DIR/data/logs"

for old in com.miguel.jobagent.discover com.miguel.jobagent.draft; do
  launchctl bootout "$DOMAIN/$old" 2>/dev/null || true
  rm -f "$AGENTS/$old.plist"
done

LABEL=com.miguel.jobagent.catchup
cat >"$AGENTS/$LABEL.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$DIR/scripts/catch-up.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>1800</integer>
  <key>StandardOutPath</key><string>$DIR/data/logs/launchd-catchup.out</string>
  <key>StandardErrorPath</key><string>$DIR/data/logs/launchd-catchup.err</string>
</dict>
</plist>
PLIST
plutil -lint "$AGENTS/$LABEL.plist" >/dev/null 2>&1 || true
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$AGENTS/$LABEL.plist"
echo "Installed $LABEL (runs at login and every 30 minutes; see data/logs/catch-up.log)"
echo "Remove with: launchctl bootout $DOMAIN/$LABEL && rm $AGENTS/$LABEL.plist"
