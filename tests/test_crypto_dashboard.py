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
