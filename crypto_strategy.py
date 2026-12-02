"""Rule and backtest for the crypto bot (crypto_bot.py): hold one coin (Bitcoin) while its
daily close is above its `trend_days`-day average, otherwise hold cash.

Why this rule (Nov 2026): the earlier hourly-breakout rules lost 20% from 2022 on, with
29% of 126 trades winning. On Coinbase's daily Bitcoin prices from 2016, every average from
100 to 300 days returned about what holding did (+53-70% a year vs +56%) with smaller
crashes (-63% to -72% vs -84%), at about 7 trades a year. It's a crash softener, not a
market beater: it still fell 59% in 2018 and lost 24% in 2021's whipsaw.

Pure functions (no network), so the live bot, the backtest and the tests share them.
"""
import math

import pandas as pd


def trend_frame(closes, days):
    """Completed daily closes with their `days`-day average and whether the rule says hold."""
    f = pd.DataFrame({'close': closes.astype(float)})
    f['average'] = f['close'].rolling(days).mean()
    f = f.dropna()
    f['hold'] = f['close'] > f['average']
    return f


def simulate(closes, cfg, start=None):
    """Daily backtest: each day's close decides the next day's position, and every switch
    between coin and cash pays fee + slippage."""
    f = trend_frame(closes, cfg['trend_days'])
    if start is not None:
        f = f[f.index >= start]
    held = f['hold'].shift(1, fill_value=False).astype(float)
    switches = held.diff().abs().fillna(held.iloc[0] if len(held) else 0)
    cost = (cfg['fee_pct'] + cfg['slippage_pct']) / 100
    growth = 1 + held * f['close'].pct_change().fillna(0) - switches * cost
    return {'equity': growth.cumprod() * cfg['budget_usd'], 'trades': int(switches.sum()),
            'in_market': float(held.mean()) if len(held) else 0.0}


def buy_and_hold(closes, start, budget):
    c = closes[closes.index >= start].astype(float)
    return c / c.iloc[0] * budget


def curve_stats(curve):
    """Total, per-year return, worst drop and Sharpe of a daily equity curve, in %."""
    if len(curve) < 2:
        return {'total': 0.0, 'cagr': 0.0, 'maxdd': 0.0, 'sharpe': 0.0}
    years = (curve.index[-1] - curve.index[0]).days / 365.25
    total = curve.iloc[-1] / curve.iloc[0] - 1
    rets = curve.pct_change().dropna()
    return {'total': total * 100,
            'cagr': ((1 + total) ** (1 / years) - 1) * 100 if years > 0 and total > -1 else -100.0,
            'maxdd': (curve / curve.cummax() - 1).min() * 100,
            'sharpe': float(rets.mean() / rets.std() * math.sqrt(365)) if rets.std() > 0 else 0.0}
