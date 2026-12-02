"""Shared fixtures: a fake Alpaca client and an isolated trader environment.

Nothing here touches the network, real API keys, or files in the repo —
state, history, HALT and lock files all live in pytest's tmp_path.
"""
import csv
import uuid
from datetime import datetime, time as dtime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
import requests
from alpaca.common.exceptions import APIError
from alpaca.trading.enums import OrderSide, OrderStatus, OrderType
from alpaca.trading.requests import MarketOrderRequest, TrailingStopOrderRequest

import safety
import trader
from strategy import MARKET_TZ

TICKERS = ['MSFT', 'NVDA', 'META', 'GOOGL', 'AMD', 'V', 'SPY', 'QQQ', 'IWM', 'XLK', 'SOXX']
TECH    = ['MSFT', 'NVDA', 'META', 'GOOGL', 'AMD', 'QQQ', 'XLK', 'SOXX']
PRICES  = {'MSFT': 500.0, 'NVDA': 130.0, 'META': 560.0, 'GOOGL': 270.0, 'AMD': 420.0,
           'V': 400.0, 'SPY': 690.0, 'QQQ': 610.0, 'IWM': 255.0, 'XLK': 150.0, 'SOXX': 125.0,
           'BIL': 91.5}
ATRS    = {t: p * (0.035 if t in ('NVDA', 'AMD', 'SOXX') else 0.013) for t, p in PRICES.items()}
OPEN    = {OrderStatus.NEW, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED}


def weekday_calendar(start, end):
    """Stand-in for Alpaca's trading calendar: every weekday, closing at 16:00."""
    days, d = [], start
    while d <= end:
        if d.weekday() < 5:
            days.append(NS(date=d, close=datetime.combine(d, dtime(16, 0))))
        d += timedelta(days=1)
    return days


def order(symbol, qty, side, kind, status, **extra):
    fields = dict(id=str(uuid.uuid4()), symbol=symbol, qty=str(qty), side=side, type=kind,
                  status=status, stop_price=None, hwm=None, filled_qty='0',
                  filled_avg_price=None, filled_at=None)
    fields.update(extra)
    return NS(**fields)


class FakeClient:
    """Enough of alpaca TradingClient to run trader.run(), with brokerage-like checks:
    no selling shares reserved by a stop, no buying beyond cash, no stop on the idle fund."""

    def __init__(self, positions=None, orders=(), cash=0.0, account_number='PA123'):
        self.positions = dict(positions or {})
        self.orders = {o.id: o for o in orders}
        self.cash = cash
        self.account_number = account_number
        self.log = []
        # Set by a test: {('buy' | 'sell', symbol): shares that fill}. The rest stays open until
        # cancelled; 0 means Alpaca rejected the order.
        self.fill_only = {}
        self.reject_stops = set()          # symbols whose trailing-stop orders Alpaca rejects

    # account / market
    def get_clock(self):
        now = datetime.now(MARKET_TZ)
        return NS(is_open=True, next_open=now + timedelta(days=1), next_close=now + timedelta(hours=3))

    def get_calendar(self, req):
        return weekday_calendar(req.start, req.end)

    def get_account(self):
        pv = self.cash + sum(q * PRICES[s] for s, q in self.positions.items())
        return NS(portfolio_value=str(pv), cash=str(self.cash), account_number=self.account_number,
                  trading_blocked=False, account_blocked=False, last_equity=str(pv))

    # positions
    def _pos(self, s):
        q = self.positions[s]
        return NS(symbol=s, qty=str(q), avg_entry_price=str(PRICES[s] * 0.9),
                  current_price=str(PRICES[s]), market_value=str(q * PRICES[s]),
                  unrealized_pl=str(q * PRICES[s] * 0.1))

    def get_all_positions(self):
        return [self._pos(s) for s in self.positions]

    def get_open_position(self, s):
        if s not in self.positions:
            raise APIError('position does not exist', requests.HTTPError(response=NS(status_code=404)))
        return self._pos(s)

    # orders
    def get_orders(self, filter=None):
        want_open = filter.status.value == 'open'
        return [o for o in self.orders.values() if (o.status in OPEN) == want_open
                and (not filter.symbols or o.symbol in filter.symbols)]

    def get_order_by_id(self, oid):
        return self.orders[oid]

    def cancel_order_by_id(self, oid):
        self.log.append(('cancel', self.orders[oid].symbol))
        self.orders[oid].status = OrderStatus.CANCELED

    def reserved(self, s):
        return sum(int(o.qty) for o in self.orders.values()
                   if o.symbol == s and o.status in OPEN and o.side == OrderSide.SELL)

    def submit_order(self, req):
        s, q = req.symbol, int(req.qty)
        if isinstance(req, TrailingStopOrderRequest):
            if s in self.reject_stops:
                raise APIError('stop rejected', requests.HTTPError(response=NS(status_code=422)))
            assert s != 'BIL', 'the idle-cash fund must never get a trailing stop'
            assert (req.trail_price is None) != (req.trail_percent is None), 'exactly one trail type'
            assert self.reserved(s) + q <= self.positions.get(s, 0), f'stop over-reserves {s}'
            dist = req.trail_price if req.trail_price else PRICES[s] * req.trail_percent / 100
            o = order(s, q, OrderSide.SELL, OrderType.TRAILING_STOP, OrderStatus.NEW,
                      stop_price=str(PRICES[s] - dist), hwm=str(PRICES[s]))
            self.log.append(('trail', s, q, req.trail_price or f'{req.trail_percent}%'))
        else:
            assert isinstance(req, MarketOrderRequest)
            filled = self.fill_only.get((req.side.value, s), q)
            if req.side == OrderSide.SELL:
                assert self.reserved(s) == 0, f'sold {s} while its shares were reserved by a stop'
                assert q <= self.positions.get(s, 0), f'sold more {s} than held'
                self.positions[s] -= filled
                if not self.positions[s]:
                    del self.positions[s]
                self.cash += filled * PRICES[s]
            else:
                assert q * PRICES[s] <= self.cash + 1e-6, f'bought {s} beyond available cash'
                if filled:
                    self.positions[s] = self.positions.get(s, 0) + filled
                self.cash -= filled * PRICES[s]
            status = (OrderStatus.FILLED if filled == q else OrderStatus.REJECTED if not filled
                      else OrderStatus.PARTIALLY_FILLED)
            o = order(s, q, req.side, OrderType.MARKET, status, filled_qty=str(filled),
                      filled_avg_price=str(PRICES[s]) if filled else None, filled_at=datetime.now(timezone.utc))
            self.log.append((req.side.value, s, filled))
        self.orders[o.id] = o
        return o

    # helpers for assertions
    def protected(self):
        return {o.symbol for o in self.orders.values()
                if o.type == OrderType.TRAILING_STOP and o.status in OPEN}

    def new_buys(self):
        return [a[1] for a in self.log if a[0] == 'buy' and a[1] != 'BIL']


class Env:
    def __init__(self, tmp_path, alerts, reference, earnings):
        self.tmp_path, self.alerts = tmp_path, alerts
        self.reference = reference   # yfinance cross-check prices, by symbol
        self.earnings  = earnings    # next earnings date, by symbol (missing = none on file)

    @staticmethod
    def last_session():
        return safety.last_completed_session(FakeClient(), datetime.now(MARKET_TZ))

    def history(self, rows):
        """Write portfolio_history.csv from [(date_str, portfolio_value)]."""
        with open(trader.PORTFOLIO_CSV, 'w', newline='') as f:
            w = csv.writer(f)
            w.writerow(['date', 'portfolio_value', 'cash', 'positions', 'total_pnl'])
            for d, v in rows:
                w.writerow([d, v, 0, 0, 0])

    def run(self, client, buy=(), sell=(), stale=()):
        """Run trader.run() with fixed signals: tickers in `buy`/`sell` fire, `stale` get old bars."""
        bar = self.last_session()

        def signal(t):
            return {'bar_date': bar - timedelta(days=7) if t in stale else bar,
                    'price': PRICES[t], 'atr': ATRS[t], 'rsi': 50.0,
                    'rsi_signal': 'none', 'sma_signal': 'none',
                    'buy': t in buy, 'sell': t in sell,
                    'reasons': ['death_cross'] if t in sell else ['rsi_dip'] if t in buy else []}
        trader.get_client = lambda: client
        trader.get_signal = signal
        trader.run()
        return client


@pytest.fixture
def env(tmp_path, monkeypatch):
    # Isolate every file the bot writes
    monkeypatch.setattr(trader, 'STATE_FILE', str(tmp_path / 'state.json'))
    monkeypatch.setattr(trader, 'PORTFOLIO_CSV', str(tmp_path / 'portfolio_history.csv'))
    monkeypatch.setattr(safety, 'HALT_FILE', str(tmp_path / 'HALT'))
    monkeypatch.setattr(safety, 'LOCK_FILE', str(tmp_path / 'lock'))

    # Fixed settings, independent of whatever config.json currently says
    monkeypatch.setattr(trader, 'TICKERS', list(TICKERS))
    monkeypatch.setattr(trader, 'GROUPS', {'us_tech': {'tickers': TECH, 'max_positions': 4}})
    monkeypatch.setattr(trader, 'MAX_POSITIONS', 11)
    monkeypatch.setattr(trader, 'MAX_NEW_PER_RUN', 4)
    monkeypatch.setattr(trader, 'MAX_ORDER_PCT', 20)
    monkeypatch.setattr(trader, 'MAX_PRICE_DEV', 5)
    monkeypatch.setattr(trader, 'EARNINGS_BLACKOUT', 5)
    monkeypatch.setattr(trader, 'IDLE', 'BIL')
    monkeypatch.setattr(trader, 'IDLE_BUFFER', 0.01)
    monkeypatch.setattr(trader, 'DRY_RUN', False)
    monkeypatch.setattr(safety, 'SAFETY', {'max_daily_loss_pct': 3, 'max_drawdown_pct': 15})
    for key, value in {'risk_model': 'fixed', 'stop_loss_pct': 0.07, 'max_positions': 11,
                       'atr_stop_multiple': 3, 'risk_per_trade_pct': 0.5,
                       'max_position_pct': 15, 'trading_mode': 'paper'}.items():
        monkeypatch.setitem(trader.CONFIG, key, value)

    # No network: fake notifications, prices, earnings dates and heartbeat
    alerts, reference, earnings = [], dict(PRICES), {}
    monkeypatch.setattr(trader, 'notify', lambda title, fields, color=0: alerts.append(title))
    monkeypatch.setattr(trader, 'live_prices', lambda symbols: {s: PRICES[s] for s in symbols})
    monkeypatch.setattr(trader, 'reference_prices', lambda symbols: {s: reference[s] for s in symbols})
    monkeypatch.setattr(trader, 'next_earnings_date', lambda ticker, today: earnings.get(ticker))
    monkeypatch.setattr(trader, 'idle_price', lambda: PRICES['BIL'])
    monkeypatch.setattr(trader, 'get_client', trader.get_client)
    monkeypatch.setattr(trader, 'get_signal', trader.get_signal)
    monkeypatch.delenv('DISCORD_WEBHOOK_URL', raising=False)
    monkeypatch.delenv('HEALTHCHECK_URL', raising=False)
    return Env(tmp_path, alerts, reference, earnings)
