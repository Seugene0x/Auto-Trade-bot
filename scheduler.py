"""Run trader.py every weekday at the configured New York time, forever.

For an always-on server (the Docker setup), where launchd isn't available. On a
Mac, use install_schedule.sh instead, and never run both: two schedulers would
trade the same account twice.

- The run time is config.json "schedule_time" (default "10:00"), always New York
  time, whatever the server's own time zone. Holidays are harmless: the bot sees
  the market closed and does nothing.
- If the server was down at run time and comes back while the market is open, it
  runs straight away, like launchd's catch-up after sleep.
- Each run is a fresh `python trader.py` process, the same as a launchd run.
- The next run time is written to DATA_DIR/schedule.json for the dashboard.
"""
import json
import logging
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, time as dtime, timedelta

import safety
from common import BASE_DIR, CONFIG, DATA_DIR
from strategy import MARKET_CLOSE, MARKET_TZ

RUN_AT        = dtime.fromisoformat(CONFIG.get('schedule_time', '10:00'))
STATUS_FILE   = os.path.join(DATA_DIR, 'schedule.json')
PORTFOLIO_CSV = os.path.join(DATA_DIR, 'portfolio_history.csv')

log = logging.getLogger('scheduler')


def next_run(now):
    """The next weekday at RUN_AT, New York time, strictly after `now`."""
    day = now.astimezone(MARKET_TZ).date()
    while True:
        candidate = datetime.combine(day, RUN_AT, tzinfo=MARKET_TZ)
        if candidate.weekday() < 5 and candidate > now:
            return candidate
        day += timedelta(days=1)


def missed_today(now, last_run_date):
    """True if today's run time has passed during market hours and the bot hasn't run today."""
    now = now.astimezone(MARKET_TZ)
    return (now.weekday() < 5 and RUN_AT <= now.time() < MARKET_CLOSE
            and last_run_date != str(now.date()))


def write_status(next_at):
    tmp = STATUS_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump({'next_run': next_at.isoformat(), 'run_at': RUN_AT.strftime('%H:%M'),
                   'timezone': str(MARKET_TZ), 'updated': datetime.now(MARKET_TZ).isoformat()}, f)
    os.replace(tmp, STATUS_FILE)


def run_trader():
    log.info("Starting trader.py")
    result = subprocess.run([sys.executable, os.path.join(BASE_DIR, 'trader.py')], cwd=BASE_DIR)
    log.info(f"trader.py finished with exit code {result.returncode}")


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s | scheduler | %(message)s')
    stopping = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.append(True))

    history = safety.read_history(PORTFOLIO_CSV)
    if missed_today(datetime.now(MARKET_TZ), history[-1][0] if history else None):
        log.info(f"Today's {RUN_AT:%H:%M} run was missed while this was down — running now")
        run_trader()

    while not stopping:
        target = next_run(datetime.now(MARKET_TZ))
        write_status(target)
        log.info(f"Next run: {target:%a %b %d, %H:%M %Z}")
        # Sleep in short steps so `docker stop` and clock changes are noticed promptly
        while not stopping and datetime.now(MARKET_TZ) < target:
            time.sleep(min(30.0, max(0.0, (target - datetime.now(MARKET_TZ)).total_seconds())))
        if not stopping:
            run_trader()
    log.info("Scheduler stopped")


if __name__ == '__main__':
    main()
