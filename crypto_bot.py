"""The risky crypto bot: hourly breakout trades with a $10,000 slice of paper money.

Runs on its OWN Alpaca paper account, completely apart from the stock bot:
  - its own keys (CRYPTO_ALPACA_API_KEY / CRYPTO_ALPACA_SECRET_KEY), and it refuses
    the stock bot's keys, a live account, or the stock bot's account
  - its own files under DATA_DIR/crypto_data/, its own limits in crypto_config.json
  - paper only: there is deliberately no live mode

Every 30 minutes (at :05 and :35, `run_minutes` in crypto_config.json) it:
  1. reports stops that filled at Alpaca since the last run
  2. checks the halt switch and its own circuit breakers (24-hour loss, drawdown)
  3. computes the breakout signals on completed hourly bars (crypto_strategy.py)
  4. manages each position: trails the stop up, exits on a breakdown, and keeps a
     stop-limit order at Alpaca (crypto has no trailing-stop order type)
  5. buys the strongest new breakouts, sized so hitting the stop loses 2% of the budget.
     Each hourly bar's buy signals are decided once: the :35 run sees the same bar as
     the :05 run, so it re-checks stops and prices but doesn't buy on that bar again

python crypto_bot.py               one run (launchd runs this every 30 minutes)
python crypto_bot.py --dry-run     show what it would do: no orders, no files, no alerts
python crypto_bot.py --loop        run every 30 minutes forever (Docker)
python crypto_bot.py --backtest    replay the rules on past hourly bars
python crypto_bot.py --status | --halt "reason" | --resume
"""
import argparse
import csv
import fcntl
import json
import logging
import logging.handlers
import math
import os
import sys
import time
import traceback
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal

import pandas as pd
import requests

import crypto_strategy as strat
import network
from common import BASE_DIR, DATA_DIR
from safety import loss_metrics, read_history

with open(os.path.join(BASE_DIR, 'crypto_config.json')) as f:
    CFG = json.load(f)
SAFETY  = CFG['safety']
SYMBOLS = CFG['symbols']
BUDGET  = float(CFG['budget_usd'])

FILES_DIR   = os.path.join(DATA_DIR, 'crypto_data')
STATE_FILE  = os.path.join(FILES_DIR, 'state.json')
HISTORY_CSV = os.path.join(FILES_DIR, 'history.csv')
LOG_FILE    = os.path.join(FILES_DIR, 'crypto.log')
HALT_FILE   = os.path.join(FILES_DIR, 'HALT')
LOCK_FILE   = os.path.join(FILES_DIR, '.lock')
HISTORY_HOURS = CFG['ema_slow_hours'] * 2 + 48        # enough bars to warm the indicators up

DRY_RUN = False
log = logging.getLogger('crypto')


class SafetyError(RuntimeError):
    """A condition under which the crypto bot must not run."""


# --- Setup ----------------------------------------------------------------------

def setup_logging():
    log.setLevel(logging.INFO)
    log.propagate = False
    fmt = logging.Formatter('%(asctime)s | %(levelname)s | %(message)s')
    if not DRY_RUN:
        os.makedirs(FILES_DIR, exist_ok=True)
        handler = logging.handlers.TimedRotatingFileHandler(LOG_FILE, when='midnight', backupCount=14)
        handler.setFormatter(fmt)
        log.addHandler(handler)
    if DRY_RUN or sys.stderr.isatty() or os.getenv('LOG_TO_STDOUT'):
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        log.addHandler(stream)


def credentials():
    """(key, secret, borrowed). The crypto bot needs its own paper account's keys.

    A dry run without them borrows the stock bot's paper keys read-only, so the
    rules can be tried before the second account exists. A real run never does.
    """
    key, secret = os.getenv('CRYPTO_ALPACA_API_KEY'), os.getenv('CRYPTO_ALPACA_SECRET_KEY')
    stock_keys = {os.getenv('ALPACA_API_KEY'), os.getenv('ALPACA_LIVE_API_KEY')} - {None}
    if key and secret:
        if key in stock_keys:
            raise SafetyError("CRYPTO_ALPACA_API_KEY is the stock bot's key. Create a second Alpaca "
                              "paper account for the crypto bot (see README) and use its keys.")
        return key, secret, False
    if DRY_RUN and os.getenv('ALPACA_API_KEY'):
        return os.getenv('ALPACA_API_KEY'), os.getenv('ALPACA_SECRET_KEY'), True
    raise SafetyError('CRYPTO_ALPACA_API_KEY / CRYPTO_ALPACA_SECRET_KEY are not set in .env. '
                      'The crypto bot runs on its own Alpaca paper account (see README).')


def get_trading_client(key, secret):
    from alpaca.trading.client import TradingClient
    return network.safe_client(TradingClient(key, secret, paper=True))   # paper only, always


def get_data_client(key=None, secret=None):
    from alpaca.data.historical import CryptoHistoricalDataClient
    return network.safe_client(CryptoHistoricalDataClient(key, secret))


def check_account(account):
    if not str(account.account_number).upper().startswith('PA'):
        raise SafetyError('these keys belong to a LIVE account; the crypto bot only trades paper money')
    if account.trading_blocked or account.account_blocked:
        raise SafetyError('Alpaca reports this account as blocked from trading')
    status = getattr(account, 'crypto_status', None)
    if status is not None and str(getattr(status, 'value', status)).upper() != 'ACTIVE':
        raise SafetyError(f'crypto trading is not enabled on this account (status {status})')


def ensure_separate_account(account, state):
    """Refuse to trade the stock bot's account, checked once and remembered."""
    if state.get('verified_account') == str(account.id) or not os.getenv('ALPACA_API_KEY'):
        return
    stock = get_trading_client(os.getenv('ALPACA_API_KEY'), os.getenv('ALPACA_SECRET_KEY')).get_account()
    if str(stock.id) == str(account.id):
        raise SafetyError("the crypto keys open the stock bot's account; use a second paper account")
    state['verified_account'] = str(account.id)


# --- Files ------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    if DRY_RUN:
        return
    os.makedirs(FILES_DIR, exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=2, default=str)
    os.replace(tmp, STATE_FILE)


def record_snapshot(when, equity, cash, positions):
    if DRY_RUN:
        return
    os.makedirs(FILES_DIR, exist_ok=True)
    new = not os.path.exists(HISTORY_CSV)
    with open(HISTORY_CSV, 'a', newline='') as f:
        w = csv.DictWriter(f, fieldnames=['date', 'portfolio_value', 'cash', 'positions'])
        if new:
            w.writeheader()
        w.writerow({'date': when.strftime('%Y-%m-%dT%H:%M'), 'portfolio_value': round(equity, 2),
                    'cash': round(cash, 2), 'positions': positions})


def halt_reason():
    try:
        with open(HALT_FILE) as f:
            return f.read().strip() or 'halted manually'
    except FileNotFoundError:
        return None


def halt(reason):
    os.makedirs(FILES_DIR, exist_ok=True)
    with open(HALT_FILE, 'w') as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M} — {reason}\n")


@contextmanager
def run_lock():
    os.makedirs(FILES_DIR, exist_ok=True)
    f = open(LOCK_FILE, 'w')
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SafetyError('another crypto_bot.py run is already in progress') from None
        yield
    finally:
        f.close()


# --- Alerts -------------------------------------------------------------------------

def notify(title, fields, color=0x9B59B6):
    url = os.getenv('CRYPTO_DISCORD_WEBHOOK_URL') or os.getenv('DISCORD_WEBHOOK_URL')
    if DRY_RUN or not url:
        return
    embed = {'embeds': [{'title': f'Crypto bot: {title}', 'color': color,
                         'fields': [{'name': k, 'value': str(v), 'inline': len(str(v)) <= 40}
                                    for k, v in fields.items()],
                         'footer': {'text': datetime.now().strftime('%B %d, %Y at %I:%M %p')}}]}
    try:
        requests.post(url, json=embed, timeout=5).raise_for_status()
    except requests.RequestException as e:
        log.warning(f"Discord notification '{title}' failed: {network.describe(e)}")   # never the URL


def heartbeat(status='success', message=''):
    """Ping CRYPTO_HEALTHCHECK_URL (every run, separate from the stock bot's check)."""
    url = os.getenv('CRYPTO_HEALTHCHECK_URL')
    if DRY_RUN or not url:
        return
    suffix = {'start': '/start', 'success': '', 'fail': '/fail'}[status]
    try:
        requests.post(url.rstrip('/') + suffix, data=message[-10_000:].encode(), timeout=10).raise_for_status()
    except requests.RequestException as e:
        log.warning(f"Heartbeat ping ({status}) failed: {network.describe(e)}")


# --- Market data ------------------------------------------------------------------

def load_bars(data_client, symbols, start, end=None):
    """Completed hourly bars per symbol: {symbol: DataFrame(Open, High, Low, Close, Volume)}."""
    from alpaca.data.requests import CryptoBarsRequest
    from alpaca.data.timeframe import TimeFrame
    end = end or datetime.now(timezone.utc)
    df = data_client.get_crypto_bars(CryptoBarsRequest(
        symbol_or_symbols=list(symbols), timeframe=TimeFrame.Hour, start=start, end=end)).df
    out = {}
    if df.empty:
        return out
    cutoff = pd.Timestamp(end) - pd.Timedelta(hours=1)    # a bar stamped HH:00 closes at HH+1:00
    for sym in symbols:
        if sym not in df.index.get_level_values('symbol'):
            continue
        d = df.xs(sym, level='symbol').rename(columns=str.capitalize)[['Open', 'High', 'Low', 'Close', 'Volume']]
        d = d[~d.index.duplicated()].sort_index()
        out[sym] = d[d.index <= cutoff]
    return out


def latest_signals(bars):
    """The last completed bar's signals per symbol, as plain dicts."""
    rows = {}
    for sym, df in bars.items():
        if len(df) < CFG['ema_slow_hours'] + 2:
            continue
        frame = strat.add_signals(df, CFG)
        row = frame.iloc[-1].to_dict()
        row['bar_time'] = frame.index[-1].to_pydatetime()
        rows[sym] = row
    return rows


def latest_prices(data_client, symbols):
    """Mid of the latest bid/ask (always fresh, unlike thin coins' last trade)."""
    from alpaca.data.requests import CryptoLatestQuoteRequest
    quotes = data_client.get_crypto_latest_quote(CryptoLatestQuoteRequest(symbol_or_symbols=list(symbols)))
    prices = {}
    for sym, q in quotes.items():
        bid, ask = float(q.bid_price or 0), float(q.ask_price or 0)
        if bid > 0 and ask > 0:
            prices[sym] = (bid + ask) / 2
    return prices


def reference_price(symbol):
    """Independent check from Coinbase's public ticker (no key needed)."""
    base = symbol.split('/')[0]
    r = requests.get(f'https://api.exchange.coinbase.com/products/{base}-USD/ticker', timeout=10,
                     headers={'User-Agent': 'trading-bot-price-check/1.0'})
    r.raise_for_status()
    return float(r.json()['price'])


def tradable_assets(client):
    from alpaca.trading.enums import AssetClass, AssetStatus
    from alpaca.trading.requests import GetAssetsRequest
    assets = client.get_all_assets(GetAssetsRequest(asset_class=AssetClass.CRYPTO, status=AssetStatus.ACTIVE))
    return {a.symbol: a for a in assets if a.tradable}


def watch_new_coins(assets, state):
    """Alert once when Alpaca starts listing a coin the bot has never seen. The bot never
    trades it on its own: backtest it first, then add it to `symbols` in crypto_config.json."""
    coins = {s for s in assets if s.endswith('/USD')}
    known = state.get('known_coins')
    new = sorted(coins - set(known)) if known is not None else []   # the first run just learns the list
    if new:
        log.info(f"New on Alpaca: {', '.join(new)}")
        notify('new coin on Alpaca', {'Coins': ', '.join(new),
                                      'Before trading it': 'python crypto_bot.py --backtest, then add it to symbols'},
               color=0x3498DB)
    state['known_coins'] = sorted(coins | set(known or ()))


# --- Orders -----------------------------------------------------------------------------

FINAL = {'filled', 'canceled', 'expired', 'rejected', 'replaced', 'done_for_day'}


def status_of(order):
    return str(getattr(order.status, 'value', order.status)).lower()


def wait_for_order(client, order_id, timeout=30):
    deadline = time.monotonic() + timeout
    order = client.get_order_by_id(order_id)
    while status_of(order) not in FINAL and time.monotonic() < deadline:
        time.sleep(1)
        order = client.get_order_by_id(order_id)
    return order


def floor_qty(qty, asset):
    step = Decimal(str(asset.min_trade_increment or '0.000000001'))
    return float((Decimal(str(qty)) / step).to_integral_value(ROUND_DOWN) * step)


def round_price(price, asset):
    """About 8 significant digits, on the asset's price grid."""
    decimals = min(9, max(2, 8 - int(math.floor(math.log10(price)))))
    step = Decimal(str(asset.price_increment or '0.000000001'))
    value = Decimal(str(round(price, decimals)))
    return float((value / step).to_integral_value(ROUND_DOWN) * step)


def pair(position_symbol):
    """Alpaca reports positions as 'BTCUSD' but trades 'BTC/USD'."""
    return {s.replace('/', ''): s for s in SYMBOLS}.get(position_symbol)


def open_stops(client):
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=SYMBOLS, limit=500))
    by_symbol = {}
    for o in orders:
        if str(getattr(o.type, 'value', o.type)) == 'stop_limit' and str(getattr(o.side, 'value', o.side)) == 'sell':
            by_symbol.setdefault(o.symbol, []).append(o)
    return by_symbol


def cancel_all(client, orders):
    for o in orders:
        try:
            client.cancel_order_by_id(o.id)
        except Exception as e:
            log.warning(f"{o.symbol}: could not cancel order {o.id} ({e})")
    for o in orders:
        wait_for_order(client, o.id, timeout=15)


def place_stop(client, symbol, qty, stop, asset):
    from alpaca.trading.enums import OrderSide, TimeInForce
    from alpaca.trading.requests import StopLimitOrderRequest
    stop_px  = round_price(stop, asset)
    limit_px = round_price(stop * (1 - CFG['stop_limit_gap_pct'] / 100), asset)
    order = client.submit_order(StopLimitOrderRequest(
        symbol=symbol, qty=floor_qty(qty, asset), side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
        stop_price=stop_px, limit_price=limit_px))
    log.info(f"{symbol}: stop at ${stop_px:,.6g} (limit ${limit_px:,.6g}) for {qty:.6g} | ID {order.id}")
    return order


def market_order(client, symbol, side, qty=None, notional=None):
    from alpaca.trading.enums import TimeInForce
    from alpaca.trading.requests import MarketOrderRequest
    order = client.submit_order(MarketOrderRequest(symbol=symbol, qty=qty, notional=notional, side=side,
                                                   time_in_force=TimeInForce.GTC))
    return wait_for_order(client, order.id)


def held_qty(client, symbol):
    try:
        p = client.get_open_position(symbol.replace('/', ''))
    except Exception:
        return 0.0
    return float(p.qty)


# --- Circuit breakers -----------------------------------------------------------------

def loss_breach(equity, history, peak_since, now):
    """Reason if the 24-hour loss or the drawdown limit is breached, else None."""
    day_ago = (now - timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M')
    older = [v for d, v in history if d <= day_ago]
    ref = older[-1] if older else (history[0][1] if history else None)
    if ref:
        change = (equity / ref - 1) * 100
        if change <= -SAFETY['max_daily_loss_pct']:
            return f"down {change:.1f}% in 24 hours (limit -{SAFETY['max_daily_loss_pct']}%)"
    dd = loss_metrics(equity, history, peak_since)['drawdown_pct']
    if dd <= -SAFETY['max_drawdown_pct']:
        return f"{dd:.1f}% below its peak (limit -{SAFETY['max_drawdown_pct']}%)"
    return None


# --- The run ----------------------------------------------------------------------------

def report_filled_stops(client, state):
    from alpaca.trading.enums import QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest
    orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=SYMBOLS, limit=200))
    seen = set(state.get('notified_stops', []))
    for o in orders:
        if not (str(getattr(o.type, 'value', o.type)) == 'stop_limit' and status_of(o) == 'filled'):
            continue
        if str(o.id) in seen:
            continue
        seen.add(str(o.id))
        px, qty = float(o.filled_avg_price or 0), float(o.filled_qty or 0)
        entry = state.get('positions', {}).get(o.symbol, {}).get('entry')
        fields = {'Coin': o.symbol, 'Exit': f'${px:,.6g}', 'Quantity': f'{qty:.6g}'}
        if entry:
            fields['P&L'] = f'${(px - entry) * qty:+,.2f} ({(px / entry - 1) * 100:+.1f}%)'
        log.info(f"STOP filled at Alpaca: {o.symbol} {qty:.6g} @ ${px:,.6g}")
        notify('stop filled', fields, color=0xd29922)
    state['notified_stops'] = sorted(seen)[-200:]


def manage_position(client, sym, qty, row, price, stops, state, asset):
    """Trail the stop, exit on a breakdown or a blown stop, and keep a stop order at Alpaca.
    Returns the dollars freed if the position was sold."""
    from alpaca.trading.enums import OrderSide
    st = state['positions'].setdefault(sym, {
        'entry': price, 'highest': price, 'opened': datetime.now(timezone.utc).isoformat(),
        'stop': strat.initial_stop(price, row['atr'], CFG) if row else price * 0.9})
    broker_stop = max((float(o.stop_price) for o in stops.get(sym, []) if o.stop_price), default=None)
    if broker_stop:
        st['stop'] = max(st['stop'], broker_stop)          # never loosen what's already at Alpaca
    if row:
        st['highest'] = max(st['highest'], row['Close'])
        st['stop'] = strat.trail_stop(st['stop'], st['highest'], row['atr'], CFG)

    why = None
    if price is not None and price <= st['stop']:
        why = f"price ${price:,.6g} is below the stop ${st['stop']:,.6g} (the stop-limit didn't fill)"
    elif row and row['sell']:
        why = f"closed below its {CFG['exit_hours']}-hour low"
    if why:
        log.info(f"SELL {sym}: {why}")
        if DRY_RUN:
            log.info(f"[DRY RUN] would cancel the stop and sell {qty:.6g} {sym}")
            return qty * (price or 0)
        cancel_all(client, stops.pop(sym, []))
        qty = held_qty(client, sym)
        order = market_order(client, sym, OrderSide.SELL, qty=floor_qty(qty, asset))
        px = float(order.filled_avg_price or price or 0)
        pnl = (px - st['entry']) * qty
        notify('sold', {'Coin': sym, 'Exit': f'${px:,.6g}', 'Why': why,
                        'P&L': f"${pnl:+,.2f} ({(px / st['entry'] - 1) * 100:+.1f}%)"},
               color=0xf85149 if pnl < 0 else 0x3fb950)
        state['positions'].pop(sym, None)
        return qty * px

    existing = stops.get(sym, [])
    covered = sum(float(o.qty) for o in existing)
    current = max((float(o.stop_price) for o in existing if o.stop_price), default=0.0)
    stale = (not existing or abs(covered - qty) > qty * 1e-6
             or st['stop'] > current * (1 + 0.0025))       # ratchet once it's moved 0.25%+
    if stale:
        if DRY_RUN:
            log.info(f"[DRY RUN] would set {sym}'s stop to ${st['stop']:,.6g} for {qty:.6g}")
            return 0.0
        cancel_all(client, existing)
        stops[sym] = [place_stop(client, sym, held_qty(client, sym), st['stop'], asset)]
    return 0.0


def run():
    from alpaca.trading.enums import OrderSide
    now = datetime.now(timezone.utc)
    key, secret, borrowed = credentials()
    client = network.Retrying(get_trading_client(key, secret), log)     # reads retry, orders don't
    account = client.get_account()
    check_account(account)
    state = load_state()
    state.setdefault('positions', {})
    if borrowed:
        log.warning("No CRYPTO_ALPACA keys yet: this dry run reads the stock bot's paper account, read-only")
    else:
        ensure_separate_account(account, state)
    if state.get('offline') and not DRY_RUN:
        off = state.pop('offline')
        log.warning(f"Back online: {off['skipped']} run(s) stopped for lack of a connection since {off['since']}")
        notify('back online', {'Runs missed': off['skipped'], 'Offline since': off['since']}, color=0xd29922)

    # The bot's slice: whatever is above the budget at the first run stays untouched
    total_equity = float(account.equity)
    total_cash = min(float(account.cash), float(account.non_marginable_buying_power or account.cash))
    reserve = state.get('reserve')
    if reserve is None:
        reserve = max(0.0, total_equity - BUDGET)
        if not (DRY_RUN or borrowed):
            state['reserve'] = reserve
    equity = total_equity - reserve
    cash = max(0.0, total_cash - reserve)
    log.info("=" * 55 + f" [CRYPTO PAPER]" + (" [DRY RUN]" if DRY_RUN else ""))
    log.info(f"Slice: ${equity:,.2f} (budget ${BUDGET:,.0f}) | cash ${cash:,.2f}")

    report_filled_stops(client, state)

    history = read_history(HISTORY_CSV)
    halted = halt_reason()
    breach = loss_breach(equity, history, state.get('peak_since'), now)
    if breach and not halted:
        halted = f'circuit breaker: {breach}'
        log.error(f"CIRCUIT BREAKER — {breach}. New buys halted until `python crypto_bot.py --resume`.")
        if not DRY_RUN:
            halt(halted)
        notify('circuit breaker tripped, new buys halted',
               {'Reason': breach, 'To resume': 'python crypto_bot.py --resume'}, color=0xf85149)
    if halted:
        log.warning(f"HALTED ({halted}) — managing stops and exits only")

    data_client = network.Retrying(get_data_client(key, secret), log)
    assets = tradable_assets(client)
    watch_new_coins(assets, state)
    bars = load_bars(data_client, SYMBOLS, now - timedelta(hours=HISTORY_HOURS), now)
    rows = latest_signals(bars)
    prices = latest_prices(data_client, SYMBOLS)
    max_age = timedelta(hours=SAFETY['max_bar_age_hours'] + 1)
    for sym in list(rows):
        if now - rows[sym]['bar_time'] > max_age:
            log.error(f"{sym}: latest bar is from {rows[sym]['bar_time']:%b %d %H:%M} UTC — stale, not trading it")
            rows.pop(sym)
    for sym, r in rows.items():
        log.info(f"{sym} | ${prices.get(sym, r['Close']):,.6g} | breakout {'yes' if r['breakout'] else 'no'} | "
                 f"uptrend {'yes' if r['uptrend'] else 'no'} | signal {'BUY' if r['buy'] else 'SELL' if r['sell'] else '-'}")

    # --- Positions: trail, exit, protect ---
    positions = {}
    for p in client.get_all_positions():
        sym = pair(p.symbol)
        if sym:
            positions[sym] = float(p.qty)
    for sym in list(state['positions']):
        if sym not in positions:
            state['positions'].pop(sym)                      # sold elsewhere or stopped out
    stops = open_stops(client)
    for sym, qty in positions.items():
        if sym not in assets:
            log.warning(f"{sym}: held but not tradable right now — leaving it")
            continue
        freed = manage_position(client, sym, qty, rows.get(sym), prices.get(sym), stops, state, assets[sym])
        if freed:
            cash += freed
            positions[sym] = 0.0
    held = {s for s, q in positions.items() if q > 0}

    # --- New buys ---
    today = now.strftime('%Y-%m-%d')
    entries = state.setdefault('entries', {})
    for d in [d for d in entries if d != today]:
        entries.pop(d)
    # Each hourly bar's buy signals are decided once, as in the backtest. The half-hour run
    # sees the same completed bar, so without this a coin stopped out at :20 would be
    # bought straight back at :35 on the signal it was already bought on.
    decided = state.setdefault('signal_bars', {})

    def fresh(s):
        return s not in decided or datetime.fromisoformat(decided[s]) < rows[s]['bar_time']

    waiting = [s for s, r in rows.items() if r['buy'] and s not in held and not fresh(s)]
    if waiting:
        log.info(f"Buy signals on {', '.join(waiting)} were already decided on this bar — "
                 f"waiting for the next hourly bar")
    candidates = sorted((s for s, r in rows.items() if r['buy'] and s not in held and s in assets and fresh(s)),
                        key=lambda s: rows[s]['Close'] / rows[s]['breakout_level'], reverse=True)
    if halted and candidates:
        log.info(f"Buy signals on {', '.join(candidates)} but buying is halted")
        candidates = []
    open_risk = sum(max(0.0, positions[s] * (prices.get(s, 0) - state['positions'][s]['stop']))
                    for s in held if s in state['positions'])
    bought = 0
    retry = set()                                        # couldn't check the price: try again next run
    for sym in candidates:
        if len(held) >= CFG['max_positions']:
            log.info(f"BUY signal on {sym} but all {CFG['max_positions']} slots are full")
            break
        if bought >= CFG['max_new_per_run'] or entries.get(today, 0) >= CFG['max_entries_per_day']:
            log.info(f"BUY signal on {sym} but the per-run/per-day entry cap is reached")
            break
        price = prices.get(sym)
        try:
            ref = reference_price(sym)
        except Exception as e:
            log.error(f"{sym}: no Coinbase price to check Alpaca's ({network.describe(e)}) — skipping")
            retry.add(sym)
            continue
        if price is None or abs(price - ref) / ref * 100 > SAFETY['max_price_deviation_pct']:
            log.error(f"{sym}: Alpaca ${price} vs Coinbase ${ref:,.6g} — more than "
                      f"{SAFETY['max_price_deviation_pct']}% apart, skipping")
            retry.add(sym)
            continue
        stop = strat.initial_stop(price, rows[sym]['atr'], CFG)
        dollars, reason = strat.size_position(equity, price, stop, open_risk, cash, CFG)
        min_usd = float(assets[sym].min_order_size or 0) * price * 1.05
        if not reason and dollars < min_usd:
            reason = f"${dollars:,.2f} is under Alpaca's minimum order (${min_usd:,.2f})"
        if reason:
            log.info(f"BUY signal on {sym} skipped: {reason}")
            continue
        log.info(f"BUY {sym}: ${dollars:,.2f} at ~${price:,.6g}, stop ${stop:,.6g} "
                 f"(risking ${dollars * (1 - stop / price):,.2f})")
        bought += 1
        entries[today] = entries.get(today, 0) + 1
        held.add(sym)
        open_risk += dollars * (1 - stop / price)
        cash -= dollars
        if DRY_RUN:
            continue
        order = market_order(client, sym, OrderSide.BUY, notional=round(dollars, 2))
        if status_of(order) != 'filled':
            log.warning(f"{sym}: buy order is {status_of(order)} — the next run protects whatever filled")
            continue
        fill = float(order.filled_avg_price or price)
        stop = strat.initial_stop(fill, rows[sym]['atr'], CFG)
        state['positions'][sym] = {'entry': fill, 'highest': fill, 'stop': stop, 'opened': now.isoformat()}
        try:
            place_stop(client, sym, held_qty(client, sym), stop, assets[sym])
        except Exception as e:
            log.error(f"{sym}: bought but the stop wasn't placed ({e}) — the next run retries")
            notify('stop NOT placed', {'Coin': sym, 'Error': str(e)[:200]}, color=0xf85149)
        notify('bought', {'Coin': sym, 'Spent': f'${dollars:,.2f}', 'Fill': f'${fill:,.6g}',
                          'Stop': f'${stop:,.6g} (trails {CFG["atr_stop_multiple"]}x ATR)'}, color=0x3fb950)
    if not halted:
        for s in rows:
            if s not in retry:
                decided[s] = rows[s]['bar_time'].isoformat()

    # --- Snapshot and daily summary ---
    if not DRY_RUN:
        account = client.get_account()
        equity = float(account.equity) - reserve
        cash = max(0.0, float(account.cash) - reserve)
    record_snapshot(now, equity, cash, len(held))
    ny_today = datetime.now().strftime('%Y-%m-%d')
    if state.get('last_summary') != ny_today and datetime.now().hour >= 9:
        notify('daily summary', {'Slice value': f'${equity:,.2f}',
                                 'P&L': f'${equity - BUDGET:+,.2f} ({(equity / BUDGET - 1) * 100:+.1f}%)',
                                 'Positions': ', '.join(sorted(held)) or 'none',
                                 **({'HALTED': halted} if halted else {})}, color=0x9B59B6)
        if not DRY_RUN:
            state['last_summary'] = ny_today
    save_state(state)
    log.info("=" * 55)


# --- Backtest ---------------------------------------------------------------------------

def backtest(days):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    print(f"Loading {days} days of hourly bars for {len(SYMBOLS)} coins...")
    data = load_bars(network.Retrying(get_data_client(), log), SYMBOLS, start - timedelta(hours=HISTORY_HOURS), now)
    res = strat.simulate(data, CFG, start=pd.Timestamp(start))
    bot = strat.curve_stats(res['equity'])
    btc = strat.curve_stats(strat.buy_and_hold(data, ['BTC/USD'], pd.Timestamp(start), BUDGET))
    basket = strat.curve_stats(strat.buy_and_hold(data, list(data), pd.Timestamp(start), BUDGET))
    t = res['trades']
    print(f"\n{'':22}{'return':>10}{'max drawdown':>15}{'Sharpe':>9}")
    for name, s in (('Crypto bot', bot), ('BTC buy and hold', btc), ('Equal-weight basket', basket)):
        print(f"{name:22}{s['total']:>+9.1f}%{s['maxdd']:>14.1f}%{s['sharpe']:>9.2f}")
    if len(t):
        print(f"\n{len(t)} trades · {(t['pnl'] > 0).mean() * 100:.0f}% winners · average {t['r'].mean():+.2f}R · "
              f"fees and slippage {CFG['fee_pct'] + CFG['slippage_pct']:.2f}% per side")
        print(t.groupby('symbol')['pnl'].agg(['count', 'sum']).round(0).to_string())


# --- CLI ----------------------------------------------------------------------------------

def status():
    state, history = load_state(), read_history(HISTORY_CSV)
    print(f"Budget:      ${BUDGET:,.0f} (paper only)")
    print(f"Halted:      {halt_reason() or 'no'}")
    if history:
        last_date, value = history[-1]
        m = loss_metrics(value, history, state.get('peak_since'))
        print(f"Last run:    {last_date} UTC, slice ${value:,.2f} ({(value / BUDGET - 1) * 100:+.1f}%)")
        print(f"Drawdown:    {m['drawdown_pct']:.1f}% (limit -{SAFETY['max_drawdown_pct']}%)")
    for sym, p in state.get('positions', {}).items():
        print(f"Position:    {sym} entry ${p['entry']:,.6g}, stop ${p['stop']:,.6g}")


class Offline(Exception):
    """The network stayed down through every retry: the run stops, but it isn't a crash."""


def record_offline():
    """Count a run lost to the network. Its own alert can't get out (no connection),
    so the next run that gets through sends a 'back online' alert with the count."""
    state = load_state()
    off = state.setdefault('offline', {'since': datetime.now().strftime('%b %d %I:%M %p'), 'skipped': 0})
    off['skipped'] += 1
    save_state(state)


def run_once():
    if not log.handlers:
        setup_logging()
    try:
        # A dry run writes nothing, so it must not hold the lock and make a real run skip.
        with nullcontext() if DRY_RUN else run_lock():
            heartbeat('start')
            try:
                run()
            except Exception as e:
                if not network.is_transient(e):
                    raise
                record_offline()
                raise Offline(network.describe(e)) from None
        heartbeat('success')
        return 0
    except Offline as e:
        log.error(f"No connection even after retrying ({e}). This run stopped; the next one tries again "
                  f"and re-syncs with Alpaca.")
        heartbeat('fail', f'stopped, no connection: {e}')
        return 1
    except SafetyError as e:
        log.error(f"SAFETY: {e}")
        notify('refused to run', {'Reason': str(e)[:200]}, color=0xf85149)
        heartbeat('fail', f'refused to run: {e}')
        return 1
    except Exception as e:
        log.exception('Crypto bot crashed')
        reason = network.describe(e) if isinstance(e, requests.RequestException) else str(e)[:200]
        notify('crashed', {'Error': reason, 'Action': 'check crypto_data/crypto.log'}, color=0xf85149)
        heartbeat('fail', traceback.format_exc())
        return 1


def next_run(now):
    """The next of `run_minutes` past the hour, strictly after `now`."""
    base = now.replace(second=0, microsecond=0)
    return min(t for t in (base.replace(minute=m) + timedelta(hours=h)
                           for h in (0, 1) for m in CFG['run_minutes']) if t > now)


def loop():
    """Run at each of `run_minutes` past every hour, forever (Docker)."""
    setup_logging()
    while True:
        target = next_run(datetime.now(timezone.utc))
        log.info(f"Next crypto run at {target:%H:%M} UTC")
        time.sleep(max(0.0, (target - datetime.now(timezone.utc)).total_seconds()))
        run_once()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='The risky crypto bot (paper only).')
    parser.add_argument('--dry-run', action='store_true', help='no orders, no files, no alerts')
    parser.add_argument('--loop', action='store_true', help='run every 30 minutes forever (Docker)')
    parser.add_argument('--backtest', action='store_true', help='replay the rules on past hourly bars')
    parser.add_argument('--days', type=int, default=365, help='backtest length in days (default 365)')
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--halt', nargs='?', const='halted manually', metavar='REASON')
    parser.add_argument('--resume', action='store_true', help='clear a halt and reset the drawdown peak')
    args = parser.parse_args()
    DRY_RUN = args.dry_run
    if args.backtest:
        backtest(args.days)
    elif args.status:
        status()
    elif args.halt:
        halt(args.halt)
        print(f"HALTED: {args.halt}. Stops and exits keep working.")
    elif args.resume:
        try:
            os.remove(HALT_FILE)
        except FileNotFoundError:
            pass
        st = load_state()
        st['peak_since'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M')
        save_state(st)
        print('Resumed. Drawdown peak reset to now.')
    elif args.loop:
        loop()
    else:
        sys.exit(run_once())
