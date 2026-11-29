#!/bin/bash
# Install (or remove) the launchd job that keeps the dashboard running on this Mac:
#   com.tradingbot.dashboard  dashboard.py, started at login and restarted if it stops
#   ./install_dashboard.sh              install, then open http://localhost:5001
#   ./install_dashboard.sh --uninstall  remove (python3 dashboard.py still works by hand)
# It serves this Mac only (localhost) and never trades by itself: runs start only from its page.
# For an app icon, open the page in Safari and choose File > Add to Dock.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.tradingbot.dashboard"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PYTHON="$DIR/venv/bin/python3"
PORT=5001
LOG="$DIR/dashboard.log"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed $LABEL"
  exit 0
fi

[[ -x "$PYTHON" ]] || { echo "No virtualenv at $DIR/venv — create it first (see README)"; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents"

# A copy started by hand would hold the port, and launchd's copy would keep failing to start
launchctl unload "$PLIST" 2>/dev/null || true
if PID=$(lsof -t -nP -iTCP:$PORT -sTCP:LISTEN 2>/dev/null); then
  echo "Port $PORT is already in use (a dashboard started by hand?). Stop it first: kill $PID"
  exit 1
fi

# launchd must create the log itself: macOS's privacy protection for Desktop and Documents
# won't let it reopen a log some other program made, and the job then dies with exit code
# 78 (EX_CONFIG) before Python even starts, leaving nothing in the log to say why.
if [[ -e "$LOG" ]]; then
  mv -f "$LOG" "$LOG.old"
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PYTHON</string><string>$DIR/dashboard.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict><key>DASHBOARD_BACKGROUND</key><string>1</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF

launchctl load "$PLIST"
for _ in $(seq 1 20); do
  lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1 && break
  sleep 1
done
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Installed $LABEL -> http://localhost:$PORT (starts at login, restarts if it stops)"
else
  echo "Installed $LABEL, but it isn't answering yet — see $LOG"
  exit 1
fi
