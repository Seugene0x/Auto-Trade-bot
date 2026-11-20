"""Signal rules on synthetic price series (no downloads)."""
from datetime import datetime

import numpy as np
import pandas as pd
import pytest

from common import blocking_group, plan_position
from strategy import MARKET_TZ, add_indicators, compute_signals, split_incomplete_bar


def make_df(close, volume=None, start='2020-01-01'):
    idx = pd.bdate_range(start, periods=len(close))
    close = pd.Series(np.asarray(close, dtype=float), index=idx)
    vol = pd.Series(1e6 if volume is None else np.asarray(volume, dtype=float), index=idx)
    return pd.DataFrame({'Open': close, 'High': close * 1.01, 'Low': close * 0.99,
                         'Close': close, 'Volume': vol}, index=idx)


def first_golden_cross(df):
    ind = add_indicators(df)
    cross = (ind['sma_50'] > ind['sma_200']) & (ind['sma_50'].shift(1) <= ind['sma_200'].shift(1))
    return int(np.flatnonzero(cross.to_numpy())[0])


# --- Today's half-formed bar --------------------------------------------------

def test_incomplete_bar_dropped_during_market_hours():
    df = make_df([10, 11, 12])
    today = df.index[-1].date()
    completed, live = split_incomplete_bar(df, now=datetime(today.year, today.month, today.day,
                                                            10, 0, tzinfo=MARKET_TZ))
    assert len(completed) == 2 and live == 12


def test_bar_kept_after_the_close():
    df = make_df([10, 11, 12])
    today = df.index[-1].date()
    completed, _ = split_incomplete_bar(df, now=datetime(today.year, today.month, today.day,
                                                         16, 30, tzinfo=MARKET_TZ))
    assert len(completed) == 3


def test_yesterdays_bar_never_dropped():
    df = make_df([10, 11, 12])
    d = df.index[-1] + pd.Timedelta(days=1)
    completed, _ = split_incomplete_bar(df, now=datetime(d.year, d.month, d.day, 10, 0, tzinfo=MARKET_TZ))
    assert len(completed) == 3


# --- Golden / death cross ---------------------------------------------------------

def test_golden_cross_stays_valid_for_lookback_days():
    close = np.r_[np.linspace(200, 100, 300), np.linspace(100, 220, 200)]
    pos = first_golden_cross(make_df(close))
    volume = np.full(len(close), 1e6)
    volume[pos] = 5e6                                   # cross confirmed by volume
    out = compute_signals(make_df(close, volume), lookback=3)
    assert out['sma_signal'].iloc[pos:pos + 3].eq('buy').all()
    assert out['sma_signal'].iloc[pos + 3] == 'none'
    assert not out['sma_signal'].iloc[:pos].eq('buy').any()


def test_golden_cross_needs_volume():
    close = np.r_[np.linspace(200, 100, 300), np.linspace(100, 220, 200)]
    out = compute_signals(make_df(close), lookback=3)       # flat volume: never above average
    assert not out['sma_signal'].eq('buy').any()


def test_no_false_cross_when_the_200_day_average_warms_up():
    close = np.linspace(100, 300, 400)                      # SMA50 > SMA200 from the first valid bar
    volume = np.linspace(1e6, 3e6, 400)                     # always above its 20-day average
    out = compute_signals(make_df(close, volume), lookback=3)
    assert not out['sma_signal'].eq('buy').any()


# --- RSI dip buy ----------------------------------------------------------------

def dip_and_bounce(drop=0.975, bounce_volume=3e6):
    up = np.linspace(50, 200, 300)                          # strong uptrend
    down = 200 * drop ** np.arange(1, 9)                    # 8-day selloff
    bounce = down[-1] * 1.02 ** np.arange(1, 4)             # 3-day bounce
    close = np.r_[up, down, bounce]
    volume = np.full(len(close), 1e6)
    volume[-3:] = bounce_volume
    return make_df(close, volume)


def test_rsi_dip_buy_fires_on_the_bounce():
    out = compute_signals(dip_and_bounce(), rsi_oversold=35, lookback=3)
    assert out['rsi'].iloc[-4] < 35, 'setup: the selloff should push RSI below 35'
    assert out['rsi_signal'].iloc[-3:].eq('buy').any()


def test_rsi_dip_buy_needs_volume():
    out = compute_signals(dip_and_bounce(bounce_volume=1e6), lookback=3)
    assert not out['rsi_signal'].iloc[-3:].eq('buy').any()


def test_rsi_dip_buy_needs_uptrend():
    out = compute_signals(dip_and_bounce(drop=0.90), lookback=3)   # crash below the 200-day SMA
    assert out['Close'].iloc[-1] < out['sma_200'].iloc[-1]
    assert not out['rsi_signal'].iloc[-3:].eq('buy').any()


def test_never_buy_and_sell_on_the_same_bar():
    for df in (dip_and_bounce(), make_df(np.r_[np.linspace(200, 100, 300), np.linspace(100, 220, 200)])):
        out = compute_signals(df)
        assert not (out['buy'] & out['sell']).any()


# --- Position sizing and group caps ---------------------------------------------

CFG = {'risk_model': 'fixed', 'max_positions': 10, 'stop_loss_pct': 0.07,
       'atr_stop_multiple': 3, 'risk_per_trade_pct': 0.5, 'max_position_pct': 15}


def test_fixed_sizing_is_equal_dollar():
    plan = plan_position(CFG, 100_000, 100.0)
    assert plan['shares'] == 100 and plan['trail_percent'] == 7.0 and plan['trail_price'] is None


def test_atr_sizing_risks_a_fixed_fraction():
    plan = plan_position(dict(CFG, risk_model='atr'), 100_000, 100.0, atr=2.0)
    assert plan['trail_price'] == 6.0                       # 3 x ATR
    assert plan['shares'] == 83                             # $500 risk / $6 stop distance
    capped = plan_position(dict(CFG, risk_model='atr'), 100_000, 100.0, atr=0.2)
    assert capped['shares'] == 150                          # 15% position cap


def test_atr_sizing_falls_back_to_percent_without_atr():
    plan = plan_position(dict(CFG, risk_model='atr'), 100_000, 100.0, atr=float('nan'))
    assert plan['trail_percent'] == 7.0


@pytest.mark.parametrize('held, blocked', [({'A', 'B'}, 'tech'), ({'A'}, None), ({'X', 'Y'}, None)])
def test_group_cap(held, blocked):
    groups = {'tech': {'tickers': ['A', 'B', 'C'], 'max_positions': 2}}
    assert blocking_group('C', held, groups) == blocked
