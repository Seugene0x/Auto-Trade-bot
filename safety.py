"""Safety rails for trader.py.

- Account lock:     refuse to run if the Alpaca account doesn't match trading_mode
- Halt switch:      a HALT file stops all new buying (stops and exits keep working)
- Circuit breaker:  auto-halt on a large loss since the last run or from the peak
- Missed runs:      detect trading days the bot didn't run
- Data checks:      stale signal bars and prices that disagree with Alpaca's
- Run lock:         only one trader.py process can trade at a time
"""
import csv
import fcntl
import os
from contextlib import contextmanager
from datetime import date, datetime, timedelta

from common import CONFIG, DATA_DIR

HALT_FILE = os.path.join(DATA_DIR, 'HALT')
LOCK_FILE = os.path.join(DATA_DIR, '.trader.lock')
SAFETY    = CONFIG.get('safety', {})


class SafetyError(RuntimeError):
    """A condition under which the bot must not run at all."""


class RunInProgress(SafetyError):
    """Another trader.py process holds the run lock."""


# --- Account lock ---
def check_account(account, mode):
    is_paper = str(account.account_number).upper().startswith('PA')
    if mode == 'paper' and not is_paper:
        raise SafetyError("trading_mode is 'paper' but the API keys belong to a LIVE account — refusing to run")
    if mode == 'live' and is_paper:
        raise SafetyError("trading_mode is 'live' but the API keys belong to a paper account — refusing to run")
    if account.trading_blocked or account.account_blocked:
        raise SafetyError("Alpaca reports this account as blocked from trading")


# --- Halt switch ---
def halt_reason():
    try:
        with open(HALT_FILE) as f:
            return f.read().strip() or 'halted manually'
    except FileNotFoundError:
        return None


def halt(reason):
    with open(HALT_FILE, 'w') as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M} — {reason}\n")


def resume():
    """Remove the HALT file. Returns True if the bot was halted."""
    try:
        os.remove(HALT_FILE)
        return True
    except FileNotFoundError:
        return False


# --- Circuit breaker ---
def read_history(path):
    """[(date_str, portfolio_value)] from portfolio_history.csv, oldest first."""
    try:
        with open(path) as f:
            rows = list(csv.DictReader(f))
    except FileNotFoundError:
        return []
    out = []
    for r in rows:
        try:
            out.append((r['date'], float(r['portfolio_value'])))
        except (KeyError, ValueError):
            continue
    return out


def loss_metrics(portfolio_value, history, peak_since=None):
    """The two numbers the circuit breaker watches (also shown on the dashboard).

    daily_change_pct: change since the last recorded snapshot (i.e. since the last run),
                      None if there is no history yet.
    drawdown_pct:     distance below the highest snapshot since `peak_since` (reset on --resume).
    """
    out = {'last_date': None, 'daily_change_pct': None}
    if history:
        last_date, last_pv = history[-1]
        out.update(last_date=last_date, daily_change_pct=(portfolio_value - last_pv) / last_pv * 100)
    peak = max([v for d, v in history if d >= (peak_since or '')] + [portfolio_value])
    out.update(peak=peak, drawdown_pct=(portfolio_value - peak) / peak * 100)
    return out


def loss_limit_breach(portfolio_value, history, peak_since=None):
    """Reason string if a loss limit is breached, else None."""
    max_day = SAFETY.get('max_daily_loss_pct')
    max_dd  = SAFETY.get('max_drawdown_pct')
    m = loss_metrics(portfolio_value, history, peak_since)
    if max_day and m['daily_change_pct'] is not None and m['daily_change_pct'] <= -max_day:
        return (f"portfolio fell {m['daily_change_pct']:.1f}% since the last run on "
                f"{m['last_date']} (limit -{max_day}%)")
    if max_dd and m['drawdown_pct'] <= -max_dd:
        return (f"portfolio is {m['drawdown_pct']:.1f}% below its peak of ${m['peak']:,.0f} "
                f"(limit -{max_dd}%)")
    return None


# --- Trading calendar checks ---
def _calendar(client, start, end):
    from alpaca.trading.requests import GetCalendarRequest
    if end < start:
        return []
    return client.get_calendar(GetCalendarRequest(start=start, end=end))


def missed_trading_days(client, history, today):
    """Trading days strictly between the last recorded run and today."""
    if not history:
        return []
    last = date.fromisoformat(history[-1][0])
    return [c.date for c in _calendar(client, last + timedelta(days=1), today - timedelta(days=1))]


def last_completed_session(client, now_et):
    """Date of the most recent trading session whose close has passed."""
    sessions = _calendar(client, now_et.date() - timedelta(days=10), now_et.date())
    naive_now = now_et.replace(tzinfo=None)
    done = [c for c in sessions
            if (c.close if isinstance(c.close, datetime) else datetime.combine(c.date, c.close)) <= naive_now]
    return done[-1].date if done else None


# --- Price sanity ---
def price_deviation_pct(price, reference):
    return abs(price - reference) / reference * 100


# --- Run lock ---
@contextmanager
def run_lock():
    """Hold an exclusive lock for the whole run; raise SafetyError if another run holds it."""
    f = open(LOCK_FILE, 'w')
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunInProgress('another trader.py run is already in progress')
        yield
    finally:
        f.close()   # closing releases the lock
