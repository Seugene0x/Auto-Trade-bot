"""The dashboard's Memecoins page (/memecoins). Watch only: nothing on it is ever traded.

  - the scanner (memecoins.py): pump.fun's newest launches, and every graduate checked for
    the common rug-pull setups, with how each verdict's coins did 1 and 24 hours later
  - Alpaca's memecoins (`watch_only` in crypto_config.json): price and 7-day chart
"""
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify

import crypto_bot as cb
import memecoins

bp = Blueprint('memecoins', __name__)
_helpers = {}


def register(app, cached, num):
    _helpers.update(cached=cached, num=num)
    app.register_blueprint(bp)


def _num(x, digits=2):
    return _helpers['num'](x, digits)


def alpaca_watch():
    symbols = cb.CFG.get('watch_only', [])
    now = datetime.now(timezone.utc)
    bars = cb.load_bars(cb.get_data_client(), symbols, now - timedelta(hours=7 * 24 + 1), now) if symbols else {}
    rows = []
    for sym in symbols:
        c = bars[sym]['Close'] if sym in bars else []
        if len(c) < 25:
            rows.append({'symbol': sym, 'error': 'no recent prices on Alpaca'})
            continue
        last = float(c.iloc[-1])
        rows.append({'symbol': sym, 'price': _num(last, 10), 'change_24h': _num((last / c.iloc[-25] - 1) * 100),
                     'change_7d': _num((last / c.iloc[0] - 1) * 100), 'spark': [_num(v, 10) for v in c.iloc[::4]]})
    return rows


@bp.get('/memecoins')
def page():
    return current_app.send_static_file('memecoins.html')


@bp.get('/api/memecoins/scanner')
def api_scanner():
    return jsonify(memecoins.snapshot())


@bp.get('/api/memecoins/alpaca')
def api_alpaca():
    try:
        return jsonify({'rows': _helpers['cached']('memecoins-alpaca', 300, alpaca_watch)})
    except Exception as e:
        return jsonify({'error': f'{type(e).__name__}: {e}'}), 500
