"""Rules, sizing and backtest for the risky crypto bot (crypto_bot.py).

A momentum breakout on hourly bars: buy a coin that closes above its highest high
of the last `breakout_hours` while it's in an uptrend, then ride it with a stop
that trails `atr_stop_multiple` x ATR below the highest close. Exit when the stop
is hit or the price closes below its lowest low of the last `exit_hours`.

Everything here is pure (no network), so the live bot and the backtest run the
exact same rules, and the tests can check them on synthetic prices.
"""
import math

import numpy as np
import pandas as pd
from ta.volatility import AverageTrueRange

HOURS_PER_YEAR = 24 * 365


# --- Signals ------------------------------------------------------------------

def add_signals(df, cfg):
    """Indicators and buy/sell columns on completed hourly bars (Open/High/Low/Close)."""
    df = df.copy()
    close = df['Close']
    df['ema_fast'] = close.ewm(span=cfg['ema_fast_hours'], adjust=False).mean()
    df['ema_slow'] = close.ewm(span=cfg['ema_slow_hours'], adjust=False).mean()
    atr = AverageTrueRange(high=df['High'], low=df['Low'], close=close,
                           window=cfg['atr_hours']).average_true_range()
    df['atr'] = atr.where(atr > 0)
    # Highs and lows of the bars BEFORE this one: a bar can't break out of itself
    df['breakout_level'] = df['High'].rolling(cfg['breakout_hours']).max().shift(1)
    df['exit_level'] = df['Low'].rolling(cfg['exit_hours']).min().shift(1)

    warm = df.index >= df.index[min(len(df) - 1, cfg['ema_slow_hours'])]   # EMAs need history
    df['breakout'] = close > df['breakout_level']
    df['uptrend'] = (close > df['ema_slow']) & (df['ema_fast'] > df['ema_slow'])
    df['sell'] = (close < df['exit_level']) & warm
    df['buy'] = df['breakout'] & df['uptrend'] & df['atr'].notna() & warm & ~df['sell']
    return df


def initial_stop(price, atr, cfg):
    return price - cfg['atr_stop_multiple'] * atr


def trail_stop(current_stop, highest_close, atr, cfg):
    """The stop only ever moves up."""
    if atr is None or not atr == atr:          # NaN: keep the stop where it is
        return current_stop
    return max(current_stop, highest_close - cfg['atr_stop_multiple'] * atr)


# --- Sizing ---------------------------------------------------------------------

def size_position(equity, price, stop, open_risk, cash, cfg):
    """Dollars to buy so that hitting the stop loses `risk_per_trade_pct` of equity.

    Capped by `max_position_pct` of equity and by cash. Returns (dollars, reason):
    dollars is 0 with a reason when the trade should be skipped. If the total risk
    at every open stop would pass `max_open_risk_pct`, the trade is refused rather
    than shrunk (an idea from the day-trader-skill pack's risk manager).
    """
    risk_per_unit = price - stop
    if risk_per_unit <= 0:
        return 0.0, 'stop is not below the price'
    risk_dollars = equity * cfg['risk_per_trade_pct'] / 100
    if open_risk + risk_dollars > equity * cfg['max_open_risk_pct'] / 100:
        return 0.0, (f"open risk would reach {(open_risk + risk_dollars) / equity * 100:.1f}% "
                     f"of equity (limit {cfg['max_open_risk_pct']}%)")
    dollars = min(risk_dollars / risk_per_unit * price,
                  equity * cfg['max_position_pct'] / 100,
                  cash)
    if dollars < cfg['min_order_usd']:
        return 0.0, f'only ${dollars:,.2f} available (minimum ${cfg["min_order_usd"]})'
    return dollars, None


# --- Backtest --------------------------------------------------------------------

def simulate(data, cfg, start=None):
    """Hourly portfolio simulation of the live rules.

    Signals use a bar's close and trade at the next bar's open, like the live bot
    running a few minutes after each hour. Stops are checked against each bar's
    low and fill at the stop, or at the open if the price gapped below it. Every
    fill pays `fee_pct` plus `slippage_pct`.
    """
    warmup = cfg['ema_slow_hours'] + cfg['atr_hours']
    frames = {s: add_signals(df, cfg) for s, df in data.items() if len(df) > warmup}   # coins listed later
    for f in frames.values():
        f['atr_prev'] = f['atr'].shift(1)            # the ATR known when the order is sent
    rows = {s: f.to_dict('index') for s, f in frames.items()}
    index = sorted(set().union(*(f.index for f in frames.values())))
    if start is not None:
        index = [t for t in index if t >= start]
    fee, slip = cfg['fee_pct'] / 100, cfg['slippage_pct'] / 100

    cash = float(cfg['budget_usd'])
    positions, last = {}, {}          # open positions; last close seen per symbol
    pending_buys, pending_sells = [], set()
    entries_today = {}                # date -> number of entries (max_entries_per_day)
    equity, trades = [], []

    def value():
        return cash + sum(p['units'] * last.get(s, p['entry']) for s, p in positions.items())

    def sell(sym, price, when, reason):
        nonlocal cash
        p = positions.pop(sym)
        fill = price * (1 - slip)
        proceeds = p['units'] * fill * (1 - fee)
        cash += proceeds
        trades.append({'symbol': sym, 'opened': p['opened'], 'closed': when, 'entry': p['entry'],
                       'exit': fill, 'pnl': proceeds - p['cost'],
                       'r': (fill - p['entry']) / (p['entry'] - p['initial_stop']), 'reason': reason})

    for t in index:
        bar = {s: r[t] for s, r in rows.items() if t in r}

        # 1. Orders decided at the last close fill at this bar's open
        for sym in pending_sells:
            if sym in positions and sym in bar:
                sell(sym, bar[sym]['Open'], t, 'exit signal')
        pending_sells = set()
        for sym in pending_buys:
            b = bar.get(sym)
            day = t.date()
            if (b is None or sym in positions or len(positions) >= cfg['max_positions']
                    or entries_today.get(day, 0) >= cfg['max_entries_per_day']
                    or not b['atr_prev'] == b['atr_prev']):
                continue
            price = b['Open'] * (1 + slip)
            stop = initial_stop(price, b['atr_prev'], cfg)
            open_risk = sum(max(0.0, p['units'] * (last.get(s, p['entry']) - p['stop']))
                            for s, p in positions.items())
            dollars, _ = size_position(value(), price, stop, open_risk, cash, cfg)
            if dollars <= 0:
                continue
            cash -= dollars
            positions[sym] = {'units': dollars * (1 - fee) / price, 'entry': price, 'stop': stop,
                              'initial_stop': stop, 'highest': price, 'opened': t, 'cost': dollars}
            entries_today[day] = entries_today.get(day, 0) + 1
        pending_buys = []

        # 2. Stops during the bar: fill at the stop, or at the open after a gap down
        for sym in list(positions):
            b = bar.get(sym)
            if b is not None and b['Low'] <= positions[sym]['stop']:
                sell(sym, min(b['Open'], positions[sym]['stop']), t, 'stop')

        # 3. At the close: trail stops, then decide the next bar's exits and entries
        for s, b in bar.items():
            last[s] = b['Close']
        for sym, p in positions.items():
            b = bar.get(sym)
            if b is None:
                continue
            p['highest'] = max(p['highest'], b['Close'])
            p['stop'] = trail_stop(p['stop'], p['highest'], b['atr'], cfg)
            if b['sell']:
                pending_sells.add(sym)
        candidates = sorted((s for s, b in bar.items() if b['buy'] and s not in positions),
                            key=lambda s: bar[s]['Close'] / bar[s]['breakout_level'], reverse=True)
        pending_buys = candidates[:cfg['max_new_per_run']]   # strongest breakouts first

        equity.append(value())

    curve = pd.Series(equity, index=pd.DatetimeIndex(index), dtype=float)
    return {'equity': curve, 'trades': pd.DataFrame(trades), 'open': positions}


def curve_stats(curve):
    """CAGR, max drawdown and Sharpe of an hourly equity curve."""
    if len(curve) < 2:
        return {'cagr': 0.0, 'maxdd': 0.0, 'sharpe': 0.0, 'total': 0.0}
    years = (curve.index[-1] - curve.index[0]).total_seconds() / (365 * 86400)
    total = curve.iloc[-1] / curve.iloc[0] - 1
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 and total > -1 else -1.0
    dd = (curve / curve.cummax() - 1).min()
    rets = curve.pct_change().dropna()
    sharpe = rets.mean() / rets.std() * math.sqrt(HOURS_PER_YEAR) if rets.std() > 0 else 0.0
    return {'cagr': cagr * 100, 'maxdd': dd * 100, 'sharpe': float(sharpe), 'total': total * 100}


def buy_and_hold(data, symbols, start, budget):
    """Equal-weight buy and hold of `symbols` from `start`, as an hourly curve."""
    closes = pd.concat({s: data[s]['Close'] for s in symbols}, axis=1).ffill()
    closes = closes[closes.index >= start].dropna()
    return (closes / closes.iloc[0]).mean(axis=1) * budget
