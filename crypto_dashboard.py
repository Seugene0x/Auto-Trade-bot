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
import time
from datetime import datetime, timedelta, timezone

import requests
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

    stops = cb.open_stops(client)
    positions = []
    for p in client.get_all_positions():
        sym = cb.pair(p.symbol)
        if not sym:
            continue
        broker_stop = max((float(o.stop_price) for o in stops.get(sym, []) if o.stop_price), default=None)
        price, entry = float(p.current_price), float(p.avg_entry_price)
        positions.append({
            'symbol': sym, 'qty': _num(p.qty, 8), 'entry': _num(entry, 6), 'price': _num(price, 6),
            'value': _num(p.market_value), 'pnl': _num(p.unrealized_pl),
            'pnl_pct': _num((price / entry - 1) * 100), 'stop': _num(broker_stop, 6),
            'room_to_stop_pct': _num((price - broker_stop) / price * 100, 1) if broker_stop else None,
            'protected': broker_stop is not None,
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
        'max_positions': cb.CFG['max_positions'],
        'halted': cb.halt_reason(),
        'day_change_pct': _num((equity / ref - 1) * 100) if ref else None,
        'drawdown_pct': _num(m['drawdown_pct']), 'peak': _num(m['peak']),
        'limits': {'daily': cb.SAFETY['max_daily_loss_pct'], 'drawdown': cb.SAFETY['max_drawdown_pct']},
        'history': [{'t': d, 'v': v} for d, v in history[-24 * 90:]],
    }


# --- Coin signals (no keys needed) --------------------------------------------------------

def signals_data():
    now = datetime.now(timezone.utc)
    data_client = cb.get_data_client()
    bars = cb.load_bars(data_client, cb.SYMBOLS, now - timedelta(hours=cb.HISTORY_HOURS), now)
    try:
        prices = cb.latest_prices(data_client, cb.SYMBOLS)
    except Exception:
        prices = {}
    cfg, rows = cb.CFG, []
    for sym in cb.SYMBOLS:
        df = bars.get(sym)
        if df is None or len(df) < cfg['ema_slow_hours'] + 2:
            rows.append({'symbol': sym, 'error': 'not enough hourly history yet'})
            continue
        f = strat.add_signals(df, cfg)
        r = f.iloc[-1]
        price = prices.get(sym, float(r['Close']))
        day_ago = f['Close'].iloc[-25] if len(f) > 25 else f['Close'].iloc[0]
        spark = f['Close'].iloc[-24 * 20::4]                   # 20 days, every 4 hours
        rows.append({
            'symbol': sym, 'price': _num(price, 8), 'change_24h': _num((price / day_ago - 1) * 100),
            'bar_time': f.index[-1].isoformat(),
            'breakout_level': _num(r['breakout_level'], 8),
            'to_breakout_pct': _num((r['breakout_level'] / price - 1) * 100),
            'above_slow': bool(r['Close'] > r['ema_slow']),
            'slow_gap_pct': _num((r['Close'] / r['ema_slow'] - 1) * 100),
            'fast_above_slow': bool(r['ema_fast'] > r['ema_slow']),
            'exit_level': _num(r['exit_level'], 8),
            'above_exit_pct': _num((r['Close'] / r['exit_level'] - 1) * 100),
            'stop_pct': _num(cfg['atr_stop_multiple'] * r['atr'] / price * 100, 1),
            'signal': 'sell' if r['sell'] else 'buy' if r['buy'] else 'none',
            'spark': [_num(v, 8) for v in spark],
        })
    return {'rows': rows, 'rules': {'breakout_days': cfg['breakout_hours'] // 24,
                                    'exit_days': cfg['exit_hours'] // 24,
                                    'slow_days': round(cfg['ema_slow_hours'] / 24),
                                    'fast_days': round(cfg['ema_fast_hours'] / 24)}}


# --- Watch-only coins: shown, never traded ------------------------------------------------

DEXSCREENER = 'https://api.dexscreener.com'
NEW_MIN_LIQUIDITY = 50_000               # below this a brand-new coin is mostly a lottery ticket or a scam
NEW_MAX_AGE = timedelta(days=7)
SAFE_PART = re.compile(r'[A-Za-z0-9_-]{1,100}')   # chain and pair IDs come from a third party: check before linking


def watch_data():
    """Alpaca's other memecoins (`watch_only` in crypto_config.json) and the newest coins on
    DexScreener with real money behind them. Each half fails on its own."""
    out = {'min_liquidity': NEW_MIN_LIQUIDITY}
    for key, fn in (('alpaca', alpaca_watch), ('new', new_coins)):
        try:
            out[key] = fn()
        except Exception as e:
            out[key + '_error'] = f'{type(e).__name__}: {e}'
    return out


def alpaca_watch():
    symbols = cb.CFG.get('watch_only', [])
    now = datetime.now(timezone.utc)
    bars = cb.load_bars(cb.get_data_client(), symbols, now - timedelta(hours=7 * 24 + 1), now) if symbols else {}
    rows = []
    for sym in symbols:
        c = bars[sym]['Close'] if sym in bars else []
        if len(c) < 25:
            rows.append({'symbol': sym, 'error': 'no recent prices on Alpaca'})
            continue
        last = float(c.iloc[-1])
        rows.append({'symbol': sym, 'price': _num(last, 10), 'change_24h': _num((last / c.iloc[-25] - 1) * 100),
                     'change_7d': _num((last / c.iloc[0] - 1) * 100), 'spark': [_num(v, 10) for v in c.iloc[::4]]})
    return rows


def new_coins():
    """The newest DexScreener token profiles (creators pay for these, so they're ads, not picks),
    each priced from its most-traded pair, keeping those with NEW_MIN_LIQUIDITY and under a week old."""
    def get(path):
        r = requests.get(DEXSCREENER + path, timeout=10, headers={'User-Agent': 'trading-bot-dashboard/1.0'})
        r.raise_for_status()
        return r.json()

    by_chain = {}
    for p in get('/token-profiles/latest/v1'):
        if SAFE_PART.fullmatch(str(p.get('chainId'))) and SAFE_PART.fullmatch(str(p.get('tokenAddress'))):
            by_chain.setdefault(p['chainId'], []).append(p['tokenAddress'])
    best = {}
    for chain, addresses in by_chain.items():
        for pair in get(f"/tokens/v1/{chain}/{','.join(addresses[:30])}"):
            key = (chain, pair['baseToken']['address'])
            if (pair.get('liquidity') or {}).get('usd', 0) > (best.get(key, {}).get('liquidity') or {}).get('usd', -1):
                best[key] = pair
    now_ms, rows = time.time() * 1000, []
    for (chain, _), p in best.items():
        liquidity, age_ms = (p.get('liquidity') or {}).get('usd') or 0, now_ms - (p.get('pairCreatedAt') or 0)
        if liquidity < NEW_MIN_LIQUIDITY or age_ms > NEW_MAX_AGE.total_seconds() * 1000 \
                or not SAFE_PART.fullmatch(str(p.get('pairAddress'))):
            continue
        rows.append({'symbol': str(p['baseToken'].get('symbol', '?'))[:20], 'name': str(p['baseToken'].get('name', ''))[:40],
                     'chain': chain, 'age_hours': round(age_ms / 3.6e6, 1), 'price': _num(float(p.get('priceUsd') or 0), 10),
                     'change_24h': _num((p.get('priceChange') or {}).get('h24')), 'liquidity': round(liquidity),
                     'market_cap': p.get('marketCap'), 'url': f"https://dexscreener.com/{chain}/{p['pairAddress']}"})
    return sorted(rows, key=lambda r: r['age_hours'])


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
    entries = sorted((e for e in map(_helpers['parse_log_line'], dict.fromkeys(lines[-3000:])) if e),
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


@bp.get('/api/crypto/watch')
def api_watch():
    return _json(lambda: _helpers['cached']('crypto-watch', 300, watch_data))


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
