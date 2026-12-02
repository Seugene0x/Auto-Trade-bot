"""The crypto bot: a $10,000 slice of paper money in Bitcoin or cash, by one daily rule.

The rule (crypto_strategy.py): hold Bitcoin while its last daily close (UTC) was above its
200-day average (`coin`, `trend_days` in crypto_config.json), otherwise hold cash. About 7
trades a year; no stop orders, because the daily check is the exit.

Runs on its OWN Alpaca paper account, completely apart from the stock bot:
  - its own keys (CRYPTO_ALPACA_API_KEY / CRYPTO_ALPACA_SECRET_KEY), and it refuses
    the stock bot's keys, a live account, or the stock bot's account
  - its own files under DATA_DIR/crypto_data/, its own limits in crypto_config.json
  - paper only: there is deliberately no live mode

Every 30 minutes (at :05 and :35, `run_minutes` in crypto_config.json) it:
  1. checks the halt switch and its own circuit breakers (24-hour loss, drawdown)
  2. reads the last completed daily close and the 200-day average
  3. sells the coin if the rule says cash (always allowed), or buys it with the slice's
     cash if the rule says hold (not while halted, and only after Coinbase confirms
     Alpaca's price). Running every 30 minutes just retries anything that didn't go through

python crypto_bot.py               one run (launchd runs this every 30 minutes)
python crypto_bot.py --dry-run     show what it would do: no orders, no files, no alerts
python crypto_bot.py --loop        run every 30 minutes forever (Docker)
python crypto_bot.py --backtest    replay the rule on Alpaca's past daily bars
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
COIN    = CFG['coin']
TREND_DAYS = CFG['trend_days']
BUDGET  = float(CFG['budget_usd'])

FILES_DIR   = os.path.join(DATA_DIR, 'crypto_data')
STATE_FILE  = os.path.join(FILES_DIR, 'state.json')
HISTORY_CSV = os.path.join(FILES_DIR, 'history.csv')
LOG_FILE    = os.path.join(FILES_DIR, 'crypto.log')
HALT_FILE   = os.path.join(FILES_DIR, 'HALT')
LOCK_FILE   = os.path.join(FILES_DIR, '.lock')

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


def load_daily(data_client, symbol, now, days):
    """Completed daily closes (UTC days) for the last `days` days. A bar stamped D closes at D+1 00:00."""
    from alpaca.data.requests import CryptoBarsRequest
    from alpaca.data.timeframe import TimeFrame
    df = data_client.get_crypto_bars(CryptoBarsRequest(
        symbol_or_symbols=symbol, timeframe=TimeFrame.Day, start=now - timedelta(days=days), end=now)).df
    if df.empty:
        return pd.Series(dtype=float)
    closes = df.xs(symbol, level='symbol')['close']
    closes = closes[~closes.index.duplicated()].sort_index()
    return closes[closes.index + pd.Timedelta(days=1) <= now]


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
    """Alert once when Alpaca starts listing a coin the bot has never seen. The bot only ever
    trades `coin`; a new one can go on the Crypto page's watch list (`watch_only`)."""
    coins = {s for s in assets if s.endswith('/USD')}
    known = state.get('known_coins')
    new = sorted(coins - set(known)) if known is not None else []   # the first run just learns the list
    if new:
        log.info(f"New on Alpaca: {', '.join(new)}")
        notify('new coin on Alpaca', {'Coins': ', '.join(new),
                                      'To watch it': 'add it to watch_only in crypto_config.json'},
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


def market_order(client, symbol, side, qty=None, notional=None):
    from alpaca.trading.enums import TimeInForce
    from alpaca.trading.requests import MarketOrderRequest
    order = client.submit_order(MarketOrderRequest(symbol=symbol, qty=qty, notional=notional, side=side,
                                                   time_in_force=TimeInForce.GTC))
    return wait_for_order(client, order.id)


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

def run():
    from alpaca.trading.enums import OrderSide
    now = datetime.now(timezone.utc)
    key, secret, borrowed = credentials()
    client = network.Retrying(get_trading_client(key, secret), log)     # reads retry, orders don't
    account = client.get_account()
    check_account(account)
    state = load_state()
    for old in ('positions', 'entries', 'signal_bars', 'notified_stops'):   # the breakout rules' memory
        state.pop(old, None)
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
        log.warning(f"HALTED ({halted}) — sells only, no buys")

    data_client = network.Retrying(get_data_client(key, secret), log)
    assets = tradable_assets(client)
    watch_new_coins(assets, state)
    if COIN not in assets:
        raise SafetyError(f'{COIN} is not tradable on Alpaca right now')
    trend = strat.trend_frame(load_daily(data_client, COIN, now, TREND_DAYS + 30), TREND_DAYS)
    if trend.empty:
        raise SafetyError(f'not enough daily {COIN} bars for a {TREND_DAYS}-day average')
    day, last = trend.index[-1], trend.iloc[-1]
    hold = bool(last['hold'])
    state['trend'] = {'day': f'{day:%Y-%m-%d}', 'close': round(float(last['close']), 2),
                      'average': round(float(last['average']), 2), 'hold': hold}
    log.info(f"{COIN} closed ${last['close']:,.2f} on {day:%b %d} (UTC) vs its {TREND_DAYS}-day average "
             f"${last['average']:,.2f}: {'above, so the rule holds it' if hold else 'below, so the rule holds cash'}")
    stale = now - (day + timedelta(days=1)) > timedelta(hours=SAFETY['max_bar_age_hours'])

    quantities = {p.symbol: float(p.qty) for p in client.get_all_positions()}
    others = sorted(s for s in quantities if s != COIN.replace('/', ''))
    if others:
        log.warning(f"Also holding {', '.join(others)}: not part of the rule, left alone")
    held = quantities.get(COIN.replace('/', ''), 0.0)
    price = latest_prices(data_client, [COIN]).get(COIN) or float(last['close'])
    in_coin = held * price >= CFG['min_order_usd']

    if stale:
        log.error(f"{COIN}: the latest daily bar is from {day:%b %d} — stale, not trading")
    elif in_coin and not hold:
        log.info(f"SELL {held:.6g} {COIN} (~${held * price:,.2f}): it closed below its {TREND_DAYS}-day average")
        if not DRY_RUN:
            order = market_order(client, COIN, OrderSide.SELL, qty=floor_qty(held, assets[COIN]))
            px = float(order.filled_avg_price or price)
            if status_of(order) == 'filled':
                in_coin = False
            notify('sold Bitcoin, now in cash' if status_of(order) == 'filled' else f'sell order {status_of(order)}',
                   {'Price': f'${px:,.2f}', 'Why': f'closed ${last["close"]:,.2f}, below its {TREND_DAYS}-day '
                                                   f'average ${last["average"]:,.2f}'}, color=0xd29922)
    elif hold and not in_coin:
        dollars = math.floor(cash * 0.995 * 100) / 100     # a little room so a price tick can't overspend the cash
        if halted:
            log.info(f"The rule says buy {COIN}, but buying is halted")
        elif dollars < CFG['min_order_usd']:
            log.info(f"The rule says buy {COIN}, but only ${cash:,.2f} cash is free")
        else:
            try:
                ref = reference_price(COIN)
            except Exception as e:
                ref = None
                log.error(f"{COIN}: no Coinbase price to check Alpaca's ({network.describe(e)}) — the next run retries")
            if ref and abs(price - ref) / ref * 100 > SAFETY['max_price_deviation_pct']:
                log.error(f"{COIN}: Alpaca ${price:,.2f} vs Coinbase ${ref:,.2f} — more than "
                          f"{SAFETY['max_price_deviation_pct']}% apart, not buying")
            elif ref:
                log.info(f"BUY ${dollars:,.2f} of {COIN} at ~${price:,.2f}: it closed above its {TREND_DAYS}-day average")
                if not DRY_RUN:
                    order = market_order(client, COIN, OrderSide.BUY, notional=dollars)
                    px = float(order.filled_avg_price or price)
                    if status_of(order) == 'filled':
                        in_coin = True
                    notify('bought Bitcoin' if status_of(order) == 'filled' else f'buy order {status_of(order)}',
                           {'Spent': f'${dollars:,.2f}', 'Price': f'${px:,.2f}',
                            'Why': f'closed ${last["close"]:,.2f}, above its {TREND_DAYS}-day average '
                                   f'${last["average"]:,.2f}'}, color=0x3fb950)
    else:
        log.info(f"Nothing to do: {'holding ' + COIN if in_coin else 'in cash'}, as the rule says")

    # --- Snapshot and daily summary ---
    if not DRY_RUN:
        account = client.get_account()
        equity = float(account.equity) - reserve
        cash = max(0.0, float(account.cash) - reserve)
    record_snapshot(now, equity, cash, int(in_coin))
    ny_today = datetime.now().strftime('%Y-%m-%d')
    if state.get('last_summary') != ny_today and datetime.now().hour >= 9:
        notify('daily summary', {'Slice value': f'${equity:,.2f}',
                                 'P&L': f'${equity - BUDGET:+,.2f} ({(equity / BUDGET - 1) * 100:+.1f}%)',
                                 'Holding': COIN if in_coin else 'cash',
                                 'Rule': f"{'above' if hold else 'below'} its {TREND_DAYS}-day average",
                                 **({'HALTED': halted} if halted else {})}, color=0x9B59B6)
        if not DRY_RUN:
            state['last_summary'] = ny_today
    save_state(state)
    log.info("=" * 55)


# --- Backtest ---------------------------------------------------------------------------

def backtest(days):
    now = datetime.now(timezone.utc)
    start = pd.Timestamp(now - timedelta(days=days))
    print(f"Loading {days + TREND_DAYS} days of daily {COIN} bars...")
    closes = load_daily(network.Retrying(get_data_client(), log), COIN, now, days + TREND_DAYS + 5)
    res = strat.simulate(closes, CFG, start=start)
    rule, hold = strat.curve_stats(res['equity']), strat.curve_stats(strat.buy_and_hold(closes, start, BUDGET))
    print(f"\n{res['equity'].index[0]:%Y-%m-%d} to {res['equity'].index[-1]:%Y-%m-%d}")
    print(f"{'':26}{'return':>10}{'per year':>10}{'worst drop':>12}{'Sharpe':>8}")
    for name, s in ((f'{TREND_DAYS}-day rule', rule), (f'Hold {COIN}', hold)):
        print(f"{name:26}{s['total']:>+9.1f}%{s['cagr']:>+9.1f}%{s['maxdd']:>11.1f}%{s['sharpe']:>8.2f}")
    print(f"\n{res['trades']} trades, in {COIN} {res['in_market'] * 100:.0f}% of the time, "
          f"{CFG['fee_pct'] + CFG['slippage_pct']:.2f}% fees and slippage per trade")


# --- CLI# --- CLI ----------------------------------------------------------------------------------

def status():
    state, history = load_state(), read_history(HISTORY_CSV)
    print(f"Budget:      ${BUDGET:,.0f} (paper only)")
    print(f"Halted:      {halt_reason() or 'no'}")
    if history:
        last_date, value = history[-1]
        m = loss_metrics(value, history, state.get('peak_since'))
        print(f"Last run:    {last_date} UTC, slice ${value:,.2f} ({(value / BUDGET - 1) * 100:+.1f}%)")
        print(f"Drawdown:    {m['drawdown_pct']:.1f}% (limit -{SAFETY['max_drawdown_pct']}%)")
    t = state.get('trend')
    if t:
        print(f"Rule:        {COIN} closed ${t['close']:,.2f} on {t['day']} vs its {TREND_DAYS}-day average "
              f"${t['average']:,.2f}: {'hold it' if t['hold'] else 'hold cash'}")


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
    parser = argparse.ArgumentParser(description=f'The crypto bot: {COIN} or cash by its {TREND_DAYS}-day average (paper only).')
    parser.add_argument('--dry-run', action='store_true', help='no orders, no files, no alerts')
    parser.add_argument('--loop', action='store_true', help='run every 30 minutes forever (Docker)')
    parser.add_argument('--backtest', action='store_true', help='replay the rule on past daily bars')
    parser.add_argument('--days', type=int, default=1825, help='backtest length in days (default 5 years)')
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
        print(f"HALTED: {args.halt}. Sells keep working; no buys.")
    elif args.resume:
        try:
            with run_lock():             # a run in progress would overwrite this when it saves its state
                try:
                    os.remove(HALT_FILE)
                except FileNotFoundError:
                    pass
                st = load_state()
                st['peak_since'] = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M')
                save_state(st)
        except SafetyError:
            sys.exit('A crypto run is in progress. Try --resume again in a minute.')
        print('Resumed. Drawdown peak reset to now.')
    elif args.loop:
        loop()
    else:
        sys.exit(run_once())
