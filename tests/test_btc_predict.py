"""15-minute BTC prediction: no look-ahead, honest scoring, and a model that can learn
a real pattern but doesn't invent one in noise. Synthetic candles, no network."""
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

import btc_predict as bp


def candles(n=3000, seed=1, start='2026-06-01'):
    """A random walk: by construction there is nothing to predict."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq='15min', tz='UTC')
    close = 60_000 * np.exp(np.cumsum(rng.normal(0, 0.002, n)))
    open_ = np.r_[close[0], close[:-1]]
    return pd.DataFrame({'Open': open_, 'High': np.maximum(open_, close) * 1.001,
                         'Low': np.minimum(open_, close) * 0.999, 'Close': close, 'Volume': 1.0}, index=idx)


def test_features_never_see_their_own_or_later_candles():
    df = candles()
    before, _ = bp.build_features(df)
    rewritten = df.copy()
    rewritten.iloc[2000:, :4] *= 1.5                              # change the future
    after, _ = bp.build_features(rewritten)
    pd.testing.assert_frame_equal(before.iloc[:2001], after.iloc[:2001])   # row 2000 sees only <= 1999


def test_label_is_whether_the_window_closed_above_its_open():
    df = candles(300)
    _, label = bp.build_features(df)
    assert (label == (df['Close'] > df['Open'])).all()


def test_model_learns_a_real_pattern():
    rng = np.random.default_rng(0)
    X = rng.normal(size=(4000, 3))
    y = (X[:, 0] + 0.3 * rng.normal(size=4000) > 0).astype(float)
    w = bp.fit_logistic(X, y, l2=1.0)
    p = 1 / (1 + np.exp(-(w[0] + X @ w[1:])))
    assert ((p > 0.5) == y).mean() > 0.9
    assert w[1] > 0 and abs(w[2]) < w[1] / 5                      # the noise feature stays small


def test_on_pure_noise_it_stays_a_coin_flip():
    preds = bp.walk_forward(candles(96 * 120), days=20)
    assert abs(((preds['p_up'] >= 0.5) == (preds['up'] == 1)).mean() - 0.5) < 0.05
    assert preds['p_up'].between(0.3, 0.7).all()                 # no invented confidence


def test_walk_forward_trains_only_on_the_past(monkeypatch):
    df = candles(96 * 100)
    seen, real_fit = [], bp.fit
    monkeypatch.setattr(bp, 'fit', lambda f, y: seen.append(f.index.max()) or real_fit(f, y))
    bp.walk_forward(df, days=5)
    end = df.index[-1]
    days = pd.date_range((end - timedelta(days=5)).floor('D'), end, freq='D')
    assert len(seen) == len(days) and all(last < day for last, day in zip(seen, days))


def test_a_prediction_is_scored_once_its_window_closes():
    df = candles(96 * 100)
    window = df.index[-1] + bp.WINDOW                             # the window that just opened
    pred = bp.predict_window(df, window)
    assert 0 < pred['p_up'] < 1 and pred['window_end'] == window + bp.WINDOW
    closed = pd.DataFrame({'Open': [df['Close'].iloc[-1]], 'High': [1e9], 'Low': [0.0],
                           'Close': [df['Close'].iloc[-1] * 1.001], 'Volume': [1.0]},
                          index=pd.DatetimeIndex([window]))
    rows = bp.score([{'window_start': window.isoformat(), 'call': 'UP', 'p_up': '0.6'}], pd.concat([df, closed]))
    assert rows[0]['outcome'] == 'UP' and rows[0]['correct'] == 'True'


def test_paper_bets_only_on_confident_calls_it_can_afford(monkeypatch):
    monkeypatch.setitem(bp.CFG, 'bankroll_usd', 25)
    monkeypatch.setitem(bp.CFG, 'bet_usd', 10)
    assert bp.bet_for([], 0.52) == {}                            # not confident: no bet
    assert bp.bet_for([], 0.40)['stake'] == '10.00'               # confident DOWN bets too
    riding = [{'stake': '10.00', 'pnl': ''}, {'stake': '10.00', 'pnl': ''}]
    assert bp.bankroll(riding) == 5 and bp.bet_for(riding, 0.70) == {}   # $5 left can't cover $10


def test_a_paper_bet_settles_when_its_window_closes():
    w1, w2 = pd.Timestamp('2026-11-27T10:00:00+00:00'), pd.Timestamp('2026-11-27T10:15:00+00:00')
    bars = pd.DataFrame({'Open': [100.0, 100.0], 'High': [101.0, 101.0], 'Low': [99.0, 99.0],
                         'Close': [100.5, 99.5], 'Volume': [1.0, 1.0]}, index=[w1, w2])
    bet = {'call': 'UP', 'p_up': '0.6', 'stake': '10.00', 'price': '0.50'}
    rows = bp.score([{**bet, 'window_start': w1.isoformat()}, {**bet, 'window_start': w2.isoformat()}], bars)
    assert [r['pnl'] for r in rows] == ['10.00', '-10.00']        # right: 20 shares pay $20; wrong: stake lost
    s = bp.bet_summary(rows)
    assert (s['bets'], s['won'], s['pnl'], s['bankroll']) == (2, 1, 0, bp.CFG['bankroll_usd'])


def test_accuracy_and_brier_score():
    rows = [{'window_start': '2026-11-27T10:00:00+00:00', 'p_up': '0.6', 'call': 'UP', 'outcome': 'UP', 'correct': 'True'},
            {'window_start': '2026-11-27T10:15:00+00:00', 'p_up': '0.6', 'call': 'UP', 'outcome': 'DOWN', 'correct': 'False'},
            {'window_start': '2026-11-27T10:30:00+00:00', 'p_up': '0.4', 'call': 'DOWN', 'outcome': ''}]   # still open
    a = bp.accuracy(rows)
    assert a['n'] == 2 and a['accuracy'] == 50 and a['brier'] == pytest.approx((0.4 ** 2 + 0.6 ** 2) / 2)


def test_scheduled_run_rides_out_a_network_blip(monkeypatch):
    """The Mac often starts a scheduled run before Wi-Fi is back: retry, don't crash."""
    import requests
    from datetime import datetime, timezone
    calls = []

    def update(now):
        calls.append(now)
        if len(calls) < 3:
            raise requests.ConnectionError("Failed to resolve 'api.exchange.coinbase.com' (NameResolutionError)")
        return {'current': None, 'rows': []}

    monkeypatch.setattr(bp, 'update', update)
    monkeypatch.setattr(bp.time, 'sleep', lambda s: None)
    bp.run_once(datetime(2026, 11, 28, 12, 1, tzinfo=timezone.utc))
    assert len(calls) == 3
