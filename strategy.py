from datetime import datetime, time
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from ta.momentum import RSIIndicator
from ta.trend import SMAIndicator, MACD as MACDIndicator
from ta.volatility import AverageTrueRange

MARKET_TZ    = ZoneInfo('America/New_York')
MARKET_CLOSE = time(16, 0)

# Human-readable labels for each rule, used in logs, Discord and the dashboard
REASON_LABELS = {
    'rsi_dip':      'RSI dip: oversold recently + MACD turning up + above-avg volume + above SMA200',
    'golden_cross': 'Golden cross: SMA50 crossed above SMA200 on above-avg volume',
    'rsi_overbought': 'RSI overbought + MACD below signal',
    'death_cross':  'Death cross: SMA50 crossed below SMA200',
}


def get_data(ticker, period='2y', interval='1d', start=None, end=None):
    if start is not None:
        df = yf.download(ticker, start=start, end=end, interval=interval,
                         auto_adjust=True, progress=False)
    else:
        df = yf.download(ticker, period=period, interval=interval,
                         auto_adjust=True, progress=False)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if getattr(df.index, 'tz', None) is not None:
        df.index = df.index.tz_localize(None)   # daily bars: keep the exchange date
    df = df.dropna()
    if df.empty:
        raise ValueError(f'No price data returned for {ticker}')
    return df


def split_incomplete_bar(df, now=None):
    """Separate today's still-forming daily bar from the completed history.

    During market hours yfinance's last daily row is *today*, holding only the
    volume traded so far and the current price as 'Close'. Signals must be
    computed on completed bars only. Returns (completed_df, latest_price).
    """
    now = now or datetime.now(MARKET_TZ)
    latest_price = float(df['Close'].iloc[-1])
    if df.index[-1].date() == now.date() and now.time() < MARKET_CLOSE:
        return df.iloc[:-1], latest_price
    return df, latest_price


def add_indicators(df):
    df     = df.copy()
    close  = df['Close'].squeeze()
    volume = df['Volume'].squeeze()

    df['rsi']     = RSIIndicator(close=close, window=14).rsi()
    df['sma_50']  = SMAIndicator(close=close, window=50).sma_indicator()
    df['sma_200'] = SMAIndicator(close=close, window=200).sma_indicator()

    macd_obj        = MACDIndicator(close=close)
    df['macd']      = macd_obj.macd()
    df['macd_sig']  = macd_obj.macd_signal()
    df['macd_hist'] = df['macd'] - df['macd_sig']

    df['vol_sma20'] = volume.rolling(20).mean()

    # Average True Range: the stock's typical daily move in dollars (used for stops/sizing)
    atr = AverageTrueRange(high=df['High'].squeeze(), low=df['Low'].squeeze(),
                           close=close, window=14).average_true_range()
    df['atr'] = atr.where(atr > 0)   # ta returns 0 during warm-up; treat as missing
    return df


def _within(cond, lookback):
    """True if `cond` was true on any of the last `lookback` bars (inclusive)."""
    return cond.astype(int).rolling(lookback, min_periods=1).max().astype(bool)


def generate_rsi_signals(df, rsi_oversold=35, rsi_overbought=70, lookback=3):
    df = df.copy()
    df['rsi_signal'] = 'none'

    high_vol       = df['Volume'] > df['vol_sma20']
    macd_turning_up = df['macd_hist'] > df['macd_hist'].shift(1)

    # Buy the bounce, not the bottom: RSI was oversold within the last
    # `lookback` bars and MACD momentum is now turning up. (Requiring RSI < 35
    # and MACD > signal on the same bar almost never happens — the two
    # conditions are close to mutually exclusive.)
    buy_condition = (
        _within(df['rsi'] < rsi_oversold, lookback) &
        (df['Close'] > df['sma_200']) &
        macd_turning_up &
        high_vol
    )
    # Sell: overbought RSI + MACD below its signal line
    sell_condition = (
        (df['rsi'] > rsi_overbought) &
        (df['macd'] <= df['macd_sig'])
    )

    df.loc[buy_condition,  'rsi_signal'] = 'buy'
    df.loc[sell_condition, 'rsi_signal'] = 'sell'
    return df


def generate_sma_signals(df, lookback=3):
    df = df.copy()
    df['sma_signal'] = 'none'

    high_vol   = df['Volume'] > df['vol_sma20']
    above      = df['sma_50'] > df['sma_200']
    below      = df['sma_50'] < df['sma_200']
    cross_up   = above & (df['sma_50'].shift(1) <= df['sma_200'].shift(1))
    cross_down = below & (df['sma_50'].shift(1) >= df['sma_200'].shift(1))

    # A cross is a one-day event. Keep it valid for `lookback` bars (as long as
    # the averages haven't crossed back) so a missed run doesn't lose it.
    golden_cross = _within(cross_up & high_vol, lookback) & above
    death_cross  = _within(cross_down, lookback) & below

    df.loc[golden_cross, 'sma_signal'] = 'buy'
    df.loc[death_cross,  'sma_signal'] = 'sell'
    return df


def compute_signals(df, rsi_oversold=35, rsi_overbought=70, lookback=3):
    """Indicators + both signal families + combined buy/sell columns.

    This is the single source of truth used by trader.py, backtest.py and the
    dashboard, so the backtest tests exactly what runs live.
    """
    df = add_indicators(df)
    df = generate_rsi_signals(df, rsi_oversold, rsi_overbought, lookback)
    df = generate_sma_signals(df, lookback)

    rsi_buy, rsi_sell = df['rsi_signal'] == 'buy', df['rsi_signal'] == 'sell'
    sma_buy, sma_sell = df['sma_signal'] == 'buy', df['sma_signal'] == 'sell'

    df['sell'] = rsi_sell | sma_sell
    df['buy']  = (rsi_buy | sma_buy) & ~df['sell']   # never buy into an active exit signal
    return df


def signal_reasons(row):
    """List the rule keys that fired on a row from compute_signals()."""
    reasons = []
    if row['buy']:
        if row['rsi_signal'] == 'buy':
            reasons.append('rsi_dip')
        if row['sma_signal'] == 'buy':
            reasons.append('golden_cross')
    if row['sell']:
        if row['rsi_signal'] == 'sell':
            reasons.append('rsi_overbought')
        if row['sma_signal'] == 'sell':
            reasons.append('death_cross')
    return reasons


def describe(reasons):
    return ' | '.join(REASON_LABELS[r] for r in reasons) or 'none'


def strategy_params(cfg):
    """Pull the signal parameters out of config.json."""
    return {
        'rsi_oversold':   cfg['rsi_oversold'],
        'rsi_overbought': cfg['rsi_overbought'],
        'lookback':       cfg.get('signal_lookback_days', 3),
    }
