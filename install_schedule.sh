#!/bin/bash
# Schedules trader.py for 9:35 AM local time every weekday using launchd.
#
# Why not cron: macOS cron silently skips jobs while the Mac is asleep.
# launchd runs a missed job as soon as the Mac wakes up.
#
#   ./install_schedule.sh              install (and remove the old cron entry)
#   ./install_schedule.sh --uninstall  remove the schedule
set -euo pipefail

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
      <dict><key>Weekday</key><integer>$day</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>35</integer></dict>"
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
echo "Installed $LABEL -> runs weekdays at 9:35 AM (catches up after sleep)"

# Remove the old cron entry so the bot doesn't run twice
if crontab -l 2>/dev/null | grep -q "trader.py"; then
  echo "Removing old cron entry:"
  crontab -l | grep "trader.py" | sed 's/^/    /'
  (crontab -l | grep -v "trader.py" || true) | crontab -
fi

echo
echo "Optional: wake the Mac before the run, even if the lid was left closed on power:"
echo "    sudo pmset repeat wakeorpoweron MTWRF 09:30:00"
