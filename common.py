"""Shared helpers for trader.py, backtest.py, dashboard.py and analytics.py."""
import json
import os

from dotenv import load_dotenv

import network

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env'))

# Where runtime files live: state, portfolio history, logs, HALT and lock files.
# The project folder by default; Docker points it at a persistent volume.
DATA_DIR = os.path.abspath(os.getenv('DATA_DIR') or BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)

with open(os.path.join(BASE_DIR, 'config.json')) as f:
    CONFIG = json.load(f)


def trading_mode():
    mode = CONFIG.get('trading_mode', 'paper')
    if mode not in ('paper', 'live'):
        raise ValueError(f"trading_mode must be 'paper' or 'live', got {mode!r}")
    return mode


def require_env(*names):
    """Values of required .env settings, or one clear error naming every missing one."""
    missing = [n for n in names if not os.getenv(n)]
    if missing:
        raise RuntimeError(f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not set. "
                           f"Copy .env.example to .env and fill in your own values.")
    return [os.getenv(n) for n in names]


def _credentials():
    """Paper and live use separate keys, and live needs an explicit confirmation,
    so real money can't be traded by flipping one setting or pasting the wrong key."""
    if trading_mode() == 'live':
        if os.getenv('CONFIRM_LIVE_TRADING') != 'yes':
            raise RuntimeError("trading_mode is 'live' — add CONFIRM_LIVE_TRADING=yes to .env "
                               "to confirm you intend to trade real money")
        key, secret = os.getenv('ALPACA_LIVE_API_KEY'), os.getenv('ALPACA_LIVE_SECRET_KEY')
        if not (key and secret):
            raise RuntimeError("trading_mode is 'live' but ALPACA_LIVE_API_KEY / "
                               "ALPACA_LIVE_SECRET_KEY are not set in .env")
        return key, secret, False
    key, secret = require_env('ALPACA_API_KEY', 'ALPACA_SECRET_KEY')
    return key, secret, True


def get_client():
    from alpaca.trading.client import TradingClient
    key, secret, paper = _credentials()
    return network.with_timeout(TradingClient(key, secret, paper=paper))


def get_data_client():
    from alpaca.data.historical import StockHistoricalDataClient
    key, secret, _ = _credentials()
    return network.with_timeout(StockHistoricalDataClient(key, secret))


def blocking_group(ticker, held, groups):
    """Name of the position group whose cap blocks buying `ticker`, else None.

    `groups` is config['position_groups']: {name: {tickers: [...], max_positions: n}}.
    Several watchlist names overlap heavily (QQQ/XLK/SOXX hold NVDA, MSFT, AMD),
    so the cap stops one sector selloff from filling every slot with the same bet.
    """
    for name, group in groups.items():
        members = set(group['tickers'])
        if ticker in members and len(members & set(held)) >= group['max_positions']:
            return name
    return None


def plan_position(cfg, portfolio_value, price, atr=None):
    """How many shares to buy and how to set the trailing stop.

    risk_model 'atr':   stop trails `atr_stop_multiple` x ATR below the high, and
                        the position is sized so hitting that stop loses
                        `risk_per_trade_pct` of the portfolio (capped at
                        `max_position_pct`). Volatile names get smaller positions
                        and wider stops; calm names get bigger positions, tighter stops.
    risk_model 'fixed': equal-dollar positions (portfolio / max_positions) with a
                        `stop_loss_pct` percentage trail.

    Returns dict(shares, trail_price | None, trail_percent | None, stop_distance).
    """
    if cfg.get('risk_model') == 'atr' and atr and atr == atr and atr > 0:   # atr == atr: not NaN
        trail  = cfg['atr_stop_multiple'] * atr
        risk   = portfolio_value * cfg['risk_per_trade_pct'] / 100
        cap    = portfolio_value * cfg['max_position_pct'] / 100
        shares = int(min(risk / trail, cap / price))
        return {'shares': shares, 'trail_price': round(trail, 2), 'trail_percent': None,
                'stop_distance': trail}
    shares = int((portfolio_value / cfg['max_positions']) // price)
    return {'shares': shares, 'trail_price': None,
            'trail_percent': round(cfg['stop_loss_pct'] * 100, 2),
            'stop_distance': price * cfg['stop_loss_pct']}


def describe_stop(plan):
    if plan['trail_price'] is not None:
        return f"${plan['trail_price']:.2f} trail (ATR-based)"
    return f"{plan['trail_percent']}% trail"


def open_trailing_stops(client):
    """Open broker-side trailing-stop sell orders, grouped by symbol."""
    from alpaca.trading.enums import OrderSide, OrderType, QueryOrderStatus
    from alpaca.trading.requests import GetOrdersRequest

    orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500))
    by_symbol = {}
    for o in orders:
        if o.type == OrderType.TRAILING_STOP and o.side == OrderSide.SELL:
            by_symbol.setdefault(o.symbol, []).append(o)
    return by_symbol


def stop_level(orders):
    """Current stop price of a symbol's trailing-stop order(s), or None if unprotected."""
    prices = [float(o.stop_price) for o in orders or [] if o.stop_price is not None]
    return max(prices) if prices else None
