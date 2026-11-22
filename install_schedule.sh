#!/bin/bash
# Schedules trader.py for 10:00 AM local time every weekday using launchd.
#
# Why 10:00: the first half hour after the 9:30 open has the widest
# bid/ask spreads and the biggest swings, so orders placed then cost more.
# Why not cron: macOS cron silently skips jobs while the Mac is asleep.
# launchd runs a missed job as soon as the Mac wakes up.
#
#   ./install_schedule.sh              install (and remove the old cron entry)
#   ./install_schedule.sh --uninstall  remove the schedule
set -euo pipefail

RUN_HOUR=10
RUN_MINUTE=0

DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.tradingbot.daily"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed $LABEL"
  exit 0
fi

INTERVALS=""
for day in 1 2 3 4 5; do
  INTERVALS+="
      <dict><key>Weekday</key><integer>$day</integer><key>Hour</key><integer>$RUN_HOUR</integer><key>Minute</key><integer>$RUN_MINUTE</integer></dict>"
done

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-i</string>
    <string>$DIR/venv/bin/python3</string>
    <string>$DIR/trader.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>StartCalendarInterval</key>
  <array>$INTERVALS
  </array>
  <!-- trader.py writes its own trades.log; this only catches crashes/tracebacks -->
  <key>StandardOutPath</key><string>$DIR/launchd.log</string>
  <key>StandardErrorPath</key><string>$DIR/launchd.log</string>
</dict>
</plist>
EOF

plutil -lint "$PLIST" >/dev/null
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"
printf -v RUN_TIME '%d:%02d' "$RUN_HOUR" "$RUN_MINUTE"
echo "Installed $LABEL -> runs weekdays at $RUN_TIME (catches up after sleep)"

# Remove the old cron entry so the bot doesn't run twice
if crontab -l 2>/dev/null | grep -q "trader.py"; then
  echo "Removing old cron entry:"
  crontab -l | grep "trader.py" | sed 's/^/    /'
  (crontab -l | grep -v "trader.py" || true) | crontab -
fi

echo
echo "Optional: wake the Mac a few minutes before the run (a woken Mac can fall back"
echo "asleep if the wake is too early):"
printf '    sudo pmset repeat wakeorpoweron MTWRF %02d:%02d:00\n' $(( (RUN_HOUR * 60 + RUN_MINUTE - 5) / 60 )) $(( (RUN_HOUR * 60 + RUN_MINUTE - 5) % 60 ))
