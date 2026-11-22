"""Signal rules on synthetic price series (no downloads)."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest
from alpaca.data.enums import Adjustment, DataFeed

import strategy
from common import blocking_group, plan_position
from strategy import (MARKET_TZ, add_indicators, compute_signals, get_alpaca_data,
                      next_earnings_date, split_incomplete_bar)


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


# --- Alpaca daily bars (live data) ------------------------------------------------

class FakeBarsClient:
    """Returns bars shaped like alpaca-py's BarSet.df: (symbol, timestamp) index, UTC."""

    def __init__(self, bars):
        self.bars, self.requests = bars, []

    def get_stock_bars(self, req):
        self.requests.append(req)
        return NS(df=self.bars)


def alpaca_bars(symbol, days):
    stamps = [pd.Timestamp(d, tz=MARKET_TZ).tz_convert('UTC') for d in days]   # midnight NY
    idx = pd.MultiIndex.from_tuples([(symbol, ts) for ts in stamps], names=['symbol', 'timestamp'])
    n = len(days)
    return pd.DataFrame({'open': np.arange(n) + 100.0, 'high': np.arange(n) + 101.0,
                         'low': np.arange(n) + 99.0, 'close': np.arange(n) + 100.5,
                         'volume': np.full(n, 5e7), 'trade_count': 1e5, 'vwap': 100.0}, index=idx)


def test_alpaca_bars_are_shaped_like_yfinance():
    days = ['2026-11-18', '2026-11-19', '2026-11-20']
    df = get_alpaca_data('SPY', FakeBarsClient(alpaca_bars('SPY', days)))
    assert list(df.columns) == ['Open', 'High', 'Low', 'Close', 'Volume']
    assert [d.date() for d in df.index] == [date(2026, 11, d) for d in (18, 19, 20)]
    assert df.index.tz is None and (df.index == df.index.normalize()).all()   # session dates
    assert df['Close'].iloc[-1] == 102.5


def test_alpaca_request_uses_consolidated_adjusted_data_older_than_15_minutes():
    client = FakeBarsClient(alpaca_bars('SPY', ['2026-11-20']))
    now = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)            # 10:00 New York
    get_alpaca_data('SPY', client, now=now)
    req = client.requests[0]
    utc_now = now.replace(tzinfo=None)        # alpaca-py stores request times as naive UTC
    assert req.feed == DataFeed.SIP           # IEX volume is ~2% of the market: breaks the volume rule
    assert req.adjustment == Adjustment.ALL   # split- and dividend-adjusted, like yfinance
    assert req.end <= utc_now - timedelta(minutes=15)    # the free plan rejects newer SIP data
    assert (utc_now - req.start).days >= 365             # enough history for the 200-day average


def test_alpaca_todays_partial_bar_is_dropped_by_split():
    days = ['2026-11-19', '2026-11-20', '2026-11-23']                   # Monday's bar is forming
    df = get_alpaca_data('SPY', FakeBarsClient(alpaca_bars('SPY', days)))
    completed, _ = split_incomplete_bar(df, now=datetime(2026, 11, 23, 10, 0, tzinfo=MARKET_TZ))
    assert completed.index[-1].date() == date(2026, 11, 20)


def test_alpaca_empty_response_raises():
    with pytest.raises(ValueError, match='No Alpaca bars'):
        get_alpaca_data('SPY', FakeBarsClient(pd.DataFrame()))


# --- Earnings dates -------------------------------------------------------------

@pytest.mark.parametrize('calendar, expected', [
    ({'Earnings Date': [date(2027, 1, 27)]}, date(2027, 1, 27)),
    ({'Earnings Date': [date(2027, 1, 29), date(2027, 1, 27)]}, date(2027, 1, 27)),   # a window
    ({'Earnings Date': [date(2026, 11, 17)]}, None),     # already reported (Yahoo lags)
    ({}, None),                                           # funds have no calendar
])
def test_next_earnings_date(monkeypatch, calendar, expected):
    monkeypatch.setattr(strategy.yf, 'Ticker', lambda t: NS(calendar=calendar))
    assert next_earnings_date('MSFT', today=date(2026, 11, 22)) == expected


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
