"""Dashboard API: what it reports, and who it lets in."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest
from alpaca.trading.enums import OrderSide, OrderStatus, OrderType

import dashboard
import safety
from conftest import PRICES, FakeClient, order
from strategy import MARKET_TZ, compute_signals
from test_strategy import dip_and_bounce


@pytest.fixture
def api(env, monkeypatch):
    """Flask test client over the fake Alpaca account, with no network calls."""
    dashboard._cache.clear()
    # SPY closes the day before the first snapshot, mid-way, and after the last one (which must not count)
    monkeypatch.setattr(dashboard, 'benchmark_closes', lambda start: pd.Series(
        [500.0, 510.0, 999.0], index=pd.to_datetime([start - timedelta(days=1), start + timedelta(days=1),
                                                      env.last_session() + timedelta(days=1)])))
    monkeypatch.setattr(dashboard, 'schedule_slots', lambda: [(d, 10, 0) for d in range(1, 6)])
    monkeypatch.setattr(dashboard, 'docker_schedule', lambda: None)
    monkeypatch.setattr(dashboard, 'log_lines', lambda: [])
    env.api = dashboard.app.test_client()
    return env


def use_client(monkeypatch, client):
    monkeypatch.setattr(dashboard, 'get_client', lambda: client)
    return client


# --- Overview -------------------------------------------------------------------

def test_overview_reports_stops_limits_and_allocation(api, monkeypatch):
    api.history([('2026-11-02', 30_000), (str(api.last_session()), 25_000)])
    stop = order('NVDA', 70, OrderSide.SELL, OrderType.TRAILING_STOP, OrderStatus.NEW, stop_price='117')
    use_client(monkeypatch, FakeClient({'NVDA': 70, 'MSFT': 10, 'BIL': 100}, orders=[stop], cash=1_000))
    d = api.api.get('/api/overview').get_json()

    by_symbol = {p['symbol']: p for p in d['positions']}
    assert by_symbol['NVDA']['stop'] == 117 and by_symbol['NVDA']['room_to_stop_pct'] == 10.0
    assert by_symbol['BIL']['idle'] and by_symbol['BIL']['protected']        # parked cash needs no stop
    assert d['risk']['unprotected'] == ['MSFT']                               # flagged for the alert
    assert d['risk']['slots'] == {'held': 2, 'max': 11}
    assert d['risk']['groups'] == [{'name': 'us_tech', 'held': 2, 'max': 4}]

    pv = 70 * PRICES['NVDA'] + 10 * PRICES['MSFT'] + 100 * PRICES['BIL'] + 1_000
    assert d['risk']['drawdown']['peak'] == 30_000
    assert d['risk']['drawdown']['pct'] == round((pv / 30_000 - 1) * 100, 2)  # same math as the breaker
    assert d['allocation'] == {'invested': 70 * PRICES['NVDA'] + 10 * PRICES['MSFT'],
                               'parked': 100 * PRICES['BIL'], 'cash': 1_000}
    assert [p['return_pct'] for p in d['equity']['benchmark']] == [0.0, 2.0]   # SPY 500 -> 510, not 999
    assert d['schedule']['installed'] and d['schedule']['next_run']


def test_overview_reports_errors_as_json(api, monkeypatch):
    def down():
        raise ConnectionError('Alpaca unreachable')
    monkeypatch.setattr(dashboard, 'get_client', down)
    res = api.api.get('/api/overview')
    assert res.status_code == 500 and 'Alpaca unreachable' in res.get_json()['error']


# --- Who can talk to it ------------------------------------------------------------

def test_only_localhost_hosts_are_served(api):
    assert api.api.get('/', headers={'Host': 'evil.example:5001'}).status_code == 403   # DNS rebinding


def test_run_needs_a_json_post_from_the_dashboard_itself(api, monkeypatch):
    calls = []
    monkeypatch.setattr(dashboard.subprocess, 'run',
                        lambda cmd, **kw: calls.append(cmd) or NS(returncode=0, stdout='ok', stderr=''))
    assert api.api.get('/api/run').status_code == 405                          # GET can't start a run
    assert api.api.post('/api/run', data='dry=false').status_code == 403      # plain form post
    assert api.api.post('/api/run', json={'dry': False},
                        headers={'Origin': 'https://evil.example'}).status_code == 403
    assert calls == []

    res = api.api.post('/api/run', json={}, headers={'Origin': 'http://localhost'})
    assert res.status_code == 200 and res.get_json()['dry'] is True           # preview unless told otherwise
    assert calls[-1][-1] == '--dry-run'


def test_your_tailscale_name_is_served_and_can_start_a_preview(api, monkeypatch):
    calls = []
    monkeypatch.setattr(dashboard.subprocess, 'run',
                        lambda cmd, **kw: calls.append(cmd) or NS(returncode=0, stdout='ok', stderr=''))
    monkeypatch.setattr(dashboard, 'LOCAL_HOSTS', dashboard.LOCAL_HOSTS | {'my-mac.tail1234.ts.net'})
    mac = {'Host': 'my-mac.tail1234.ts.net'}                                  # as `tailscale serve` forwards it
    assert api.api.get('/', headers=mac).status_code == 200
    assert api.api.get('/', headers={'Host': 'other-mac.tail1234.ts.net'}).status_code == 403
    res = api.api.post('/api/run', json={}, headers={**mac, 'Origin': 'https://my-mac.tail1234.ts.net'})
    assert res.status_code == 200 and calls


# --- Signals, schedule and run history ----------------------------------------------

def test_signal_row_shows_how_close_a_ticker_is_to_a_buy():
    df = compute_signals(dip_and_bounce(), rsi_oversold=35, lookback=3)
    buy_bar = int(np.flatnonzero(df['buy'].to_numpy())[-1])
    row = dashboard.signal_row('TEST', df.iloc[:buy_bar + 1], 123.0, datetime(2026, 11, 23).date())
    assert row['signal'] == 'buy' and row['met'] == 4
    assert all(c['met'] for c in row['conditions'])
    assert row['reasons'] and row['price'] == 123.0 and len(row['spark']) == dashboard.SPARK_DAYS


def test_next_scheduled_run_follows_launchd_weekdays():
    slots = [(d, 10, 0) for d in range(1, 6)]                                 # Mon-Fri 10:00
    assert dashboard.next_scheduled_run(slots, datetime(2026, 11, 20, 9, 0)) == datetime(2026, 11, 20, 10, 0)
    assert dashboard.next_scheduled_run(slots, datetime(2026, 11, 20, 11, 0)) == datetime(2026, 11, 23, 10, 0)


def test_runs_are_grouped_and_labelled_from_the_log():
    lines = [
        '2026-11-19 10:00:01,000 | INFO | ' + '=' * 55 + ' [PAPER]',
        '2026-11-19 10:00:02,000 | INFO | MSFT | $485.34 | bar 2026-11-18 | RSI 35.0',
        '2026-11-19 10:00:03,000 | INFO | BUY signal on V — buying 22 shares',
        '2026-11-19 10:00:04,000 | INFO | ' + '=' * 55,
        '2026-11-20 10:00:01,000 | INFO | ' + '=' * 55 + ' [PAPER]',
        '2026-11-20 10:00:02,000 | ERROR | Bot crashed',
        'Traceback (most recent call last):',
        "2026-11-21 10:00:01,000 | ERROR | SAFETY: trading_mode is 'paper' but the API keys belong to a LIVE account",
    ]
    runs = dashboard.recent_runs([e for e in map(dashboard.parse_log_line, lines) if e])
    assert [r['status'] for r in runs] == ['refused to run', 'crashed', 'completed']
    assert [l['msg'] for l in runs[2]['lines']] == ['BUY signal on V — buying 22 shares']   # ticker rows dropped
    assert runs[1]['errors'] == 1


def test_lines_repeated_across_rotated_logs_are_read_once(tmp_path, monkeypatch):
    run = ['2026-11-20 09:35:03,138 | INFO | ' + '=' * 55,
           '2026-11-20 09:35:03,141 | INFO | Portfolio: $99,389.74 | Cash: $99,389.74',
           '2026-11-20 09:35:06,002 | INFO | ' + '=' * 55]
    (tmp_path / 'trades.log.2026-11-12').write_text('\n'.join(run) + '\n')
    (tmp_path / 'trades.log').write_text('\n'.join(run) + '\n')
    monkeypatch.setattr(dashboard, 'DATA_DIR', str(tmp_path))
    assert dashboard.log_lines() == run


def test_older_logs_without_the_mode_header_still_group_into_runs():
    lines = []
    for day in ('18', '19'):
        lines += [f'2026-11-{day} 09:35:03,000 | INFO | ' + '=' * 55,
                  f'2026-11-{day} 09:35:04,000 | INFO | Portfolio: $99,389.74 | Cash: $99,389.74',
                  f'2026-11-{day} 09:35:05,000 | INFO | MSFT — no action',
                  f'2026-11-{day} 09:35:06,000 | INFO | ' + '=' * 55]
    runs = dashboard.recent_runs([e for e in map(dashboard.parse_log_line, lines) if e])
    assert [(r['start'][:10], r['status'], len(r['lines'])) for r in runs] == \
        [('2026-11-19', 'completed', 1), ('2026-11-18', 'completed', 1)]


def test_loss_metrics_match_the_circuit_breaker(monkeypatch):
    monkeypatch.setattr(safety, 'SAFETY', {'max_daily_loss_pct': 3, 'max_drawdown_pct': 15})
    history = [('2026-11-01', 120_000.0), ('2026-11-20', 100_000.0)]
    m = safety.loss_metrics(96_000, history)
    assert m['daily_change_pct'] == pytest.approx(-4.0) and m['drawdown_pct'] == pytest.approx(-20.0)
    assert 'fell -4.0%' in safety.loss_limit_breach(96_000, history)


def test_watchlist_change_is_todays_move_in_market_hours_and_the_last_sessions_otherwise():
    df = pd.DataFrame({'Close': [100.0, 101.0]}, index=pd.to_datetime(['2026-11-24', '2026-11-25']))
    wed_2pm = datetime(2026, 11, 26, 14, 0, tzinfo=MARKET_TZ)
    assert dashboard.day_change(106.05, df, wed_2pm) == pytest.approx(5.0)          # NVDA up 5% today
    assert dashboard.day_change(106.05, df, wed_2pm.replace(hour=8)) == pytest.approx(1.0)   # before the open
    assert dashboard.day_change(None, df, wed_2pm) == pytest.approx(1.0)            # no live price
