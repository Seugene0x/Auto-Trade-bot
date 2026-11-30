"""The risky crypto bot: its rules on synthetic prices, and full runs against a fake
Alpaca account (no network, no keys, no files outside tmp_path)."""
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

# Fast settings so the synthetic price paths stay short; the rules are the same at any speed
CFG = dict(cb.CFG, breakout_hours=48, exit_hours=24, ema_fast_hours=50, ema_slow_hours=200,
           atr_hours=24, atr_stop_multiple=2.5)


# --- Strategy --------------------------------------------------------------------

def hourly(closes, start='2026-01-01'):
    idx = pd.date_range(start, periods=len(closes), freq='h', tz='UTC')
    c = pd.Series(np.asarray(closes, float), index=idx)
    return pd.DataFrame({'Open': c.shift(1).fillna(c.iloc[0]), 'High': c * 1.002,
                         'Low': c * 0.998, 'Close': c, 'Volume': 1.0})


def breakout_path(n=400):
    """A gentle uptrend, two flat days, then a 3% breakout on the last bar."""
    base = 100 * 1.0008 ** np.arange(n - 49)
    return np.r_[base, np.full(48, base[-1]), base[-1] * 1.03]


def test_breakout_in_an_uptrend_is_a_buy():
    df = cs.add_signals(hourly(breakout_path()), CFG)
    assert df['buy'].iloc[-1] and not df['buy'].iloc[-2]      # only the breakout bar


def test_no_buy_in_a_downtrend():
    path = breakout_path()[::-1].copy()
    path[-1] = path[-49:-1].max() * 1.03                       # a pop above the range, but trending down
    assert not cs.add_signals(hourly(path), CFG)['buy'].iloc[-1]


def test_close_below_the_24_hour_low_is_a_sell():
    path = np.r_[breakout_path(), np.full(30, breakout_path()[-1]), breakout_path()[-1] * 0.95]
    assert cs.add_signals(hourly(path), CFG)['sell'].iloc[-1]


def test_stop_only_moves_up():
    assert cs.trail_stop(100, 110, 2, CFG) == 110 - CFG['atr_stop_multiple'] * 2
    assert cs.trail_stop(105, 104, 2, CFG) == 105
    assert cs.trail_stop(105, 120, float('nan'), CFG) == 105


@pytest.mark.parametrize('stop, open_risk, cash, dollars', [
    (95, 0, 10_000, 3_500),       # $200 risk would be $4,000; capped at 35% of equity
    (90, 0, 10_000, 2_000),       # $200 risk / $10 per unit = 20 units
    (95, 0, 1_234, 1_234),        # capped by cash
    (95, 700, 10_000, 0),         # open risk would pass 8%: refuse, don't shrink
    (95, 0, 5, 0),                # under the $10 minimum
])
def test_position_sizing(stop, open_risk, cash, dollars):
    got, reason = cs.size_position(10_000, 100, stop, open_risk, cash, CFG)
    assert got == pytest.approx(dollars) and (reason is None) == (dollars > 0)


def test_backtest_buys_next_open_and_trailing_stop_locks_in_gains():
    path = breakout_path()
    rally = path[-1] * 1.005 ** np.arange(1, 21)
    data = {'TEST/USD': hourly(np.r_[path, rally, rally[-1] * 0.5, np.full(5, rally[-1] * 0.5)])}
    res = cs.simulate(data, CFG)
    trade = res['trades'].iloc[0]
    assert trade['opened'] == data['TEST/USD'].index[len(path)]          # bar after the signal
    assert trade['entry'] == pytest.approx(path[-1] * (1 + CFG['slippage_pct'] / 100))
    assert trade['reason'] == 'stop' and trade['pnl'] > 0                  # trailed up before the crash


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

    def get_open_position(self, symbol):
        pair = {s.replace('/', ''): s for s in self.prices}[symbol]
        if self.positions.get(pair, 0) <= 1e-12:
            raise RuntimeError('position does not exist')
        return NS(symbol=symbol, qty=str(self.positions[pair]))

    def get_orders(self, filter):
        want_open = filter.status.value == 'open'
        return [o for o in self.orders.values() if (o.status == 'new') == want_open]

    def get_order_by_id(self, oid):
        return self.orders[oid]

    def cancel_order_by_id(self, oid):
        self.orders[oid].status = 'canceled'
        self.log.append(('cancel', self.orders[oid].symbol))

    def add_stop(self, symbol, qty, stop):
        o = NS(id=str(uuid.uuid4()), symbol=symbol, qty=str(qty), side=NS(value='sell'), type=NS(value='stop_limit'),
               status='new', stop_price=str(stop), filled_qty='0', filled_avg_price=None)
        self.orders[o.id] = o
        return o

    def submit_order(self, req):
        s, side = req.symbol, req.side.value
        if getattr(req, 'stop_price', None):
            reserved = sum(float(o.qty) for o in self.orders.values() if o.symbol == s and o.status == 'new')
            assert reserved + req.qty <= self.positions.get(s, 0) + 1e-9, f'stop over-reserves {s}'
            assert req.limit_price < req.stop_price
            self.log.append(('stop', s, round(req.stop_price, 2)))
            return self.add_stop(s, req.qty, req.stop_price)
        px = self.prices[s]
        if side == 'buy':
            assert req.notional <= self.cash + 1e-6, f'bought {s} beyond available cash'
            qty = req.notional / px * 0.9975                  # Alpaca takes the fee in the coin
            self.cash -= req.notional
            self.positions[s] = self.positions.get(s, 0) + qty
        else:
            assert not any(o.symbol == s and o.status == 'new' for o in self.orders.values()), \
                f'sold {s} while a stop still held the coins'
            qty = req.qty
            assert qty <= self.positions.get(s, 0) + 1e-9
            self.positions[s] -= qty
            self.cash += qty * px
        self.log.append((side, s, round(req.notional or qty, 6)))
        o = NS(id=str(uuid.uuid4()), symbol=s, qty=str(qty), side=req.side, type=NS(value='market'),
               status='filled', stop_price=None, filled_qty=str(qty), filled_avg_price=str(px))
        self.orders[o.id] = o
        return o


def signal(price, buy=False, sell=False, atr=None, hours_ago=1):
    return {'Close': price, 'atr': atr or price * 0.01, 'buy': buy, 'sell': sell, 'breakout': buy,
            'uptrend': buy, 'breakout_level': price * 0.99,
            'bar_time': datetime.now(timezone.utc) - timedelta(hours=hours_ago)}


@pytest.fixture
def bot(tmp_path, monkeypatch):
    for name, filename in {'STATE_FILE': 'state.json', 'HISTORY_CSV': 'history.csv',
                           'HALT_FILE': 'HALT', 'LOCK_FILE': '.lock'}.items():
        monkeypatch.setattr(cb, name, str(tmp_path / filename))
    monkeypatch.setattr(cb, 'FILES_DIR', str(tmp_path))
    monkeypatch.setattr(cb, 'DRY_RUN', False)
    monkeypatch.setattr(cb, 'CFG', CFG)
    prices = {'BTC/USD': 60_000.0, 'ETH/USD': 3_000.0}
    monkeypatch.setattr(cb, 'SYMBOLS', list(prices))
    monkeypatch.setenv('CRYPTO_ALPACA_API_KEY', 'crypto-key')
    monkeypatch.setenv('CRYPTO_ALPACA_SECRET_KEY', 'crypto-secret')
    for var in ('ALPACA_API_KEY', 'ALPACA_LIVE_API_KEY', 'CRYPTO_DISCORD_WEBHOOK_URL',
                'DISCORD_WEBHOOK_URL', 'CRYPTO_HEALTHCHECK_URL'):
        monkeypatch.delenv(var, raising=False)
    alerts, signals, reference = [], {}, {}
    monkeypatch.setattr(cb, 'notify', lambda title, fields, color=0: alerts.append(title))
    monkeypatch.setattr(cb, 'get_data_client', lambda *a: None)
    monkeypatch.setattr(cb, 'load_bars', lambda *a, **k: {})
    monkeypatch.setattr(cb, 'latest_signals', lambda bars: {s: dict(r) for s, r in signals.items()})
    monkeypatch.setattr(cb, 'latest_prices', lambda dc, symbols: dict(prices))
    monkeypatch.setattr(cb, 'reference_price', lambda s: reference.get(s, prices[s]))
    monkeypatch.setattr(cb.time, 'sleep', lambda s: None)

    def run(client):
        monkeypatch.setattr(cb, 'get_trading_client', lambda key, secret: client)
        cb.run()
        return client

    def state():
        return json.load(open(cb.STATE_FILE))

    return NS(run=run, prices=prices, signals=signals, reference=reference, alerts=alerts, state=state,
              tmp=tmp_path, monkeypatch=monkeypatch)


def test_breakout_is_bought_sized_from_the_stop_and_protected(bot):
    bot.signals['BTC/USD'] = signal(60_000, buy=True, atr=600)          # stop 2.5 x 600 below
    c = bot.run(FakeCryptoClient(bot.prices))
    assert ('buy', 'BTC/USD', 3_500.0) in c.log                         # 35% cap binds before 2% risk
    assert ('stop', 'BTC/USD', 58_500.0) in c.log
    assert bot.state()['positions']['BTC/USD']['stop'] == pytest.approx(58_500)
    assert 'bought' in bot.alerts


def test_half_hour_run_does_not_rebuy_a_coin_stopped_out_on_the_same_bar(bot):
    bot.signals['BTC/USD'] = signal(60_000, buy=True, atr=600)
    c = bot.run(FakeCryptoClient(bot.prices))                           # :05 run buys
    stop = next(o for o in c.orders.values() if o.status == 'new')
    stop.status, stop.filled_qty, stop.filled_avg_price = 'filled', stop.qty, '58500'
    c.cash += float(stop.qty) * 58_500                                  # stopped out at :20
    c.positions['BTC/USD'] = 0
    c.log.clear()
    bot.run(c)                                                          # :35 run, same hourly bar
    assert c.log == [] and 'stop filled' in bot.alerts
    bot.signals['BTC/USD']['bar_time'] += timedelta(hours=1)            # next bar still says buy
    bot.run(c)
    assert any(a[:2] == ('buy', 'BTC/USD') for a in c.log)


def test_a_buy_skipped_for_a_missing_price_check_is_retried_on_the_same_bar(bot):
    def coinbase_down(symbol):
        raise OSError('coinbase down')
    bot.signals['BTC/USD'] = signal(60_000, buy=True, atr=600)
    bot.monkeypatch.setattr(cb, 'reference_price', coinbase_down)
    c = bot.run(FakeCryptoClient(bot.prices))
    assert c.log == []
    bot.monkeypatch.setattr(cb, 'reference_price', lambda s: bot.prices[s])
    bot.run(c)                                                          # :35, Coinbase back
    assert ('buy', 'BTC/USD', 3_500.0) in c.log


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

    bot.signals['BTC/USD'] = signal(60_000, buy=True, atr=600)
    c = bot.run(Waking(bot.prices))
    assert ('buy', 'BTC/USD', 3_500.0) in c.log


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


def test_stop_trails_up_and_is_replaced_at_alpaca(bot):
    c = FakeCryptoClient(bot.prices, cash=7_000, positions={'BTC/USD': 0.05})
    c.add_stop('BTC/USD', 0.05, 58_500)
    json.dump({'positions': {'BTC/USD': {'entry': 60_000, 'highest': 60_000, 'stop': 58_500}},
               'reserve': 0, 'verified_account': 'crypto-acct'}, open(cb.STATE_FILE, 'w'))
    bot.prices['BTC/USD'] = 64_000
    bot.signals['BTC/USD'] = signal(64_000, atr=600)
    bot.run(c)
    assert c.log == [('cancel', 'BTC/USD'), ('stop', 'BTC/USD', 62_500.0)]
    assert bot.state()['positions']['BTC/USD']['stop'] == pytest.approx(62_500)


def test_exit_signal_cancels_the_stop_then_sells(bot):
    c = FakeCryptoClient(bot.prices, cash=7_000, positions={'ETH/USD': 1.0})
    c.add_stop('ETH/USD', 1.0, 2_800)
    json.dump({'positions': {'ETH/USD': {'entry': 3_100, 'highest': 3_100, 'stop': 2_800}}, 'reserve': 0},
              open(cb.STATE_FILE, 'w'))
    bot.signals['ETH/USD'] = signal(3_000, sell=True)
    bot.run(c)
    assert c.log.index(('cancel', 'ETH/USD')) < c.log.index(('sell', 'ETH/USD', 1.0))
    assert c.positions['ETH/USD'] == 0 and 'ETH/USD' not in bot.state()['positions']


def test_a_stop_limit_that_never_filled_is_sold_at_market(bot):
    c = FakeCryptoClient(bot.prices, cash=7_000, positions={'ETH/USD': 1.0})
    c.add_stop('ETH/USD', 1.0, 3_200)                                    # price gapped through it
    json.dump({'positions': {'ETH/USD': {'entry': 3_300, 'highest': 3_400, 'stop': 3_200}}, 'reserve': 0},
              open(cb.STATE_FILE, 'w'))
    bot.signals['ETH/USD'] = signal(3_000)
    bot.run(c)
    assert ('sell', 'ETH/USD', 1.0) in c.log


def test_only_its_slice_of_a_bigger_account_is_traded(bot):
    bot.signals['BTC/USD'] = signal(60_000, buy=True, atr=600)
    c = bot.run(FakeCryptoClient(bot.prices, cash=100_000))
    assert ('buy', 'BTC/USD', 3_500.0) in c.log                         # sized from $10k, not $100k
    assert bot.state()['reserve'] == 90_000


def test_24_hour_loss_trips_the_circuit_breaker_but_exits_still_run(bot):
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime('%Y-%m-%dT%H:%M')
    with open(cb.HISTORY_CSV, 'w') as f:
        f.write(f'date,portfolio_value,cash,positions\n{old},10000,10000,0\n')
    bot.signals['BTC/USD'] = signal(60_000, buy=True)
    c = bot.run(FakeCryptoClient(bot.prices, cash=8_500))
    assert not any(a[0] == 'buy' for a in c.log)
    assert 'circuit breaker' in cb.halt_reason()
    assert any('circuit breaker' in a for a in bot.alerts)


def test_price_that_disagrees_with_coinbase_is_not_bought(bot):
    bot.signals['BTC/USD'] = signal(60_000, buy=True)
    bot.reference['BTC/USD'] = 63_500                                    # 5.5% apart
    c = bot.run(FakeCryptoClient(bot.prices))
    assert c.log == []


def test_stale_bar_is_not_traded(bot):
    bot.signals['BTC/USD'] = signal(60_000, buy=True, hours_ago=6)
    c = bot.run(FakeCryptoClient(bot.prices))
    assert c.log == []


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
    bot.signals['BTC/USD'] = signal(60_000, buy=True)
    c = bot.run(FakeCryptoClient(bot.prices, cash=100_000))
    assert c.log == []                                                   # no orders
    assert not (bot.tmp / 'state.json').exists() and not (bot.tmp / 'history.csv').exists()
