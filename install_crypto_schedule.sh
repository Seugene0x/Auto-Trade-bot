#!/bin/bash
# Install (or remove) the launchd jobs for the crypto side:
#   com.tradingbot.crypto  crypto_bot.py every 30 minutes (:05 and :35, run_minutes in crypto_config.json)
#   com.tradingbot.btc15m  btc_predict.py at :00, :15, :30 and :45 (paper bets only, never trades)
#   ./install_crypto_schedule.sh              install both (run it again after changing run_minutes)
#   ./install_crypto_schedule.sh --uninstall  remove both
# Separate from the stock bot's schedule (install_schedule.sh); neither touches the other.
# On a server, use Docker instead (docker compose up -d runs the same schedule), never both.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.tradingbot.crypto"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PRED_LABEL="com.tradingbot.btc15m"
PRED_PLIST="$HOME/Library/LaunchAgents/$PRED_LABEL.plist"
PYTHON="$DIR/venv/bin/python3"

if [[ "${1:-}" == "--uninstall" ]]; then
  for p in "$PLIST" "$PRED_PLIST"; do
    launchctl unload "$p" 2>/dev/null || true
    rm -f "$p"
  done
  echo "Removed $LABEL and $PRED_LABEL"
  exit 0
fi

[[ -x "$PYTHON" ]] || { echo "No virtualenv at $DIR/venv — create it first (see README)"; exit 1; }
mkdir -p "$HOME/Library/LaunchAgents" "$DIR/crypto_data"

# One launchd entry per minute in crypto_config.json's run_minutes, so the two never disagree
RUN_MINUTES=$("$PYTHON" -c "import json, sys; print(*json.load(open(sys.argv[1]))['run_minutes'])" "$DIR/crypto_config.json")
INTERVALS=""
for m in $RUN_MINUTES; do
  INTERVALS+="    <dict><key>Minute</key><integer>$m</integer></dict>"$'\n'
done

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string><string>-i</string>
    <string>$PYTHON</string><string>$DIR/crypto_bot.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>StartCalendarInterval</key>
  <array>
$INTERVALS  </array>
  <key>StandardOutPath</key><string>$DIR/crypto_data/launchd.log</string>
  <key>StandardErrorPath</key><string>$DIR/crypto_data/launchd.log</string>
</dict>
</plist>
EOF

cat > "$PRED_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$PRED_LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PYTHON</string><string>$DIR/btc_predict.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Minute</key><integer>0</integer></dict>
    <dict><key>Minute</key><integer>15</integer></dict>
    <dict><key>Minute</key><integer>30</integer></dict>
    <dict><key>Minute</key><integer>45</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$DIR/crypto_data/btc_15m.log</string>
  <key>StandardErrorPath</key><string>$DIR/crypto_data/btc_15m.log</string>
</dict>
</plist>
EOF

for p in "$PLIST" "$PRED_PLIST"; do
  launchctl unload "$p" 2>/dev/null || true
  launchctl load "$p"
done
echo "Installed $LABEL -> runs at$(printf ' :%02d' $RUN_MINUTES) past every hour (catches up after sleep)"
echo "Installed $PRED_LABEL -> predicts BTC's next 15 minutes at :00, :15, :30, :45"
echo "The rule has no stop orders: while the Mac sleeps, nothing is checked, and it catches up at the next run."
