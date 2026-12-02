import argparse
import csv
import json
import logging
import logging.handlers
import math
import os
import sys
import time
import traceback
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

import numpy as np
import requests
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderSide, OrderStatus, OrderType, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest, TrailingStopOrderRequest

import network
import safety
from common import (CONFIG, DATA_DIR, blocking_group, describe_stop, get_client, get_data_client,
                    open_trailing_stops, plan_position, stop_level, trading_mode)
from strategy import (MARKET_TZ, compute_signals, describe, get_alpaca_data, get_data,
                      next_earnings_date, signal_reasons, split_incomplete_bar, strategy_params)

TICKERS          = CONFIG['tickers']
MAX_POSITIONS    = CONFIG['max_positions']
STARTING_CAPITAL = CONFIG['starting_capital']
GROUPS           = CONFIG.get('position_groups', {})
PARAMS           = strategy_params(CONFIG)
IDLE             = CONFIG.get('idle_cash_ticker') or None
IDLE_BUFFER      = CONFIG.get('idle_cash_buffer_pct', 1.0) / 100
MAX_NEW_PER_RUN  = safety.SAFETY.get('max_new_positions_per_run', MAX_POSITIONS)
MAX_ORDER_PCT    = safety.SAFETY.get('max_order_pct', 100)
MAX_PRICE_DEV    = safety.SAFETY.get('max_price_deviation_pct', 5)
EARNINGS_BLACKOUT = CONFIG.get('earnings_blackout_days', 0)   # 0 = filter off

if IDLE in TICKERS:
    raise ValueError(f"idle_cash_ticker {IDLE} is also in tickers — use a different fund "
                     f"(e.g. IVV instead of SPY) so the bot can tell the two apart")

STATE_FILE    = os.path.join(DATA_DIR, 'bot_state.json')
PORTFOLIO_CSV = os.path.join(DATA_DIR, 'portfolio_history.csv')

DRY_RUN = False   # set from --dry-run: no orders, no file writes, no Discord
# Waits between retries when Alpaca can't be reached (~8 minutes in all): it runs once a
# day, so riding out a Wi-Fi reconnect beats missing the day (as on Nov 27)
RETRY_DELAYS = (5, 15, 60, 120, 300)

FINAL_STATUSES = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.EXPIRED,
                  OrderStatus.REJECTED, OrderStatus.REPLACED, OrderStatus.DONE_FOR_DAY}

log = logging.getLogger()


def setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter('%(asctime)s | %(levelname)s | %(message)s')
    if not DRY_RUN:
        # Rotates at midnight, keeps 30 days
        file_handler = logging.handlers.TimedRotatingFileHandler(
            os.path.join(DATA_DIR, 'trades.log'), when='midnight', backupCount=30
        )
        file_handler.setFormatter(fmt)
        log.addHandler(file_handler)
    # Echo to the console only when someone is watching. Scheduled runs send
    # stderr to launchd.log, so this keeps every line from being written twice.
    # In Docker, LOG_TO_STDOUT=1 puts runs in `docker compose logs`.
    if DRY_RUN or sys.stderr.isatty() or os.getenv('LOG_TO_STDOUT'):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(fmt)
        log.addHandler(stream_handler)


# --- State (only used for de-duplicating notifications; stops live at Alpaca) ---
def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.warning(f"Could not read {STATE_FILE} ({e}) — starting fresh. "
                    f"Worst case is a repeated Discord alert; stops are held at Alpaca.")
        return {}


def save_state(state):
    if DRY_RUN:
        return
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, STATE_FILE)


# --- Notifications ---
def notify(title, fields, color=0x3fb950):
    webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
    if DRY_RUN or not webhook_url:
        return
    embed = {
        'embeds': [{
            'title':  title,
            'color':  color,
            'fields': [{'name': k, 'value': str(v), 'inline': len(str(v)) <= 40}
                       for k, v in fields.items()],
            'footer': {'text': datetime.now().strftime('%B %d, %Y at %I:%M %p')}
        }]
    }
    try:
        requests.post(webhook_url, json=embed, timeout=5).raise_for_status()
    except requests.RequestException as e:
        log.warning(f"Discord notification '{title}' failed: {network.describe(e)}")   # never the URL


def heartbeat(status='success', message=''):
    """Ping a dead man's switch (HEALTHCHECK_URL, e.g. healthchecks.io).

    The service expects a ping every weekday morning and alerts you when one
    doesn't arrive. That's the only way to hear about a run that never happened
    (Mac asleep or off, schedule broken), since the bot can't report its own absence.
    status: 'start' when a run begins, 'success' when it finishes, 'fail' on errors.
    """
    url = os.getenv('HEALTHCHECK_URL')
    if DRY_RUN or not url:
        return
    suffix = {'start': '/start', 'success': '', 'fail': '/fail'}[status]
    try:
        requests.post(url.rstrip('/') + suffix, data=message[-10_000:].encode(),
                      timeout=10).raise_for_status()
    except requests.RequestException as e:
        log.warning(f"Heartbeat ping ({status}) failed: {network.describe(e)}")


# --- Orders ---
def wait_for_order(client, order_id, timeout=30):
    """Poll until the order reaches a final state (or timeout). Returns the latest order."""
    deadline = time.monotonic() + timeout
    order = client.get_order_by_id(order_id)
    while order.status not in FINAL_STATUSES and time.monotonic() < deadline:
        time.sleep(1)
        order = client.get_order_by_id(order_id)
    return order


def fill_of(order, fallback_price):
    qty   = int(float(order.filled_qty or 0))
    price = float(order.filled_avg_price) if order.filled_avg_price else fallback_price
    return qty, price


def market_order(client, ticker, side, qty):
    order = client.submit_order(MarketOrderRequest(
        symbol=ticker, qty=qty, side=side, time_in_force=TimeInForce.DAY
    ))
    log.info(f"Order placed: {side.value.upper()} {qty}x {ticker} | ID: {order.id}")
    order = wait_for_order(client, order.id)
    if order.status != OrderStatus.FILLED:
        log.warning(f"{ticker}: {side.value} order {order.id} is {order.status.value} "
                    f"(filled {order.filled_qty} of {qty})")
    if order.status not in FINAL_STATUSES:
        # Cancel the rest: shares that fill after this run would have no stop until the next one
        try:
            client.cancel_order_by_id(order.id)
        except APIError as e:
            log.error(f"{ticker}: could not cancel the unfilled rest of order {order.id} ({e})")
            notify('Order still open after 30 s', {'Ticker': ticker, 'Order': str(order.id),
                                                   'Action': 'cancel it at Alpaca, or the next run adds its stop'},
                   color=0xf85149)
        order = wait_for_order(client, order.id, timeout=15)
    return order


def place_trailing_stop(client, ticker, qty, plan):
    order = client.submit_order(TrailingStopOrderRequest(
        symbol=ticker, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
        trail_price=plan['trail_price'], trail_percent=plan['trail_percent']
    ))
    log.info(f"{ticker}: {describe_stop(plan)} stop placed at Alpaca for {qty} shares | ID: {order.id}")
    return order


def cancel_orders(client, orders):
    for o in orders:
        try:
            client.cancel_order_by_id(o.id)
        except APIError as e:
            log.warning(f"{o.symbol}: could not cancel order {o.id} ({e})")
    for o in orders:
        wait_for_order(client, o.id, timeout=15)


# --- Report trailing stops Alpaca executed since the last run ---
def report_filled_stops(client, state):
    # No `after` filter: Alpaca filters on submit time, and a GTC stop may have
    # been submitted weeks before it fills.
    orders = client.get_orders(GetOrdersRequest(
        status=QueryOrderStatus.CLOSED, symbols=TICKERS, limit=500
    ))
    window   = datetime.now(timezone.utc) - timedelta(days=10)
    notified = set(state.get('notified_stop_orders', []))
    in_window = set()

    for o in orders:
        if not (o.type == OrderType.TRAILING_STOP and o.status == OrderStatus.FILLED
                and o.filled_at and o.filled_at >= window):
            continue
        in_window.add(str(o.id))
        if str(o.id) in notified:
            continue

        qty, exit_px = fill_of(o, 0.0)
        buys = [b for b in orders if b.symbol == o.symbol and b.side == OrderSide.BUY
                and b.status == OrderStatus.FILLED and b.filled_at and b.filled_at < o.filled_at]
        entry = float(max(buys, key=lambda b: b.filled_at).filled_avg_price) if buys else None

        fields = {'Ticker': o.symbol, 'Shares': qty,
                  'Exit': f'${exit_px:.2f}',
                  'High water': f'${float(o.hwm):.2f}' if o.hwm else 'n/a',
                  'Filled': o.filled_at.astimezone().strftime('%b %d %I:%M %p')}
        msg = f"TRAILING STOP filled at Alpaca on {o.symbol}: {qty}x @ ${exit_px:.2f}"
        if entry:
            pnl_pct = (exit_px - entry) / entry * 100
            fields['Entry'] = f'${entry:.2f}'
            fields['P&L']   = f'${(exit_px - entry) * qty:+,.2f} ({pnl_pct:+.1f}%)'
            msg += f" | entry ${entry:.2f} | P&L {pnl_pct:+.1f}%"
        log.info(msg)
        notify('Trailing stop triggered', fields, color=0xd29922)
        notified.add(str(o.id))

    # Only remember IDs still inside the lookback window, so the list stays small
    state['notified_stop_orders'] = sorted(notified & in_window)


# --- Signals ---
def signal_frame(ticker):
    """Indicators and signals on completed daily bars (the dashboard shows the same frame)."""
    bars = get_alpaca_data(ticker, network.Retrying(get_data_client(), log, RETRY_DELAYS))
    completed, _ = split_incomplete_bar(bars)   # never trade off a half-formed bar
    return compute_signals(completed, **PARAMS)


def get_signal(ticker):
    df  = signal_frame(ticker)
    row = df.iloc[-1]
    return {
        'bar_date':   df.index[-1].date(),
        'price':      live_prices([ticker])[ticker],
        'atr':        float(row['atr']),
        'rsi':        float(row['rsi']),
        'rsi_signal': row['rsi_signal'],
        'sma_signal': row['sma_signal'],
        'buy':        bool(row['buy']),
        'sell':       bool(row['sell']),
        'reasons':    signal_reasons(row),
    }


# --- Make sure every bot position has a broker-side trailing stop ---
def ensure_trailing_stops(client, positions, stops_by_symbol, signals, portfolio_value):
    for ticker, pos in positions.items():
        qty     = int(float(pos.qty))
        entry   = float(pos.avg_entry_price)
        current = float(pos.current_price)
        orders  = stops_by_symbol.get(ticker, [])
        covered = sum(int(float(o.qty)) for o in orders)
        stop    = stop_level(orders)

        log.info(f"{ticker}: {qty} shares | Entry: ${entry:.2f} | Now: ${current:.2f} | "
                 f"P&L: {(current - entry) / entry * 100:+.1f}% | "
                 f"Trail stop: {f'${stop:.2f}' if stop else 'NOT SET'}")

        if orders and covered == qty:
            continue
        atr  = signals.get(ticker, {}).get('atr')   # missing -> percent trail fallback
        plan = plan_position(CONFIG, portfolio_value, current, atr)
        if orders:
            log.warning(f"{ticker}: trailing stop covers {covered} of {qty} shares — replacing it")
        else:
            log.warning(f"{ticker}: no trailing stop at Alpaca — placing one")
        if DRY_RUN:
            log.info(f"[DRY RUN] would place {describe_stop(plan)} stop on {qty}x {ticker}")
            continue
        cancel_orders(client, orders)
        stops_by_symbol[ticker] = [place_trailing_stop(client, ticker, qty, plan)]


def restore_stop(client, ticker, qty, sig, stops_by_symbol, why):
    """The sell didn't happen: put the stop back. Returns None: the position is still held."""
    log.error(f"{ticker}: {why} — restoring trailing stop")
    plan = plan_position(CONFIG, 0, sig['price'], sig.get('atr'))
    stops_by_symbol[ticker] = [place_trailing_stop(client, ticker, qty, plan)]


def sell_position(client, ticker, positions, stops_by_symbol, sig):
    """Sale proceeds, 0.0 if the stop already closed it, or None if the sell failed."""
    qty = int(float(positions[ticker].qty))
    log.info(f"SELL signal on {ticker} — exiting {qty} shares | {describe(sig['reasons'])}")
    if DRY_RUN:
        log.info(f"[DRY RUN] would cancel trailing stop and SELL {qty}x {ticker}")
        return qty * sig['price']

    # Shares reserved by the trailing stop can't be sold until it's cancelled
    cancelled = stops_by_symbol.pop(ticker, [])
    cancel_orders(client, cancelled)
    try:
        qty = int(float(client.get_open_position(ticker).qty))
    except APIError as e:
        if network.status_code(e) == 404:
            log.info(f"{ticker}: position already closed (trailing stop filled first)")
            return 0.0
        return restore_stop(client, ticker, qty, sig, stops_by_symbol, f"couldn't check the position ({e})")

    try:
        order = market_order(client, ticker, OrderSide.SELL, qty)
    except APIError as e:
        return restore_stop(client, ticker, qty, sig, stops_by_symbol, f"sell failed ({e})")
    sold, px = fill_of(order, sig['price'])
    if sold < qty:               # rejected, or only part filled before the rest was cancelled
        notify('Sell not completed', {'Ticker': ticker, 'Sold': f'{sold} of {qty}',
                                      'Action': 'trailing stop put back on the rest'}, color=0xf85149)
        return restore_stop(client, ticker, qty - sold, sig, stops_by_symbol, f"sold only {sold} of {qty} shares")
    entry    = float(positions[ticker].avg_entry_price)
    notify('Sell order filled', {
        'Ticker':  ticker,
        'Shares':  sold,
        'Entry':   f'${entry:.2f}',
        'Exit':    f'${px:.2f}',
        'P&L':     f'${(px - entry) * sold:+,.2f} ({(px - entry) / entry * 100:+.1f}%)',
        'Trigger': describe(sig['reasons']),
    }, color=0xf85149)
    return sold * px


def buy_position(client, ticker, plan, sig, portfolio_value):
    shares = plan['shares']
    log.info(f"BUY signal on {ticker} — buying {shares} shares "
             f"(${shares * sig['price']:,.2f}, {shares * sig['price'] / portfolio_value * 100:.1f}% of portfolio) "
             f"| {describe(sig['reasons'])}")
    if DRY_RUN:
        log.info(f"[DRY RUN] would BUY {shares}x {ticker} and place a {describe_stop(plan)} stop")
        return shares * sig['price']

    order = market_order(client, ticker, OrderSide.BUY, shares)
    bought, px = fill_of(order, sig['price'])
    if bought == 0:
        return 0.0
    try:
        place_trailing_stop(client, ticker, bought, plan)
    except APIError as e:
        # Next run retries; alert now so the gap isn't silent
        log.error(f"{ticker}: bought {bought} shares but trailing stop failed ({e})")
        notify('Trailing stop NOT placed', {'Ticker': ticker, 'Shares': bought,
                                            'Error': str(e)[:200]}, color=0xf85149)
    notify('Buy order filled', {
        'Ticker':       ticker,
        'Shares':       bought,
        'Fill price':   f'${px:.2f}',
        'Position':     f'${bought * px:,.2f} ({bought * px / portfolio_value * 100:.1f}%)',
        'Initial stop': f"${px - plan['stop_distance']:.2f} ({describe_stop(plan)}, held at Alpaca)",
        'Trigger':      describe(sig['reasons']),
    }, color=0x3fb950)
    return bought * px


# --- Prices: Alpaca's real-time feed, double-checked against yfinance before buying ---
def live_prices(symbols):
    """Latest trade on IEX: real-time on the free plan (SIP prices are 15 minutes old)."""
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockLatestTradeRequest
    trades = network.Retrying(get_data_client(), log, RETRY_DELAYS).get_stock_latest_trade(
        StockLatestTradeRequest(symbol_or_symbols=sorted(symbols), feed=DataFeed.IEX))
    return {s: float(t.price) for s, t in trades.items()}


def reference_prices(symbols):
    """Independent second source. A bad Alpaca print shouldn't size a position."""
    prices = {}
    for s in sorted(symbols):
        try:
            prices[s] = float(get_data(s, period='5d')['Close'].iloc[-1])
        except Exception as e:
            log.warning(f"{s}: no yfinance reference price ({e})")
    if symbols and not prices:
        raise ConnectionError('yfinance returned no prices')
    return prices


def earnings_conflict(ticker, today):
    """Why `ticker` shouldn't be bought before earnings, or None if it's fine.

    A gap on an earnings report jumps straight past a trailing stop, and a new
    position has no profit cushion to absorb it.
    """
    if not EARNINGS_BLACKOUT:
        return None
    try:
        report = next_earnings_date(ticker, today)
    except Exception as e:
        log.warning(f"{ticker}: could not check the earnings date ({e}) — not blocking the buy")
        return None
    return earnings_blackout(today, report)


def earnings_blackout(today, report):
    """The blackout rule on its own, for a known report date (None = no date on file)."""
    if not EARNINGS_BLACKOUT or report is None:
        return None
    days = int(np.busday_count(today, report))
    if days <= EARNINGS_BLACKOUT:
        return f"it reports earnings on {report:%b %d} ({days} trading days away)"
    return None


# --- Idle cash: park spare cash in a fund instead of leaving it at 0% ---
def idle_price():
    return live_prices([IDLE])[IDLE]


def trade_idle(client, side, qty, price, why):
    log.info(f"{'Selling' if side == OrderSide.SELL else 'Buying'} {qty}x {IDLE} "
             f"(${qty * price:,.0f}) — {why}")
    if DRY_RUN:
        return qty * price
    try:
        order = market_order(client, IDLE, side, qty)
    except APIError as e:
        log.error(f"{IDLE}: idle-cash order failed ({e})")
        return 0.0
    filled, px = fill_of(order, price)
    return filled * px


# --- Tracking ---
def track_portfolio(portfolio_value, cash, num_positions):
    if DRY_RUN:
        return
    today       = datetime.now().strftime('%Y-%m-%d')
    total_pnl   = round(portfolio_value - STARTING_CAPITAL, 2)
    file_exists = os.path.exists(PORTFOLIO_CSV)

    if file_exists:
        with open(PORTFOLIO_CSV) as f:
            rows = list(csv.DictReader(f))
        if rows and rows[-1]['date'] == today:
            log.info("Portfolio already tracked today — skipping duplicate entry")
            return

    with open(PORTFOLIO_CSV, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=['date', 'portfolio_value', 'cash', 'positions', 'total_pnl'])
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            'date':            today,
            'portfolio_value': round(portfolio_value, 2),
            'cash':            round(cash, 2),
            'positions':       num_positions,
            'total_pnl':       total_pnl
        })
    log.info(f"Portfolio tracked: ${portfolio_value:,.2f} | Total P&L: ${total_pnl:+,.2f}")


def send_weekly_summary(portfolio_value, state):
    today = datetime.now().date()
    if today.weekday() != 0 or state.get('last_weekly_summary') == str(today):
        return

    total_pnl     = portfolio_value - STARTING_CAPITAL
    total_pnl_pct = total_pnl / STARTING_CAPITAL * 100
    week_pnl = week_pnl_pct = 0.0
    days_tracked  = 0

    try:
        with open(PORTFOLIO_CSV) as f:
            rows = list(csv.DictReader(f))
        days_tracked = len(rows)
        # Baseline = last snapshot at least 7 calendar days old (runs can skip days)
        week_ago = str(today - timedelta(days=7))
        older    = [r for r in rows if r['date'] <= week_ago]
        if rows:
            week_start   = float((older[-1] if older else rows[0])['portfolio_value'])
            week_pnl     = portfolio_value - week_start
            week_pnl_pct = week_pnl / week_start * 100
    except (OSError, KeyError, ValueError) as e:
        log.warning(f"Could not read portfolio history for weekly summary: {e}")

    log.info("Sending weekly Discord summary")
    notify('Weekly summary', {
        'Portfolio value': f'${portfolio_value:,.2f}',
        'Week P&L':        f'${week_pnl:+,.2f} ({week_pnl_pct:+.2f}%)',
        'Total P&L':       f'${total_pnl:+,.2f} ({total_pnl_pct:+.2f}%)',
        'Days tracked':    str(days_tracked)
    }, color=0x9B59B6)
    state['last_weekly_summary'] = str(today)


def run():
    client  = network.Retrying(get_client(), log, RETRY_DELAYS)   # reads retry, orders don't
    clock   = client.get_clock()
    account = client.get_account()
    portfolio_value = float(account.portfolio_value)
    cash            = float(account.cash)
    state           = load_state()
    safety.check_account(account, trading_mode())   # paper keys must hit a paper account

    log.info("=" * 55 + f" [{trading_mode().upper()}]" + (" [DRY RUN]" if DRY_RUN else ""))
    log.info(f"Portfolio: ${portfolio_value:,.2f} | Cash: ${cash:,.2f}")

    if state.get('offline') and not DRY_RUN:
        off = state.pop('offline')
        log.warning(f"Back online: {off['skipped']} run(s) stopped for lack of a connection since {off['since']}")
        notify('Bot back online', {'Runs missed': off['skipped'], 'Offline since': off['since']}, color=0xd29922)
    report_filled_stops(client, state)
    save_state(state)

    if not clock.is_open:
        if not DRY_RUN:
            log.info("Market is closed — no action taken")
            log.info("=" * 55)
            return
        log.info("Market is closed — dry run continues anyway (signals use the last completed bar)")

    # --- Safety: missed runs, circuit breaker, halt switch ---
    history = safety.read_history(PORTFOLIO_CSV)
    now_et  = datetime.now(MARKET_TZ)
    today   = str(now_et.date())

    missed = safety.missed_trading_days(client, history, now_et.date())
    if missed and state.get('last_missed_alert') != today:
        days = ', '.join(d.strftime('%b %d') for d in missed)
        log.warning(f"Missed {len(missed)} trading day(s) since the last run: {days}")
        notify('Missed runs detected', {'Days missed': len(missed), 'Dates': days,
                                        'Last run': history[-1][0]}, color=0xd29922)
        state['last_missed_alert'] = today

    halted = safety.halt_reason()
    breach = safety.loss_limit_breach(portfolio_value, history, state.get('peak_since'))
    if breach and not halted:
        halted = f"circuit breaker: {breach}"
        log.error(f"CIRCUIT BREAKER — {breach}. New buys halted until `python trader.py --resume`.")
        if not DRY_RUN:
            safety.halt(halted)
        notify('Circuit breaker tripped — new buys halted', {
            'Reason': breach, 'Still active': 'trailing stops and sell signals',
            'To resume': 'python trader.py --resume'}, color=0xf85149)
    if halted:
        log.warning(f"HALTED ({halted}) — managing stops and exits only, no new buys")

    expected_bar = safety.last_completed_session(client, now_et)

    all_positions   = {p.symbol: p for p in client.get_all_positions()}
    positions       = {t: p for t, p in all_positions.items() if t in TICKERS}   # bot-managed
    stops_by_symbol = open_trailing_stops(client)
    idle_qty        = int(float(all_positions[IDLE].qty)) if IDLE in all_positions else 0
    log.info(f"Open positions: {list(positions.keys()) or 'none'}"
             + (f" | Idle cash: {idle_qty}x {IDLE}" if IDLE else ""))

    # --- Step 1: signals on yesterday's completed bar ---
    signals, errors = {}, []
    for ticker in TICKERS:
        try:
            sig = get_signal(ticker)
        except Exception as e:
            log.error(f"{ticker}: could not compute signal ({e}) — skipping")
            errors.append(ticker)
            continue
        if expected_bar and sig['bar_date'] != expected_bar:
            log.error(f"{ticker}: latest bar is {sig['bar_date']}, expected {expected_bar} "
                      f"— stale data, not trading it this run")
            errors.append(ticker)
            continue
        signals[ticker] = sig
        log.info(f"{ticker} | ${sig['price']:.2f} | bar {sig['bar_date']} | "
                 f"RSI {sig['rsi']:.1f} ({sig['rsi_signal']}) | SMA: {sig['sma_signal']} | "
                 f"Holding: {ticker in positions}")

    # --- Step 2: every position must have a trailing stop held at Alpaca ---
    ensure_trailing_stops(client, positions, stops_by_symbol, signals, portfolio_value)

    # --- Step 3: sells first, then buys — the same order the backtest uses ---
    held = set(positions)
    for ticker, sig in signals.items():
        if ticker in positions and sig['sell']:
            proceeds = sell_position(client, ticker, positions, stops_by_symbol, sig)
            if proceeds is not None:            # a failed sell keeps its slot and group place
                cash += proceeds
                held.discard(ticker)

    # Buys happen only when not halted, and only on prices a second source confirms
    candidates = [t for t, s in signals.items() if s['buy'] and t not in held]
    checked = {}
    if halted:
        for t in candidates:
            log.info(f"BUY signal on {t} but trading is halted — skipping")
        candidates, checked = [], None
    elif candidates or IDLE:
        try:
            checked = reference_prices(set(candidates) | ({IDLE} if IDLE else set()))
        except Exception as e:
            log.error(f"Could not get yfinance prices to verify Alpaca's ({e}) — no buys this run")
            notify('Price check failed — no buys this run', {'Error': str(e)[:200]}, color=0xd29922)
            candidates, checked = [], None

    idle_px = None
    if IDLE and checked is not None:
        try:
            idle_px = idle_price()
            ref = checked.get(IDLE)
            if ref is None or safety.price_deviation_pct(idle_px, ref) > MAX_PRICE_DEV:
                log.error(f"{IDLE}: price ${idle_px:.2f} doesn't match Alpaca's ({ref}) "
                          f"— skipping idle-cash moves this run")
                idle_px = None
        except Exception as e:
            log.error(f"{IDLE}: could not get a price ({e}) — skipping idle-cash moves this run")
            idle_px = None
    use_idle  = idle_px is not None
    buffer    = portfolio_value * IDLE_BUFFER if use_idle else 0.0
    available = cash + (idle_qty * idle_px if use_idle else 0.0) - buffer
    planned   = []
    for ticker in candidates:
        sig   = signals[ticker]
        group = blocking_group(ticker, held, GROUPS)
        if len(held) >= MAX_POSITIONS:
            log.info(f"BUY signal on {ticker} but all {MAX_POSITIONS} slots are full — skipping")
            continue
        if group:
            log.info(f"BUY signal on {ticker} but the '{group}' group is at its "
                     f"{GROUPS[group]['max_positions']}-position cap — skipping")
            continue
        if len(planned) >= MAX_NEW_PER_RUN:
            log.info(f"BUY signal on {ticker} but {MAX_NEW_PER_RUN} new positions are already "
                     f"planned this run (max_new_positions_per_run) — skipping")
            continue
        earnings = earnings_conflict(ticker, now_et.date())
        if earnings:
            log.info(f"BUY signal on {ticker} but {earnings} — skipping "
                     f"(earnings_blackout_days = {EARNINGS_BLACKOUT})")
            continue
        ref = checked.get(ticker)
        if ref is None or safety.price_deviation_pct(sig['price'], ref) > MAX_PRICE_DEV:
            log.error(f"{ticker}: Alpaca price ${sig['price']:.2f} vs yfinance "
                      f"{f'${ref:.2f}' if ref else 'n/a'} — more than {MAX_PRICE_DEV}% apart, skipping buy")
            continue
        plan = plan_position(CONFIG, portfolio_value, sig['price'], sig['atr'])
        cost = plan['shares'] * sig['price']
        if cost / portfolio_value * 100 > MAX_ORDER_PCT:
            log.error(f"{ticker}: ${cost:,.0f} order is {cost / portfolio_value * 100:.1f}% of the "
                      f"portfolio, above max_order_pct ({MAX_ORDER_PCT}%) — skipping (likely a sizing bug)")
            continue
        if plan['shares'] == 0 or cost > available:
            log.info(f"BUY signal on {ticker} but not enough money "
                     f"(${available:,.2f} available, need ${cost:,.2f}) — skipping")
            continue
        planned.append((ticker, plan, sig))
        available -= cost
        held.add(ticker)

    need = sum(p['shares'] * s['price'] for _, p, s in planned) + buffer - cash
    if use_idle and planned and need > 0 and idle_qty:
        n = min(idle_qty, math.ceil(need / idle_px))
        cash += trade_idle(client, OrderSide.SELL, n, idle_px, 'raising cash for new positions')

    for ticker, plan, sig in planned:
        if plan['shares'] * sig['price'] > cash:
            log.warning(f"{ticker}: skipping buy — cash came in short after funding (${cash:,.2f})")
            held.discard(ticker)
            continue
        spent = buy_position(client, ticker, plan, sig, portfolio_value)
        cash -= spent
        if not spent:
            held.discard(ticker)

    acted = {t for t, s in signals.items() if (t in positions and s['sell']) or (t not in positions and s['buy'])}
    for ticker in signals:
        if ticker not in acted:
            log.info(f"{ticker} — no action")

    # --- Step 4: park leftover cash (keeping a small buffer for price moves) ---
    if use_idle:
        if not DRY_RUN:
            cash = float(client.get_account().cash)
        if cash - buffer > buffer:   # only meaningful amounts, to avoid tiny daily orders
            n = int((cash - buffer) // idle_px)
            if n > 0:
                cash -= trade_idle(client, OrderSide.BUY, n, idle_px, 'parking idle cash')

    # --- Step 5: track portfolio and summaries (post-trade snapshot) ---
    if not DRY_RUN:
        account = client.get_account()
        portfolio_value, cash = float(account.portfolio_value), float(account.cash)
        all_positions = {p.symbol: p for p in client.get_all_positions()}
        held = {t for t in all_positions if t in TICKERS}
        if cash < 0:   # the bot is designed to never borrow
            reason = f"account cash is negative (${cash:,.2f}) — the bot is using margin"
            log.error(f"SAFETY: {reason}. Halting new buys.")
            safety.halt(reason)
            halted = reason
            notify('Margin use detected — new buys halted', {
                'Cash': f'${cash:,.2f}', 'To resume': 'python trader.py --resume'}, color=0xf85149)
    track_portfolio(portfolio_value, cash, len(held))
    send_weekly_summary(portfolio_value, state)
    save_state(state)

    summary = {
        'Portfolio': f'${portfolio_value:,.2f}',
        'Cash':      f'${cash:,.2f}',
        'Positions': f'{len(held)} / {MAX_POSITIONS}',
        'P&L':       f'${portfolio_value - STARTING_CAPITAL:+,.2f}'
    }
    if IDLE and IDLE in all_positions:
        summary[f'Parked in {IDLE}'] = f'${float(all_positions[IDLE].market_value):,.2f}'
    if errors:
        summary['Data errors'] = ', '.join(errors)
    if halted:
        summary['HALTED'] = halted
    notify('Daily scan complete', summary, color=0xf85149 if halted else 0x4A90D9)
    log.info("=" * 55)


class Offline(Exception):
    """Alpaca stayed unreachable through every retry: the run stops, but it isn't a crash."""


def record_offline():
    """Count a run lost to the network. Its own alert can't get out (no connection),
    so the next run that gets through sends a 'back online' alert with the count."""
    state = load_state()
    off = state.setdefault('offline', {'since': datetime.now().strftime('%b %d %I:%M %p'), 'skipped': 0})
    off['skipped'] += 1
    save_state(state)


def control(args):
    """--halt / --resume / --status: change or show the safety state without trading."""
    state = load_state()
    if args.halt:
        safety.halt(args.halt)
        print(f"HALTED: {args.halt}\nNo new buys until `python trader.py --resume`. "
              f"Trailing stops and sell signals keep working.")
    if args.resume:
        try:
            with safety.run_lock():      # a run in progress would overwrite this when it saves its state
                was_halted = safety.resume()
                state = load_state()
                state['peak_since'] = datetime.now(MARKET_TZ).strftime('%Y-%m-%d')
                save_state(state)
        except safety.RunInProgress:
            print("A run is in progress. Try --resume again in a few minutes.")
            return 1
        print(("Resumed" if was_halted else "The bot was not halted")
              + f". Drawdown peak reset — the limit is now measured from today ({state['peak_since']}).")
    if args.status:
        history = safety.read_history(PORTFOLIO_CSV)
        s = safety.SAFETY
        print(f"Mode:                 {trading_mode()}")
        print(f"Halted:               {safety.halt_reason() or 'no'}")
        if history:
            last_date, last_pv = history[-1]
            peak_since = state.get('peak_since') or ''
            peak = max(v for d, v in history if d >= peak_since) if any(d >= peak_since for d, _ in history) else last_pv
            print(f"Last run:             {last_date}, portfolio ${last_pv:,.2f}")
            print(f"Drawdown from peak:   {(last_pv - peak) / peak * 100:.1f}% of ${peak:,.0f} "
                  f"(limit -{s.get('max_drawdown_pct')}%)")
        print(f"Daily loss limit:     -{s.get('max_daily_loss_pct')}% vs the last run")
        print(f"Per-run limits:       {MAX_NEW_PER_RUN} new positions, {MAX_ORDER_PCT}% max order, "
              f"prices must match Alpaca within {MAX_PRICE_DEV}%")
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Run the daily trading scan.')
    parser.add_argument('--dry-run', action='store_true',
                        help='log what the bot would do without placing orders, '
                             'writing files or sending Discord messages')
    parser.add_argument('--halt', nargs='?', const='halted manually', metavar='REASON',
                        help='stop all new buying until --resume (stops and exits keep working)')
    parser.add_argument('--resume', action='store_true',
                        help='clear a halt and restart the drawdown limit from today')
    parser.add_argument('--status', action='store_true',
                        help='show trading mode, halt state and loss-limit headroom')
    args = parser.parse_args()
    DRY_RUN = args.dry_run
    if args.halt or args.resume or args.status:
        sys.exit(control(args))

    setup_logging()
    try:
        # A dry run writes nothing, so it must not hold the lock and make a real run skip.
        with nullcontext() if DRY_RUN else safety.run_lock():
            heartbeat('start')
            try:
                run()
            except Exception as e:
                if not network.is_transient(e):
                    raise
                record_offline()
                raise Offline(network.describe(e)) from None
        heartbeat('success')
    except Offline as e:
        log.error(f"No connection even after retrying for ~{sum(RETRY_DELAYS) // 60} minutes ({e}). "
                  f"This run stopped; the next scheduled run tries again and re-syncs with Alpaca.")
        heartbeat('fail', f'stopped, no connection: {e}')
        sys.exit(1)
    except safety.RunInProgress as e:
        log.warning(f"Not running: {e}")   # the run already in progress sends the heartbeat
    except safety.SafetyError as e:
        log.error(f"SAFETY: {e}")
        notify('Bot refused to run', {'Reason': str(e)[:200]}, color=0xf85149)
        heartbeat('fail', f"Bot refused to run: {e}")
        sys.exit(1)
    except Exception as e:
        log.exception("Bot crashed")
        notify('Bot crashed', {
            'Error':  str(e)[:200],
            'Time':   datetime.now().strftime('%I:%M %p'),
            'Action': 'Check trades.log for details'
        }, color=0xf85149)
        heartbeat('fail', traceback.format_exc())
        raise
