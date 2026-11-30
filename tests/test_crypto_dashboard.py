"""The dashboard's crypto page: works without crypto keys, guards the run button, and the
15-minute call is recorded once per window however many processes ask."""
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import btc_predict as bp
import crypto_bot as cb
import crypto_dashboard as cd
import dashboard
from test_btc_predict import candles
from test_crypto import CFG, breakout_path, hourly


@pytest.fixture
def api(tmp_path, monkeypatch):
    dashboard._cache.clear()
    for var in ('CRYPTO_ALPACA_API_KEY', 'CRYPTO_ALPACA_SECRET_KEY'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cb, 'LOG_FILE', str(tmp_path / 'crypto.log'))
    monkeypatch.setattr(bp, 'FILES_DIR', str(tmp_path))
    monkeypatch.setattr(bp, 'PREDICTIONS', str(tmp_path / 'predictions.csv'))
    monkeypatch.setattr(bp, 'CANDLES_CSV', str(tmp_path / 'candles.csv'))
    return dashboard.app.test_client()


def test_page_works_before_the_crypto_account_exists(api):
    assert api.get('/crypto').status_code == 200
    d = api.get('/api/crypto/account').get_json()
    assert d['configured'] is False and d['budget'] == cb.BUDGET and d['runs'] == []


def test_coin_signals_need_no_keys(api, monkeypatch):
    path = breakout_path(1500)
    monkeypatch.setattr(cb, 'CFG', CFG)
    monkeypatch.setattr(cb, 'SYMBOLS', ['TEST/USD', 'NEW/USD'])
    monkeypatch.setattr(cb, 'get_data_client', lambda *a: None)
    monkeypatch.setattr(cb, 'load_bars', lambda *a, **k: {'TEST/USD': hourly(path), 'NEW/USD': hourly(path[:50])})
    monkeypatch.setattr(cb, 'latest_prices', lambda dc, s: {'TEST/USD': float(path[-1])})
    rows = {r['symbol']: r for r in api.get('/api/crypto/signals').get_json()['rows']}
    assert rows['TEST/USD']['signal'] == 'buy' and rows['TEST/USD']['to_breakout_pct'] < 0
    assert 'error' in rows['NEW/USD']                                     # too little history: says so


def test_run_button_only_works_from_the_page_itself(api, monkeypatch):
    calls = []
    monkeypatch.setattr(cd.subprocess, 'run', lambda cmd, **kw: calls.append(cmd) or
                        type('R', (), {'returncode': 0, 'stdout': 'ok', 'stderr': ''})())
    assert api.get('/api/crypto/run').status_code == 405
    assert api.post('/api/crypto/run', json={'dry': False}, headers={'Origin': 'https://evil.example'}).status_code == 403
    res = api.post('/api/crypto/run', json={}, headers={'Origin': 'http://localhost'})
    assert res.get_json()['dry'] is True and calls[-1][-1] == '--dry-run'


def test_each_window_is_called_once_and_only_after_its_last_candle(api, monkeypatch):
    df = candles(96 * 100)
    window = df.index[-1] + bp.WINDOW                                    # the window that just opened
    now = window.to_pydatetime() + timedelta(seconds=30)
    monkeypatch.setattr(bp, 'fetch_candles', lambda start, end: df)
    monkeypatch.setattr(bp, 'kalshi_get', lambda path, **p: {'markets': []})   # no network in tests
    first = bp.update(now)
    second = bp.update(now + timedelta(minutes=5))                       # same window, later poll
    assert first['current']['window_start'] == window.isoformat() == second['current']['window_start']
    assert [r['window_start'] for r in bp.read_predictions()] == [window.isoformat()]

    monkeypatch.setattr(bp, 'fetch_candles', lambda start, end: df.iloc[:-1])   # last candle not published
    late = bp.update(now + timedelta(minutes=15))
    assert late['current'] is None and late['ready'] is False


def test_watch_list_shows_alpaca_memecoins_and_only_new_coins_with_real_money(api, monkeypatch):
    now_ms = datetime.now(timezone.utc).timestamp() * 1000
    hours = pd.date_range(end=datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0),
                          periods=169, freq='h')
    monkeypatch.setitem(cb.CFG, 'watch_only', ['PEPE/USD', 'GONE/USD'])
    monkeypatch.setattr(cb, 'load_bars', lambda client, symbols, start, end=None: {   # PEPE doubles over the week
        'PEPE/USD': pd.DataFrame({'Close': np.linspace(0.000005, 0.00001, 169)}, index=hours)})

    def pair(symbol, liquidity, hours_old, address):
        return {'baseToken': {'address': symbol, 'symbol': symbol, 'name': symbol.title()}, 'pairAddress': address,
                'liquidity': {'usd': liquidity}, 'pairCreatedAt': now_ms - hours_old * 3.6e6, 'priceUsd': '0.0021',
                'priceChange': {'h24': 140.0}, 'marketCap': 2_100_000}

    def get(url, **kw):
        body = ([{'chainId': 'solana', 'tokenAddress': a} for a in ('GOOD', 'TINY', 'OLD')] +
                [{'chainId': 'bad/../chain', 'tokenAddress': 'X'}]           # never put into a URL
                if url.endswith('/token-profiles/latest/v1') else
                [pair('GOOD', 80_000, 3, 'pairA'), pair('GOOD', 9_000, 3, 'pairB'),   # its most-traded pair wins
                 pair('TINY', 5_000, 1, 'pairC'), pair('OLD', 900_000, 24 * 10, 'pairD')])
        return type('R', (), {'json': lambda self: body, 'raise_for_status': lambda self: None})()
    monkeypatch.setattr(cd.requests, 'get', get)

    w = api.get('/api/crypto/watch').get_json()
    pepe, gone = w['alpaca']
    assert pepe['symbol'] == 'PEPE/USD' and pepe['change_7d'] == pytest.approx(100, abs=0.5)
    assert 'error' in gone                                                       # Alpaca had no prices for it
    assert [(r['symbol'], r['url']) for r in w['new']] == [('GOOD', 'https://dexscreener.com/solana/pairA')]


def test_watch_list_halves_fail_on_their_own(api, monkeypatch):
    monkeypatch.setitem(cb.CFG, 'watch_only', [])
    def down(url, **kw):
        raise cd.requests.ConnectionError('DexScreener unreachable')
    monkeypatch.setattr(cd.requests, 'get', down)
    w = api.get('/api/crypto/watch').get_json()
    assert w['alpaca'] == [] and 'DexScreener unreachable' in w['new_error']
