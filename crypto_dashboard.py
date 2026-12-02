"""The dashboard's crypto page (/crypto): the risky crypto bot and the 15-minute BTC call.

Coin prices, signals and the prediction need no API keys, so the page is useful before
the crypto bot's own paper account exists; its account panels appear once
CRYPTO_ALPACA_API_KEY / CRYPTO_ALPACA_SECRET_KEY are in .env.

While the page is open it also records the 15-minute calls (the same files and lock as
the scheduled btc_predict job, so a call is never recorded twice).
"""
import glob
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, jsonify, request

import btc_predict
import crypto_bot as cb
import crypto_strategy as strat
from common import BASE_DIR
from safety import loss_metrics, read_history

bp = Blueprint('crypto', __name__)
_helpers = {}
COIN_LINE = re.compile(r'^[A-Z]+/USD \| \$')          # per-coin detail lines; the signals table shows them


def register(app, cached, num, parse_log_line, recent_runs, from_own_page):
    """Attach the page to the dashboard app, sharing its cache, guards and log parser."""
    _helpers.update(cached=cached, num=num, parse_log_line=parse_log_line,
                    recent_runs=recent_runs, from_own_page=from_own_page)
    app.register_blueprint(bp)


def _num(x, digits=2):
    return _helpers['num'](x, digits)


# --- The crypto bot's account ----------------------------------------------------------

def account_data():
    key, secret = os.getenv('CRYPTO_ALPACA_API_KEY'), os.getenv('CRYPTO_ALPACA_SECRET_KEY')
    if not (key and secret):
        return {'configured': False, 'budget': cb.BUDGET}
    client = cb.get_trading_client(key, secret)
    account = client.get_account()
    if not str(account.account_number).upper().startswith('PA'):
        return {'configured': True, 'error': 'the crypto keys belong to a live account; the crypto bot only trades paper'}
    state = cb.load_state()
    total = float(account.equity)
    reserve = state.get('reserve')
    reserve = max(0.0, total - cb.BUDGET) if reserve is None else reserve
    equity = total - reserve
    cash = max(0.0, min(float(account.cash), float(account.non_marginable_buying_power or account.cash)) - reserve)

    positions = []
    for p in client.get_all_positions():
        price, entry = float(p.current_price), float(p.avg_entry_price)
        positions.append({
            'symbol': p.symbol[:-3] + '/USD' if p.symbol.endswith('USD') else p.symbol,
            'qty': _num(p.qty, 8), 'entry': _num(entry, 6), 'price': _num(price, 6),
            'value': _num(p.market_value), 'pnl': _num(p.unrealized_pl), 'pnl_pct': _num((price / entry - 1) * 100),
        })

    history = read_history(cb.HISTORY_CSV)
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M')
    older = [v for d, v in history if d <= day_ago]
    ref = older[-1] if older else (history[0][1] if history else None)
    m = loss_metrics(equity, history, state.get('peak_since'))
    return {
        'configured': True, 'budget': cb.BUDGET, 'equity': _num(equity), 'cash': _num(cash),
        'pnl': _num(equity - cb.BUDGET), 'pnl_pct': _num((equity / cb.BUDGET - 1) * 100),
        'positions': sorted(positions, key=lambda p: -(p['value'] or 0)),
        'trend': state.get('trend'), 'coin': cb.COIN,
        'halted': cb.halt_reason(),
        'day_change_pct': _num((equity / ref - 1) * 100) if ref else None,
        'drawdown_pct': _num(m['drawdown_pct']), 'peak': _num(m['peak']),
        'limits': {'daily': cb.SAFETY['max_daily_loss_pct'], 'drawdown': cb.SAFETY['max_drawdown_pct']},
        'history': [{'t': d, 'v': v} for d, v in history[-24 * 90:]],
    }


# --- The Bitcoin rule (no keys needed) ----------------------------------------------------

def signals_data():
    """Where the coin stands against its average: what the rule says now, and a year of both lines."""
    now = datetime.now(timezone.utc)
    data_client = cb.get_data_client()
    trend = strat.trend_frame(cb.load_daily(data_client, cb.COIN, now, cb.TREND_DAYS + 400), cb.TREND_DAYS)
    if trend.empty:
        raise ValueError(f'not enough daily {cb.COIN} bars for a {cb.TREND_DAYS}-day average')
    last, year = trend.iloc[-1], trend.iloc[-365::3]
    try:
        price = cb.latest_prices(data_client, [cb.COIN]).get(cb.COIN)
    except Exception:
        price = None
    return {'coin': cb.COIN, 'days': cb.TREND_DAYS, 'day': f'{trend.index[-1]:%Y-%m-%d}',
            'close': _num(last['close']), 'average': _num(last['average']), 'hold': bool(last['hold']),
            'gap_pct': _num((last['close'] / last['average'] - 1) * 100),
            'price': _num(price), 'live_gap_pct': _num((price / last['average'] - 1) * 100) if price else None,
            'closes': [_num(v) for v in year['close']], 'averages': [_num(v) for v in year['average']]}


# --- The 15-minute Bitcoin call ----------------------------------------------------------

def prediction_data():
    now = datetime.now(timezone.utc)
    result = btc_predict.update(now)
    rows = result['rows']
    try:
        live = cb.reference_price('BTC/USD')                   # Coinbase, like the candles
    except Exception:
        live = None
    stats = {label: btc_predict.accuracy(rows, since.isoformat() if since else None)
             for label, since in (('day', now - timedelta(days=1)), ('week', now - timedelta(days=7)),
                                  ('all', None))}
    return {
        'window_start': result['window'].isoformat(),
        'window_end': (result['window'] + btc_predict.WINDOW).isoformat(),
        'current': result['current'], 'ready': result['ready'],
        'live_price': live, 'now': now.isoformat(),
        'stats': stats,
        'bets': btc_predict.bet_summary(rows),
        'recent': rows[-48:],
        'confident_pct': btc_predict.CFG['confident_pct'],
    }


# --- Runs log -----------------------------------------------------------------------------

def crypto_runs():
    paths = sorted(glob.glob(cb.LOG_FILE + '*'), key=os.path.getmtime)
    lines = []
    for path in paths[-3:]:
        try:
            with open(path, errors='replace') as f:
                lines += f.read().splitlines()
        except OSError:
            continue
    entries = sorted((e for e in map(_helpers['parse_log_line'], dict.fromkeys(lines[-3000:]))
                      if e and not e['msg'].startswith('Next crypto run')),   # Docker --loop's between-run line
                     key=lambda e: e['time'])
    runs = _helpers['recent_runs'](entries)
    for run in runs:
        run['lines'] = [l for l in run['lines'] if not COIN_LINE.match(l['msg'])]
    return runs


# --- Routes --------------------------------------------------------------------------------

def _json(fn):
    try:
        return jsonify(fn())
    except Exception as e:
        return jsonify({'error': f'{type(e).__name__}: {e}'}), 500


@bp.get('/crypto')
def page():
    from flask import current_app
    return current_app.send_static_file('crypto.html')


@bp.get('/api/crypto/account')
def api_account():
    return _json(lambda: _helpers['cached']('crypto-account', 30, account_data) | {'runs': crypto_runs()})


@bp.get('/api/crypto/signals')
def api_signals():
    return _json(lambda: _helpers['cached']('crypto-signals', 300, signals_data))


@bp.get('/api/crypto/prediction')
def api_prediction():
    return _json(prediction_data)


@bp.post('/api/crypto/run')
def api_run():
    if not _helpers['from_own_page']():
        abort(403)
    dry = (request.get_json(silent=True) or {}).get('dry', True) is not False
    cmd = [sys.executable, os.path.join(BASE_DIR, 'crypto_bot.py')] + (['--dry-run'] if dry else [])
    # No timeout: killing a run mid-order can leave a coin without its stop (see dashboard.py)
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=BASE_DIR,
                            env=dict(os.environ, LOG_TO_STDOUT='1'))
    return jsonify({'ok': result.returncode == 0, 'dry': dry, 'output': result.stdout + result.stderr})
