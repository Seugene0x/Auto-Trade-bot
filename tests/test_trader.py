"""trader.run() end to end against the fake Alpaca client."""
import argparse
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pandas as pd
import pytest
import requests
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderSide, OrderStatus, OrderType

import common
import safety
import trader
from conftest import ATRS, OPEN, PRICES, TECH, FakeClient, order
from strategy import MARKET_TZ


def msft_stop():
    return order('MSFT', 15, OrderSide.SELL, OrderType.TRAILING_STOP, OrderStatus.NEW,
                 stop_price='470', hwm='505')


# --- Orders, stops and idle cash -------------------------------------------------

def test_every_position_gets_a_broker_side_stop(env):
    env.history([(str(env.last_session()), 9_100)])
    c = env.run(FakeClient({'NVDA': 70}, cash=0))
    assert ('trail', 'NVDA', 70, '7.0%') in c.log
    assert c.protected() == {'NVDA'}


def test_sell_cancels_the_stop_first(env):
    env.history([(str(env.last_session()), 7_500)])
    c = env.run(FakeClient({'MSFT': 15}, orders=[msft_stop()]), sell={'MSFT'})
    assert c.log.index(('cancel', 'MSFT')) < c.log.index(('sell', 'MSFT', 15))
    assert 'MSFT' not in c.positions


def test_a_failed_position_check_restores_the_stop_and_keeps_the_slot(env, monkeypatch):
    env.history([(str(env.last_session()), 100_000)])
    c = FakeClient({'NVDA': 70, 'MSFT': 15, 'META': 10, 'GOOGL': 10}, orders=[msft_stop()], cash=50_000)

    def forbidden(symbol):                       # not a 404: the position may well still be open
        raise APIError('forbidden', requests.HTTPError(response=NS(status_code=403)))

    monkeypatch.setattr(c, 'get_open_position', forbidden)
    env.run(c, sell={'MSFT'}, buy={'SOXX'})
    assert ('sell', 'MSFT', 15) not in c.log and 'MSFT' in c.protected()   # stop put back
    assert 'SOXX' not in c.new_buys()            # the tech group is still 4 of 4


def fast_clock(monkeypatch):
    """wait_for_order polls for 30 s; let a test's open orders time out instantly."""
    ticks = iter(range(10 ** 9))
    monkeypatch.setattr(trader, 'time', NS(sleep=lambda s: None, monotonic=lambda: next(ticks)))


def four_tech_and_msft_stop():
    return FakeClient({'NVDA': 70, 'MSFT': 15, 'META': 10, 'GOOGL': 10}, orders=[msft_stop()], cash=50_000)


def test_a_partly_filled_buy_is_cancelled_and_only_its_filled_shares_get_a_stop(env, monkeypatch):
    fast_clock(monkeypatch)
    env.history([(str(env.last_session()), 100_000)])
    c = FakeClient(cash=100_000)
    c.fill_only[('buy', 'NVDA')] = 30                       # of the 69 shares ordered
    env.run(c, buy={'NVDA'})
    assert ('cancel', 'NVDA') in c.log and c.positions['NVDA'] == 30
    assert ('trail', 'NVDA', 30, '7.0%') in c.log
    assert not [o for o in c.orders.values() if o.type == OrderType.MARKET and o.status in OPEN]


def test_a_rejected_sell_puts_the_stop_back_and_keeps_the_slot(env):
    env.history([(str(env.last_session()), 100_000)])
    c = four_tech_and_msft_stop()
    c.fill_only[('sell', 'MSFT')] = 0
    env.run(c, sell={'MSFT'}, buy={'SOXX'})
    assert c.positions['MSFT'] == 15 and 'MSFT' in c.protected()
    assert 'SOXX' not in c.new_buys()                       # the tech group is still 4 of 4
    assert 'Sell not completed' in env.alerts


def test_a_partly_filled_sell_cancels_the_rest_and_protects_the_shares_left(env, monkeypatch):
    fast_clock(monkeypatch)
    env.history([(str(env.last_session()), 100_000)])
    c = four_tech_and_msft_stop()
    c.fill_only[('sell', 'MSFT')] = 5
    env.run(c, sell={'MSFT'}, buy={'SOXX'})
    assert c.positions['MSFT'] == 10 and ('trail', 'MSFT', 10, '7.0%') in c.log
    assert 'MSFT' in c.protected() and 'SOXX' not in c.new_buys()


def test_a_buy_whose_stop_is_rejected_alerts_and_the_next_run_adds_it(env):
    env.history([(str(env.last_session()), 100_000)])
    c = FakeClient(cash=100_000)
    c.reject_stops.add('NVDA')
    env.run(c, buy={'NVDA'})
    assert 'Trailing stop NOT placed' in env.alerts and 'NVDA' not in c.protected()
    c.reject_stops.clear()
    env.run(c)                                               # next run: the unprotected position gets its stop
    assert 'NVDA' in c.protected()


def test_buys_are_funded_from_idle_cash_and_protected(env):
    env.history([(str(env.last_session()), 78_075)])
    c = env.run(FakeClient({'NVDA': 70, 'MSFT': 15, 'BIL': 650}, orders=[msft_stop()], cash=2_000),
                buy=set(PRICES) - {'MSFT', 'BIL'}, sell={'MSFT'})
    first_bil_sale = next(i for i, a in enumerate(c.log) if a[:2] == ('sell', 'BIL'))
    first_buy = next(i for i, a in enumerate(c.log) if a[0] == 'buy')
    assert first_bil_sale < first_buy, 'BIL must be sold before buys that need the money'
    held = set(c.positions) - {'BIL'}
    assert held == c.protected()
    assert len(held & set(TECH)) <= 4, 'us_tech group cap'
    pv = float(c.get_account().portfolio_value)
    assert 0.0095 * pv <= c.cash <= 0.02 * pv + PRICES['BIL'], 'cash should sit near the 1% buffer'


def test_sale_proceeds_are_parked_in_idle_fund(env):
    env.history([(str(env.last_session()), 9_100)])
    c = env.run(FakeClient({'NVDA': 70}, cash=0), sell={'NVDA'})
    assert ('sell', 'NVDA', 70) in c.log and c.log[-1][:2] == ('buy', 'BIL')


def test_atr_model_uses_dollar_trails_and_risk_sizing(env, monkeypatch):
    monkeypatch.setitem(trader.CONFIG, 'risk_model', 'atr')
    env.history([(str(env.last_session()), 100_000)])
    c = env.run(FakeClient(cash=100_000), buy={'NVDA', 'V'})
    trails = {a[1]: a[3] for a in c.log if a[0] == 'trail'}
    assert trails['NVDA'] == pytest.approx(round(3 * ATRS['NVDA'], 2))
    spent = {a[1]: a[2] * PRICES[a[1]] for a in c.log if a[0] == 'buy' and a[1] != 'BIL'}
    assert spent['V'] > spent['NVDA'], 'the calmer stock gets the bigger position'


def test_filled_stop_is_reported_once(env):
    env.history([(str(env.last_session()), 100_000)])
    filled_at = datetime.now(timezone.utc) - timedelta(days=1)
    past = [order('AMD', 20, OrderSide.BUY, OrderType.MARKET, OrderStatus.FILLED, filled_qty='20',
                  filled_avg_price='400', filled_at=filled_at - timedelta(days=5)),
            order('AMD', 20, OrderSide.SELL, OrderType.TRAILING_STOP, OrderStatus.FILLED,
                  filled_qty='20', filled_avg_price='390.5', filled_at=filled_at, hwm='420')]
    c = FakeClient(cash=100_000, orders=past)
    env.run(c)
    env.run(c)
    assert env.alerts.count('Trailing stop triggered') == 1
    assert len(json.load(open(trader.STATE_FILE))['notified_stop_orders']) == 1


# --- Safety rails -----------------------------------------------------------------

def test_per_run_cap_on_new_positions(env):
    env.history([(str(env.last_session()), 100_000)])
    c = env.run(FakeClient(cash=100_000), buy=set(PRICES) - {'BIL'})
    assert len(c.new_buys()) == 4


def test_halt_blocks_buys_but_not_protection(env):
    env.history([(str(env.last_session()), 76_600)])
    safety.halt('testing')
    c = env.run(FakeClient({'NVDA': 70, 'MSFT': 15}, cash=60_000),
                buy={'V', 'SPY'}, sell={'MSFT'})
    assert c.new_buys() == [] and not any(a[1] == 'BIL' for a in c.log)
    assert ('trail', 'NVDA', 70, '7.0%') in c.log, 'stops are still placed while halted'
    assert ('sell', 'MSFT', 15) in c.log, 'exits still run while halted'


def test_daily_loss_trips_circuit_breaker(env):
    env.history([(str(env.last_session()), 100_000)])
    c = env.run(FakeClient(cash=95_000), buy={'V'})
    assert c.new_buys() == []
    assert 'circuit breaker' in safety.halt_reason()
    assert 'Circuit breaker tripped — new buys halted' in env.alerts


def test_drawdown_trips_circuit_breaker_and_resume_resets_peak(env):
    env.history([('2026-01-02', 120_000), (str(env.last_session()), 100_500)])
    c = env.run(FakeClient(cash=100_000), buy={'V'})
    assert c.new_buys() == [] and 'below its peak' in safety.halt_reason()

    resume = argparse.Namespace(halt=None, resume=True, status=False)
    with safety.run_lock():                       # a run in progress: wait, don't race its state save
        assert trader.control(resume) == 1 and safety.halt_reason()
    trader.control(resume)
    assert safety.halt_reason() is None
    c = env.run(FakeClient(cash=100_000), buy={'V'})
    assert c.new_buys() == ['V']


def test_price_mismatch_skips_only_that_ticker(env):
    env.history([(str(env.last_session()), 100_000)])
    env.reference['V'] = PRICES['V'] * 1.10
    c = env.run(FakeClient(cash=100_000), buy={'V', 'SPY'})
    assert c.new_buys() == ['SPY']


def test_price_check_failure_means_no_buys(env, monkeypatch):
    env.history([(str(env.last_session()), 100_000)])
    def down(symbols):
        raise ConnectionError('yfinance down')
    monkeypatch.setattr(trader, 'reference_prices', down)
    c = env.run(FakeClient(cash=100_000), buy={'V'})
    assert c.new_buys() == [] and 'Price check failed — no buys this run' in env.alerts


def test_reference_prices_keep_what_they_can_get(monkeypatch):
    def fake_get_data(symbol, period):
        if symbol == 'V':
            raise ValueError('No price data returned for V')
        return pd.DataFrame({'Close': [PRICES[symbol] - 1, PRICES[symbol]]})
    monkeypatch.setattr(trader, 'get_data', fake_get_data)
    assert trader.reference_prices({'SPY', 'V'}) == {'SPY': PRICES['SPY']}   # V: no buy, others fine
    with pytest.raises(ConnectionError):
        trader.reference_prices({'V'})                                        # nothing at all: no buys


# --- Earnings filter --------------------------------------------------------------

def test_no_new_position_right_before_earnings(env):
    env.history([(str(env.last_session()), 100_000)])
    today = datetime.now(MARKET_TZ).date()
    env.earnings['V']    = today + timedelta(days=2)    # inside the blackout
    env.earnings['MSFT'] = today + timedelta(days=30)   # far away
    c = env.run(FakeClient(cash=100_000), buy={'V', 'MSFT', 'SPY'})   # SPY: a fund, no date
    assert sorted(c.new_buys()) == ['MSFT', 'SPY']


def test_earnings_lookup_failure_does_not_block_buys(env, monkeypatch):
    env.history([(str(env.last_session()), 100_000)])
    def broken(ticker, today):
        raise ConnectionError('Yahoo down')
    monkeypatch.setattr(trader, 'next_earnings_date', broken)
    c = env.run(FakeClient(cash=100_000), buy={'V'})
    assert c.new_buys() == ['V']


def test_earnings_filter_can_be_turned_off(env, monkeypatch):
    env.history([(str(env.last_session()), 100_000)])
    monkeypatch.setattr(trader, 'EARNINGS_BLACKOUT', 0)
    env.earnings['V'] = datetime.now(MARKET_TZ).date()
    c = env.run(FakeClient(cash=100_000), buy={'V'})
    assert c.new_buys() == ['V']


# --- Heartbeat (dead man's switch) ------------------------------------------------

def test_heartbeat_pings_start_success_and_fail(monkeypatch):
    calls = []
    def post(url, data, timeout):
        calls.append((url, data))
        return NS(raise_for_status=lambda: None)
    monkeypatch.setattr(trader.requests, 'post', post)
    monkeypatch.setattr(trader, 'DRY_RUN', False)
    monkeypatch.setenv('HEALTHCHECK_URL', 'https://hc-ping.com/abc/')
    trader.heartbeat('start')
    trader.heartbeat('success')
    trader.heartbeat('fail', 'Bot crashed — KeyError')
    assert calls == [('https://hc-ping.com/abc/start', b''), ('https://hc-ping.com/abc', b''),
                     ('https://hc-ping.com/abc/fail', 'Bot crashed — KeyError'.encode())]


def test_heartbeat_is_silent_without_url_in_dry_runs_and_on_network_errors(monkeypatch):
    def post(url, data, timeout):
        raise requests.ConnectionError('offline')
    monkeypatch.setattr(trader.requests, 'post', post)
    monkeypatch.delenv('HEALTHCHECK_URL', raising=False)
    trader.heartbeat('success')                        # no URL: nothing sent
    monkeypatch.setenv('HEALTHCHECK_URL', 'https://hc-ping.com/abc')
    monkeypatch.setattr(trader, 'DRY_RUN', True)
    trader.heartbeat('success')                        # dry run: nothing sent
    monkeypatch.setattr(trader, 'DRY_RUN', False)
    trader.heartbeat('success')                        # network error: logged, never raised


def test_stale_data_is_not_traded_but_stays_protected(env):
    env.history([(str(env.last_session()), 7_500)])
    c = env.run(FakeClient({'MSFT': 15}, cash=0), sell={'MSFT'}, stale={'MSFT'})
    assert ('sell', 'MSFT', 15) not in c.log
    assert ('trail', 'MSFT', 15, '7.0%') in c.log


def test_negative_cash_halts(env):
    env.history([(str(env.last_session()), 100_000)])

    class BorrowingClient(FakeClient):
        calls = 0
        def get_account(self):
            self.calls += 1
            account = super().get_account()
            if self.calls > 1:
                account.cash = '-500.0'
            return account

    env.run(BorrowingClient(cash=100_000))
    assert 'margin' in safety.halt_reason()


def test_paper_mode_refuses_a_live_account(env):
    with pytest.raises(safety.SafetyError, match='LIVE account'):
        env.run(FakeClient(cash=100_000, account_number='LIVE987'))


def test_missed_runs_alert_once(env):
    env.history([(str(env.last_session() - timedelta(days=7)), 100_000)])
    c = FakeClient(cash=100_000)
    env.run(c)
    env.run(c)
    assert env.alerts.count('Missed runs detected') == 1


def test_live_mode_requires_confirmation(monkeypatch):
    monkeypatch.setitem(common.CONFIG, 'trading_mode', 'live')
    monkeypatch.delenv('CONFIRM_LIVE_TRADING', raising=False)
    with pytest.raises(RuntimeError, match='CONFIRM_LIVE_TRADING'):
        common.get_client()


def test_live_mode_requires_separate_live_keys(monkeypatch):
    monkeypatch.setitem(common.CONFIG, 'trading_mode', 'live')
    monkeypatch.setenv('CONFIRM_LIVE_TRADING', 'yes')
    monkeypatch.delenv('ALPACA_LIVE_API_KEY', raising=False)
    with pytest.raises(RuntimeError, match='ALPACA_LIVE_API_KEY'):
        common.get_client()
