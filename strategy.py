import pandas as pd
import yfinance as yf
from ta.momentum import RSIIndicator
from ta.trend import SMAIndicator, MACD as MACDIndicator

def get_data(ticker, period='2y', interval='1d'):
    df = yf.download(ticker, period=period, interval=interval, auto_adjust=True)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.dropna()
    return df

def add_indicators(df):
    close  = df['Close'].squeeze()
    volume = df['Volume'].squeeze()

    df['rsi']     = RSIIndicator(close=close, window=14).rsi()
    df['sma_50']  = SMAIndicator(close=close, window=50).sma_indicator()
    df['sma_200'] = SMAIndicator(close=close, window=200).sma_indicator()

    macd_obj       = MACDIndicator(close=close)
    df['macd']     = macd_obj.macd()
    df['macd_sig'] = macd_obj.macd_signal()

    df['vol_sma20'] = volume.rolling(20).mean()

    return df

def generate_rsi_signals(df, rsi_oversold=35, rsi_overbought=70):
    df           = df.copy()
    df['rsi_signal'] = 'none'

    macd_bullish = df['macd'] > df['macd_sig']
    high_vol     = df['Volume'] > df['vol_sma20']

    # Buy: oversold RSI + uptrend + MACD bullish + above average volume
    buy_condition = (
        (df['rsi'] < rsi_oversold) &
        (df['Close'] > df['sma_200']) &
        macd_bullish &
        high_vol
    )
    # Sell: overbought RSI + MACD turning bearish
    sell_condition = (
        (df['rsi'] > rsi_overbought) &
        ~macd_bullish
    )

    df.loc[buy_condition,  'rsi_signal'] = 'buy'
    df.loc[sell_condition, 'rsi_signal'] = 'sell'
    return df

def generate_sma_signals(df):
    df           = df.copy()
    df['sma_signal'] = 'none'

    high_vol = df['Volume'] > df['vol_sma20']

    # Golden cross must happen on above-average volume to confirm conviction
    golden_cross = (
        (df['sma_50'] > df['sma_200']) &
        (df['sma_50'].shift(1) <= df['sma_200'].shift(1)) &
        high_vol
    )
    # Death cross — no volume filter, exits are unconditional
    death_cross = (
        (df['sma_50'] < df['sma_200']) &
        (df['sma_50'].shift(1) >= df['sma_200'].shift(1))
    )

    df.loc[golden_cross, 'sma_signal'] = 'buy'
    df.loc[death_cross,  'sma_signal'] = 'sell'
    return df