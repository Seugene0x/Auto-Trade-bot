"""Local web dashboard for the trading bot: http://localhost:5001

Answers the day-to-day questions: is the bot beating SPY, how close is each ticker
to a buy, how much room is left before a safety limit trips, and did the scheduled
run happen. Every number comes from the functions the bot itself trades with
(trader.signal_frame, safety.loss_metrics, trader.earnings_blackout), so the
dashboard can't disagree with what the bot would do.

It only answers requests addressed to localhost (or your Tailscale name, if
DASHBOARD_TAILNET_HOST is set), and only starts a run when asked
by its own page, so another website open in the browser can't read the account
or trigger orders.
"""
import glob
import json
import logging
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta
from urllib.parse import urlparse

import pandas as pd
from flask import Flask, abort, jsonify, request

import analytics
import safety
import trader
from common import (BASE_DIR, DATA_DIR, get_client, get_data_client, open_trailing_stops,
                    stop_level, trading_mode)

# A page load shouldn't wait out the bot's ~8 minutes of retries (and pile up threads while
# offline). Runs started from the page are separate processes and keep theirs.
trader.RETRY_DELAYS = ()
from strategy import (MARKET_TZ, REASON_LABELS, get_alpaca_data, next_earnings_date,
                      signal_reasons, split_incomplete_bar)

# Docker sets DASHBOARD_HOST=0.0.0.0 inside the container; compose still only
# publishes the port on the server's own 127.0.0.1 (reach it over an SSH tunnel).
HOST, PORT     = os.getenv('DASHBOARD_HOST', '127.0.0.1'), 5001
# Your Mac's Tailscale name (my-mac.tail1234.ts.net) when `tailscale serve` shares the dashboard
TAILNET_HOST   = os.getenv('DASHBOARD_TAILNET_HOST', '').strip().lower()
LOCAL_HOSTS    = {'127.0.0.1', 'localhost', '::1'} | ({TAILNET_HOST} if TAILNET_HOST else set())
BENCHMARK      = 'SPY'
SCHEDULE_PLIST = os.path.expanduser('~/Library/LaunchAgents/com.tradingbot.daily.plist')
SPARK_DAYS     = 60

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, 'static'), static_url_path='/static')


# --- Small helpers ------------------------------------------------------------

_cache, _cache_lock = {}, threading.Lock()


def cached(key, ttl, fn):
    """fn(), reused for `ttl` seconds. Failures are not cached, so they retry next time."""
    with _cache_lock:
        hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (time.time(), value)
    return value


def num(x, digits=2):
    """A float rounded for JSON, or None for missing/NaN."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if x != x else round(x, digits)


def iso(dt):
    return dt.isoformat() if dt else None


# --- Request guards -------------------------------------------------------------

@app.before_request
def only_this_machine():
    # A Host check stops DNS rebinding: a website pointing its own domain at
    # 127.0.0.1 to get past the browser's same-origin rule.
    if urlparse('//' + request.host).hostname not in LOCAL_HOSTS:
        abort(403)


def from_own_page():
    """Browsers send Origin on every POST; it must be this dashboard. Requiring JSON
    also forces a CORS preflight on cross-site requests, which Flask never approves."""
    origin = request.headers.get('Origin')
    return request.is_json and (origin is None or urlparse(origin).netloc == request.host)


# --- Account, positions and safety ----------------------------------------------

def position_row(p, stops, portfolio_value):
    entry, price, value = float(p.avg_entry_price), float(p.current_price), float(p.market_value)
    stop = stop_level(stops.get(p.symbol))
    idle = p.symbol == trader.IDLE
    return {
        'symbol':     p.symbol,
        'qty':        int(float(p.qty)),
        'idle':       idle,                       # parked cash: no stop by design
        'entry':      num(entry),
        'price':      num(price),
        'value':      num(value),
        'weight_pct': num(value / portfolio_value * 100, 1) if portfolio_value else None,
        'pnl':        num(p.unrealized_pl),
        'pnl_pct':    num((price - entry) / entry * 100),
        'stop':       num(stop),
        'room_to_stop_pct': num((price - stop) / price * 100, 1) if stop else None,
        'protected':  idle or stop is not None,
    }


def allocation(positions, cash):
    return {'invested': num(sum(p['value'] for p in positions if not p['idle'])),
            'parked':   num(sum(p['value'] for p in positions if p['idle'])),
            'cash':     num(cash)}


def risk_status(portfolio_value, history, state, positions):
    limits = safety.SAFETY
    m      = safety.loss_metrics(portfolio_value, history, state.get('peak_since'))
    held   = {p['symbol'] for p in positions if p['symbol'] in trader.TICKERS}
    return {
        'halted':      safety.halt_reason(),
        'daily':       {'change_pct': num(m['daily_change_pct']), 'since': m['last_date'],
                        'limit_pct': limits.get('max_daily_loss_pct')},
        'drawdown':    {'pct': num(m['drawdown_pct']), 'peak': num(m['peak']),
                        'limit_pct': limits.get('max_drawdown_pct'),
                        'peak_since': state.get('peak_since')},
        'slots':       {'held': len(held), 'max': trader.MAX_POSITIONS},
        'groups':      [{'name': name, 'held': len(held & set(g['tickers'])), 'max': g['max_positions']}
                        for name, g in trader.GROUPS.items()],
        'unprotected': sorted(p['symbol'] for p in positions if not p['protected']),
        'heartbeat':   bool(os.getenv('HEALTHCHECK_URL')),
        'discord':     bool(os.getenv('DISCORD_WEBHOOK_URL')),
        'earnings_blackout_days': trader.EARNINGS_BLACKOUT,
    }


# --- Schedule and run history ---------------------------------------------------

def docker_schedule(path=None):
    """The Docker scheduler's status file ({'next_run': iso}), or None when not running in Docker."""
    try:
        with open(path or os.path.join(DATA_DIR, 'schedule.json')) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def schedule_info(now):
    """Where the schedule comes from (Docker scheduler or launchd) and the next run."""
    docker = docker_schedule()
    if docker and docker.get('next_run'):
        return {'installed': True, 'source': 'docker', 'next_run': docker['next_run']}
    slots = schedule_slots()
    if slots is None:
        return {'installed': False, 'source': None, 'next_run': None}
    return {'installed': True, 'source': 'launchd', 'next_run': iso(next_scheduled_run(slots, now))}


def schedule_slots(path=SCHEDULE_PLIST):
    """[(weekday, hour, minute)] from the installed launchd job, or None if not installed."""
    try:
        with open(path, 'rb') as f:
            slots = plistlib.load(f).get('StartCalendarInterval', [])
    except (OSError, plistlib.InvalidFileException):
        return None
    if isinstance(slots, dict):
        slots = [slots]
    return [(s.get('Weekday'), s.get('Hour', 0), s.get('Minute', 0)) for s in slots]


def next_scheduled_run(slots, now):
    """Next local time matching a launchd slot (launchd weekdays: 0 or 7 = Sunday, 1 = Monday)."""
    for offset in range(8):
        day = now.date() + timedelta(days=offset)
        times = sorted(datetime.combine(day, dtime(hour, minute))
                       for weekday, hour, minute in slots
                       if weekday is None or weekday % 7 == day.isoweekday() % 7)
        upcoming = [t for t in times if t > now]
        if upcoming:
            return upcoming[0]
    return None


def log_lines(limit=1500):
    """The most recent lines across trades.log and its rotated copies, oldest first.

    Rotated files can repeat lines that are also in a newer file; lines are stamped
    to the millisecond, so exact repeats are dropped.
    """
    paths = sorted(glob.glob(os.path.join(DATA_DIR, 'trades.log*')), key=os.path.getmtime)
    lines = []
    for path in reversed(paths):
        try:
            with open(path, errors='replace') as f:
                lines = f.read().splitlines() + lines
        except OSError:
            continue
        if len(lines) >= limit:
            break
    return list(dict.fromkeys(lines))[-limit:]


def parse_log_line(line):
    parts = line.split(' | ', 2)
    if len(parts) != 3:
        return None                      # tracebacks and stray output
    try:
        when = datetime.strptime(parts[0][:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None
    return {'time': when.isoformat(), 'level': parts[1].strip(), 'msg': parts[2]}


TICKER_LINE = re.compile(r'^[A-Z.]+ (\| \$|— no action)')   # per-ticker detail; the watchlist shows it


def run_status(run):
    msgs = [l['msg'] for l in run['lines']]
    if any(m.startswith(('Bot crashed', 'Crypto bot crashed')) for m in msgs):
        return 'crashed'
    if any(m.startswith('SAFETY') for m in msgs):
        return 'refused to run'
    if any(m.startswith('Not running') for m in msgs):
        return 'skipped (another run in progress)'
    if any(m.startswith('Market is closed') for m in msgs):
        return 'market closed'
    return 'completed' if run['finished'] else 'did not finish'


def recent_runs(entries, n=6):
    """Group log entries into runs, newest first.

    A run is bracketed by '=====' lines; newer logs add the mode to the opening one
    ('===== [PAPER]'). Lines logged outside a run (a refusal before the header, a
    skipped run) are grouped into a run of their own.
    """
    def new_run(e, finished, loose=False):
        cutoff = datetime.fromisoformat(e['time']) + timedelta(minutes=15)
        runs.append({'start': e['time'], 'cutoff': cutoff.isoformat(), 'finished': finished,
                     'loose': loose, 'lines': []})

    runs = []
    for e in entries:
        msg = e['msg']
        current = runs[-1] if runs and e['time'] < runs[-1]['cutoff'] else None
        if msg.startswith('='):
            if '[' in msg or current is None or current['finished']:
                new_run(e, finished=False)
            else:
                current['finished'] = True
            continue
        if current is None or (current['finished'] and not current['loose']):
            new_run(e, finished=True, loose=True)
            current = runs[-1]
        if not TICKER_LINE.match(msg):
            current['lines'].append(e)
    out = []
    for run in reversed(runs[-n:]):
        levels = [l['level'] for l in run['lines']]
        out.append({'start': run['start'], 'status': run_status(run),
                    'errors': levels.count('ERROR'), 'warnings': levels.count('WARNING'),
                    'lines': run['lines']})
    return out


# --- Performance --------------------------------------------------------------

def benchmark_closes(start):
    """SPY's completed daily closes from a week before `start` (so the first snapshot has one before it)."""
    df = get_alpaca_data(BENCHMARK, get_data_client(), days=(date.today() - start).days + 7)
    completed, _ = split_incomplete_bar(df)
    return completed['Close']


def equity_curve(history):
    """Portfolio snapshots and SPY on one scale: % return since the first snapshot.

    SPY is read on the same dates as the snapshots: its last close before each one (the
    10:00 runs see the previous close), so both lines start and end on the same days.
    """
    if not history:
        return {'start': None, 'portfolio': [], 'benchmark': [], 'benchmark_error': None}
    start, base = history[0]
    portfolio = [{'date': d, 'value': num(v), 'return_pct': num((v / base - 1) * 100)}
                 for d, v in history]
    benchmark, error = [], None
    try:
        closes = cached(('benchmark', start, str(date.today())), 3600,
                        lambda: benchmark_closes(date.fromisoformat(start)))
        before = [closes[closes.index < pd.Timestamp(d)] for d, _ in history]
        if before[0].empty:
            raise ValueError(f'no {BENCHMARK} close before {start}')
        first = before[0].iloc[-1]
        benchmark = [{'date': d, 'return_pct': num((b.iloc[-1] / first - 1) * 100)}
                     for (d, _), b in zip(history, before)]
    except Exception as e:
        error = f'{type(e).__name__}: {e}'[:200]
    return {'start': start, 'portfolio': portfolio, 'benchmark': benchmark, 'benchmark_error': error}


def trade_summary(client):
    trades = analytics.get_completed_trades(client)
    wins   = [t['pnl'] for t in trades if t['pnl'] > 0]
    losses = [-t['pnl'] for t in trades if t['pnl'] <= 0]
    return {
        'count':         len(trades),
        'win_rate_pct':  num(len(wins) / len(trades) * 100, 1) if trades else None,
        'total_pnl':     num(sum(t['pnl'] for t in trades)),
        'profit_factor': num(sum(wins) / sum(losses)) if sum(losses) else None,
        'avg_hold_days': num(sum(t['hold_days'] for t in trades) / len(trades), 1) if trades else None,
        'recent': [{k: t[k] for k in ('symbol', 'entry_date', 'exit_date', 'hold_days', 'qty')}
                   | {'entry_price': num(t['entry_price']), 'exit_price': num(t['exit_price']),
                      'pnl': num(t['pnl']), 'pnl_pct': num(t['pnl_pct'])}
                   for t in reversed(trades[-12:])],
    }


# --- Signals ----------------------------------------------------------------------

def earnings_lookup(ticker, today):
    try:
        return next_earnings_date(ticker, today), None
    except Exception as e:
        return None, f'{type(e).__name__}: {e}'[:120]


def day_change(price, df, now):
    """% move shown on the watchlist: today's (live price vs the last close) while the market is
    open, otherwise the last session's (its close vs the one before)."""
    close = float(df['Close'].iloc[-1])
    in_session = (now.weekday() < 5 and dtime(9, 30) <= now.time() < dtime(16, 0)
                  and df.index[-1].date() < now.date())
    if price is not None and in_session:
        return (price / close - 1) * 100
    return (close / float(df['Close'].iloc[-2]) - 1) * 100


def signal_row(ticker, df, price, today, earnings=(None, None)):
    """Where `ticker` stands against every buy and sell rule, on its last completed bar."""
    row      = df.iloc[-1]
    lookback = trader.PARAMS['lookback']
    report, earnings_error = earnings
    close, sma50, sma200 = float(row['Close']), float(row['sma_50']), float(row['sma_200'])
    if row['sma_signal'] == 'buy':
        trend = 'golden cross'
    elif row['sma_signal'] == 'sell':
        trend = 'death cross'
    else:
        trend = 'uptrend' if sma50 > sma200 else 'downtrend'
    conditions = [
        {'key': 'rsi_dipped',      'met': bool(row['rsi_dipped']),
         'value': num(df['rsi'].tail(lookback).min(), 1)},
        {'key': 'above_sma200',    'met': bool(row['above_sma200']),
         'value': num((close / sma200 - 1) * 100, 1)},
        {'key': 'macd_turning_up', 'met': bool(row['macd_turning_up']), 'value': None},
        {'key': 'high_volume',     'met': bool(row['high_volume']),
         'value': num(row['Volume'] / row['vol_sma20'], 2)},
    ]
    return {
        'ticker':     ticker,
        'bar_date':   str(df.index[-1].date()),
        'price':      num(price if price is not None else close),
        'change_pct': num(day_change(price, df, datetime.now(MARKET_TZ))),
        'signal':     'sell' if row['sell'] else 'buy' if row['buy'] else 'none',
        'reasons':    [REASON_LABELS[r] for r in signal_reasons(row)],
        'rsi':        num(row['rsi'], 1),
        'conditions': conditions,
        'met':        sum(c['met'] for c in conditions),
        'trend':      trend,
        'trend_gap_pct': num((sma50 / sma200 - 1) * 100, 1),
        'earnings':   {'date': str(report) if report else None, 'error': earnings_error,
                       'blackout': bool(trader.earnings_blackout(today, report))},
        'spark':      [num(c) for c in df['Close'].tail(SPARK_DAYS)],
    }


def _or_exception(fn):
    def call(*args):
        try:
            return fn(*args)
        except Exception as e:
            return e
    return call


def build_signals():
    today = datetime.now(MARKET_TZ).date()
    try:
        live = trader.live_prices(trader.TICKERS)
    except Exception:
        live = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        frames = dict(zip(trader.TICKERS, pool.map(_or_exception(trader.signal_frame), trader.TICKERS)))
    rows = []
    for t in trader.TICKERS:
        df = frames[t]
        if isinstance(df, Exception):
            rows.append({'ticker': t, 'error': f'{type(df).__name__}: {df}'[:200]})
            continue
        # One at a time: next_earnings_date briefly changes yfinance's logger level
        earnings = cached(('earnings', t, str(today)), 6 * 3600, lambda t=t: earnings_lookup(t, today))
        rows.append(signal_row(t, df, live.get(t), today, earnings))
    return {
        'rows':  rows,
        'rules': {'rsi_oversold': trader.PARAMS['rsi_oversold'],
                  'rsi_overbought': trader.PARAMS['rsi_overbought'],
                  'lookback': trader.PARAMS['lookback']},
        'bar_date': max((r['bar_date'] for r in rows if 'bar_date' in r), default=None),
    }


# --- Routes -----------------------------------------------------------------------

@app.get('/')
def index():
    return app.send_static_file('dashboard.html')


@app.get('/api/overview')
def api_overview():
    try:
        client  = get_client()
        account = client.get_account()
        clock   = client.get_clock()
        pv, cash    = float(account.portfolio_value), float(account.cash)
        last_equity = float(account.last_equity or pv)
        stops     = open_trailing_stops(client)
        positions = sorted((position_row(p, stops, pv) for p in client.get_all_positions()),
                           key=lambda p: (p['idle'], -(p['value'] or 0)))
        history = safety.read_history(trader.PORTFOLIO_CSV)
        state   = trader.load_state()
        today   = datetime.now(MARKET_TZ).date()
        last    = history[-1][0] if history else None
        missed  = cached(('missed', last, str(today)), 600,
                         lambda: [str(d) for d in safety.missed_trading_days(client, history, today)])
        start   = trader.STARTING_CAPITAL
        return jsonify({
            'mode':    trading_mode(),
            'idle_ticker': trader.IDLE,
            'market':  {'open': bool(clock.is_open), 'next_open': iso(clock.next_open),
                        'next_close': iso(clock.next_close)},
            'account': {'portfolio_value': num(pv), 'cash': num(cash),
                        'today_change': num(pv - last_equity),
                        'today_change_pct': num((pv / last_equity - 1) * 100) if last_equity else None,
                        'starting_capital': start,
                        'total_pnl': num(pv - start), 'total_pnl_pct': num((pv / start - 1) * 100)},
            'allocation': allocation(positions, cash),
            'positions':  positions,
            'risk':       risk_status(pv, history, state, positions),
            'schedule':   schedule_info(datetime.now()) | {'missed_days': missed},
            'runs':    recent_runs(sorted((e for e in map(parse_log_line, log_lines()) if e),
                                          key=lambda e: e['time'])),
            'equity':  equity_curve(history),
            'trades':  cached('trades', 300, lambda: trade_summary(client)),
        })
    except Exception as e:
        app.logger.exception('overview failed')
        return jsonify({'error': f'{type(e).__name__}: {e}'}), 500


@app.get('/api/signals')
def api_signals():
    try:
        return jsonify(cached('signals', 300, build_signals))
    except Exception as e:
        app.logger.exception('signals failed')
        return jsonify({'error': f'{type(e).__name__}: {e}'}), 500


@app.post('/api/run')
def api_run():
    if not from_own_page():
        abort(403)
    dry = (request.get_json(silent=True) or {}).get('dry', True) is not False
    cmd = [sys.executable, os.path.join(BASE_DIR, 'trader.py')] + (['--dry-run'] if dry else [])
    log_path = os.path.join(DATA_DIR, 'trades.log')
    before = os.path.getsize(log_path) if os.path.exists(log_path) else 0
    # No timeout: killing a run can land between cancelling a stop and selling. Its own
    # network timeouts and retry limit already bound how long it takes.
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=BASE_DIR)
    output = result.stdout + result.stderr
    if not dry:
        # A real run logs to trades.log only; show what it just wrote
        try:
            with open(log_path, errors='replace') as f:
                if os.path.getsize(log_path) >= before:
                    f.seek(before)
                output = f.read() + output
        except OSError:
            pass
    with _cache_lock:
        _cache.clear()                     # positions and signals may have changed
    return jsonify({'ok': result.returncode == 0, 'dry': dry, 'output': output})


import crypto_dashboard   # noqa: E402  the /crypto page, sharing this app's cache and guards
crypto_dashboard.register(app, cached=cached, num=num, parse_log_line=parse_log_line,
                          recent_runs=recent_runs, from_own_page=from_own_page)
import memecoin_dashboard  # noqa: E402  the /memecoins page (watch only)
memecoin_dashboard.register(app, cached=cached, num=num)


if __name__ == '__main__':
    url = f'http://localhost:{PORT}'
    if os.getenv('DASHBOARD_BACKGROUND') == '1':   # kept running by launchd (install_dashboard.sh)
        logging.getLogger('werkzeug').setLevel(logging.WARNING)   # no log line per page refresh
    elif HOST == '127.0.0.1':   # started by hand on a desktop, not in a container
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    print(f"Dashboard running at {url}  —  press Ctrl+C to stop")
    import memecoins
    memecoins.start()                  # the Memecoins page's scanner listens while the dashboard runs
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False, threaded=True)
