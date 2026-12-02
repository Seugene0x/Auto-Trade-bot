"""The crypto bot: its trend rule on synthetic prices, and full runs against a fake Alpaca
account (no network, no keys, no files outside tmp_path)."""
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd
import pytest
import requests

import crypto_bot as cb
import crypto_strategy as cs

# A 5-day average keeps the synthetic price paths short; the rule is the same at 200 days
CFG = dict(cb.CFG, trend_days=5)
RISING, FALLING = [50_000 + 1_000 * i for i in range(10)], [60_000 - 1_000 * i for i in range(10)]


def daily(closes, last_day=None):
    """Completed daily closes ending yesterday (UTC), like load_daily returns."""
    last_day = last_day or pd.Timestamp(datetime.now(timezone.utc).date() - timedelta(days=1), tz='UTC')
    return pd.Series(np.asarray(closes, float), index=pd.date_range(end=last_day, periods=len(closes), freq='D'))


# --- The rule --------------------------------------------------------------------

def test_holds_when_the_close_is_above_its_average():
    f = cs.trend_frame(daily([100, 100, 100, 100, 100, 110, 90]), 5)
    assert f['hold'].tolist() == [False, True, False]     # 100 = average: not above; 110 above; 90 below


def test_backtest_acts_on_the_next_day_and_pays_for_each_switch():
    cfg = dict(CFG, budget_usd=1_000, fee_pct=0.25, slippage_pct=0.05)
    closes = daily([100] * 5 + [110, 121, 121])            # crosses above on day 6, held from day 7
    res = cs.simulate(closes, cfg)
    assert res['trades'] == 1                               # one buy, no sell yet
    # day 6's close decides: no gain on day 6 itself; day 7's +10% is earned, less the 0.30% buy
    assert res['equity'].iloc[-1] == pytest.approx(1_000 * (1 + 0.10 - 0.003))


# --- Live runs against a fake account ---------------------------------------------

class FakeCryptoClient:
    """Enough of TradingClient for crypto_bot.run(), with brokerage-like checks."""

    def __init__(self, prices, cash=10_000.0, positions=None, account_number='PA999', account_id='crypto-acct'):
        self.prices, self.cash = prices, cash
        self.positions = dict(positions or {})
        self.orders, self.log = {}, []
        self.account_number, self.id = account_number, account_id

    def get_account(self):
        equity = self.cash + sum(q * self.prices[s] for s, q in self.positions.items())
        return NS(id=self.id, account_number=self.account_number, equity=str(equity), cash=str(self.cash),
                  non_marginable_buying_power=str(self.cash), trading_blocked=False, account_blocked=False,
                  crypto_status='ACTIVE')

    def get_all_assets(self, req):
        return [NS(symbol=s, tradable=True, min_order_size='0.0001', min_trade_increment='0.000000001',
                   price_increment='0.000000001') for s in self.prices]

    def get_all_positions(self):
        return [NS(symbol=s.replace('/', ''), qty=str(q)) for s, q in self.positions.items() if q > 1e-12]

    def get_order_by_id(self, oid):
        return self.orders[oid]

    def submit_order(self, req):
        s, side, px = req.symbol, req.side.value, self.prices[req.symbol]
        if side == 'buy':
            assert req.notional <= self.cash + 1e-6, f'bought {s} beyond available cash'
            qty = req.notional / px * 0.9975                  # Alpaca takes the fee in the coin
            self.cash -= req.notional
            self.positions[s] = self.positions.get(s, 0) + qty
        else:
            qty = req.qty
            assert qty <= self.positions.get(s, 0) + 1e-9, f'sold more {s} than held'
            self.positions[s] -= qty
            self.cash += qty * px * 0.9975
        self.log.append((side, s, round(req.notional or qty, 6)))
        o = NS(id=str(uuid.uuid4()), symbol=s, qty=str(qty), side=req.side, type=NS(value='market'),
               status='filled', filled_qty=str(qty), filled_avg_price=str(px))
        self.orders[o.id] = o
        return o


@pytest.fixture
def bot(tmp_path, monkeypatch):
    for name, filename in {'STATE_FILE': 'state.json', 'HISTORY_CSV': 'history.csv',
                           'HALT_FILE': 'HALT', 'LOCK_FILE': '.lock'}.items():
        monkeypatch.setattr(cb, name, str(tmp_path / filename))
    monkeypatch.setattr(cb, 'FILES_DIR', str(tmp_path))
    monkeypatch.setattr(cb, 'DRY_RUN', False)
    monkeypatch.setattr(cb, 'CFG', CFG)
    monkeypatch.setattr(cb, 'TREND_DAYS', CFG['trend_days'])
    monkeypatch.setenv('CRYPTO_ALPACA_API_KEY', 'crypto-key')
    monkeypatch.setenv('CRYPTO_ALPACA_SECRET_KEY', 'crypto-secret')
    for var in ('ALPACA_API_KEY', 'ALPACA_LIVE_API_KEY', 'CRYPTO_DISCORD_WEBHOOK_URL',
                'DISCORD_WEBHOOK_URL', 'CRYPTO_HEALTHCHECK_URL'):
        monkeypatch.delenv(var, raising=False)
    alerts, reference = [], {}
    prices = {'BTC/USD': 60_000.0}
    ns = NS(prices=prices, reference=reference, alerts=alerts, tmp=tmp_path, monkeypatch=monkeypatch,
            closes=daily(RISING))
    monkeypatch.setattr(cb, 'notify', lambda title, fields, color=0: alerts.append(title))
    monkeypatch.setattr(cb, 'get_data_client', lambda *a: None)
    monkeypatch.setattr(cb, 'load_daily', lambda dc, symbol, now, days: ns.closes)
    monkeypatch.setattr(cb, 'latest_prices', lambda dc, symbols: {s: prices[s] for s in symbols})
    monkeypatch.setattr(cb, 'reference_price', lambda s: reference.get(s, prices[s]))
    monkeypatch.setattr(cb.time, 'sleep', lambda s: None)

    def run(client):
        monkeypatch.setattr(cb, 'get_trading_client', lambda key, secret: client)
        cb.run()
        return client

    ns.run = run
    ns.state = lambda: json.load(open(cb.STATE_FILE))
    return ns


def test_buys_with_the_slice_cash_when_it_closes_above_its_average(bot):
    c = bot.run(FakeCryptoClient(bot.prices))
    assert c.log == [('buy', 'BTC/USD', 9_950.0)]           # $10,000 less a 0.5% cushion
    assert 'bought Bitcoin' in bot.alerts and bot.state()['trend']['hold'] is True


def test_sells_everything_when_it_closes_below_its_average(bot):
    bot.closes = daily(FALLING)
    c = bot.run(FakeCryptoClient(bot.prices, cash=400, positions={'BTC/USD': 0.16}))
    assert c.log == [('sell', 'BTC/USD', 0.16)] and c.positions['BTC/USD'] == 0
    assert 'sold Bitcoin, now in cash' in bot.alerts


def test_does_nothing_when_already_where_the_rule_says(bot):
    assert bot.run(FakeCryptoClient(bot.prices, cash=50, positions={'BTC/USD': 0.16})).log == []
    bot.closes = daily(FALLING)
    assert bot.run(FakeCryptoClient(bot.prices)).log == []


def test_a_halt_blocks_buys_but_never_sells(bot):
    cb.halt('testing')
    assert bot.run(FakeCryptoClient(bot.prices)).log == []
    bot.closes = daily(FALLING)
    assert bot.run(FakeCryptoClient(bot.prices, cash=400, positions={'BTC/USD': 0.16})).log == \
        [('sell', 'BTC/USD', 0.16)]


def test_24_hour_loss_trips_the_circuit_breaker(bot):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime('%Y-%m-%dT%H:%M')
    with open(cb.HISTORY_CSV, 'w') as f:
        f.write(f'date,portfolio_value,cash,positions\n{old},10000,10000,0\n')
    c = bot.run(FakeCryptoClient(bot.prices, cash=7_000))    # down 30% (limit 25%)
    assert c.log == [] and 'circuit breaker' in cb.halt_reason()
    assert any('circuit breaker' in a for a in bot.alerts)


def test_price_that_disagrees_with_coinbase_is_not_bought(bot):
    bot.reference['BTC/USD'] = 63_500                       # 5.5% apart
    assert bot.run(FakeCryptoClient(bot.prices)).log == []


def test_a_buy_skipped_for_a_missing_price_check_is_retried_next_run(bot):
    def coinbase_down(symbol):
        raise OSError('coinbase down')
    bot.monkeypatch.setattr(cb, 'reference_price', coinbase_down)
    c = bot.run(FakeCryptoClient(bot.prices))
    assert c.log == []
    bot.monkeypatch.setattr(cb, 'reference_price', lambda s: bot.prices[s])
    assert bot.run(c).log == [('buy', 'BTC/USD', 9_950.0)]


def test_stale_daily_bars_are_not_traded(bot):
    three_days_ago = pd.Timestamp(datetime.now(timezone.utc).date() - timedelta(days=3), tz='UTC')
    bot.closes = daily(RISING, last_day=three_days_ago)
    assert bot.run(FakeCryptoClient(bot.prices)).log == []


def test_other_coins_in_the_account_are_left_alone(bot):
    bot.prices['ETH/USD'] = 3_000.0
    c = bot.run(FakeCryptoClient(bot.prices, cash=7_000, positions={'ETH/USD': 1.0}))
    assert c.positions['ETH/USD'] == 1.0 and not any(a[1] == 'ETH/USD' for a in c.log)


def test_only_its_slice_of_a_bigger_account_is_traded(bot):
    c = bot.run(FakeCryptoClient(bot.prices, cash=100_000))
    assert c.log == [('buy', 'BTC/USD', 9_950.0)]           # from $10k, not $100k
    assert bot.state()['reserve'] == 90_000


@pytest.mark.parametrize('now, nxt', [('10:00', '10:05'), ('10:05', '10:35'), ('10:20', '10:35'),
                                      ('10:35', '11:05'), ('23:50', '00:05')])
def test_runs_at_five_and_thirty_five_past(now, nxt, monkeypatch):
    monkeypatch.setattr(cb, 'CFG', dict(CFG, run_minutes=[5, 35]))
    t = datetime.fromisoformat(f'2026-11-28T{now}:00+00:00')
    assert f'{cb.next_run(t):%H:%M}' == nxt


DNS_DOWN = "Failed to resolve 'paper-api.alpaca.markets' (NameResolutionError: nodename nor servname provided)"


def test_a_short_network_blip_is_retried_not_a_crash(bot):
    class Waking(FakeCryptoClient):                  # Wi-Fi comes back on the third try
        fails = 2

        def get_account(self):
            if self.fails:
                self.fails -= 1
                raise requests.ConnectionError(DNS_DOWN)
            return super().get_account()

    assert bot.run(Waking(bot.prices)).log == [('buy', 'BTC/USD', 9_950.0)]


def test_a_long_outage_stops_the_run_quietly_and_the_next_run_reports_it(bot):
    class Offline(FakeCryptoClient):
        def get_account(self):
            raise requests.ConnectionError(DNS_DOWN)

    bot.monkeypatch.setattr(cb, 'setup_logging', lambda: None)
    bot.monkeypatch.setattr(cb, 'get_trading_client', lambda key, secret: Offline(bot.prices))
    assert cb.run_once() == 1 and cb.run_once() == 1
    assert bot.state()['offline']['skipped'] == 2 and 'crashed' not in bot.alerts
    bot.run(FakeCryptoClient(bot.prices))            # connection back
    assert 'back online' in bot.alerts and 'offline' not in bot.state()


def test_alerts_once_when_alpaca_lists_a_new_coin(bot):
    class Listed(FakeCryptoClient):
        def get_all_assets(self, req):
            return super().get_all_assets(req) + [NS(symbol='NEWCOIN/USD', tradable=True)]

    bot.run(FakeCryptoClient(bot.prices))            # first run: learns today's list quietly
    assert 'new coin on Alpaca' not in bot.alerts
    bot.run(Listed(bot.prices))
    bot.run(Listed(bot.prices))
    assert bot.alerts.count('new coin on Alpaca') == 1 and 'NEWCOIN/USD' in bot.state()['known_coins']


def test_a_dry_run_never_blocks_a_real_run(bot):
    def preview():
        with cb.run_lock():                          # the scheduled real run starts mid-preview
            pass

    bot.monkeypatch.setattr(cb, 'setup_logging', lambda: None)
    bot.monkeypatch.setattr(cb, 'DRY_RUN', True)
    bot.monkeypatch.setattr(cb, 'run', preview)
    assert cb.run_once() == 0 and bot.alerts == []


def test_refuses_the_stock_bots_keys(bot):
    bot.monkeypatch.setenv('ALPACA_API_KEY', 'crypto-key')
    with pytest.raises(cb.SafetyError, match="stock bot's key"):
        bot.run(FakeCryptoClient(bot.prices))


def test_refuses_a_live_account(bot):
    with pytest.raises(cb.SafetyError, match='LIVE'):
        bot.run(FakeCryptoClient(bot.prices, account_number='LIVE123'))


def test_refuses_the_stock_bots_account_even_with_other_keys(bot):
    bot.monkeypatch.setenv('ALPACA_API_KEY', 'stock-key')
    bot.monkeypatch.setenv('ALPACA_SECRET_KEY', 'stock-secret')
    same = FakeCryptoClient(bot.prices, account_id='shared')
    with pytest.raises(cb.SafetyError, match="stock bot's account"):
        bot.run(same)


def test_a_real_run_needs_the_crypto_keys(bot):
    bot.monkeypatch.delenv('CRYPTO_ALPACA_API_KEY')
    with pytest.raises(cb.SafetyError, match='CRYPTO_ALPACA_API_KEY'):
        bot.run(FakeCryptoClient(bot.prices))


def test_dry_run_without_crypto_keys_borrows_the_stock_keys_read_only(bot):
    bot.monkeypatch.delenv('CRYPTO_ALPACA_API_KEY')
    bot.monkeypatch.setenv('ALPACA_API_KEY', 'stock-key')
    bot.monkeypatch.setattr(cb, 'DRY_RUN', True)
    c = bot.run(FakeCryptoClient(bot.prices, cash=100_000))
    assert c.log == []                                                   # no orders
    assert not (bot.tmp / 'state.json').exists() and not (bot.tmp / 'history.csv').exists()
