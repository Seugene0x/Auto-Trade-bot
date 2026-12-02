"""15-minute Bitcoin up/down prediction.

The question behind the "BTC Up or Down - 15 minutes" prediction markets (Polymarket,
Kalshi, Robinhood): will Bitcoin end this 15-minute window higher than it started?

At the start of each window it fits a small logistic-regression model on the last
`train_days` of Coinbase 15-minute candles and predicts P(up) for the window that just
opened. Every prediction is saved and scored once the window closes, so the running
accuracy is always on record. It places no trades anywhere: confident calls get a pretend
bet from a paper bankroll, priced at Kalshi's live odds for that window (KXBTC15M) plus its
taker fee, and settled by Kalshi's own result (a contract pays $1 if the call is right).

Why Coinbase candles: those markets settle on an index price (CF Benchmarks' BRTI),
which Coinbase feeds into; Alpaca's own BTC trades are too thin for 15-minute candles.

Expect accuracy close to 50%. Short-horizon Bitcoin moves are close to a coin flip;
the point of scoring every call is to show honestly whether the model beats one.

python btc_predict.py                      predict the current window, score finished ones
python btc_predict.py --loop               every 15 minutes, forever (Docker)
python btc_predict.py --status             recent calls and running accuracy
python btc_predict.py --backtest --days 180    walk-forward test against a coin flip
"""
import argparse
import csv
import fcntl
import json
import logging
import math
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
from ta.momentum import RSIIndicator

import network
from common import BASE_DIR, DATA_DIR

log = logging.getLogger('btc15m')

with open(os.path.join(BASE_DIR, 'crypto_config.json')) as f:
    CFG = json.load(f)['btc_15m']

WINDOW      = timedelta(minutes=15)
FINALIZE    = timedelta(seconds=20)    # how long Coinbase takes to finish a candle
FILES_DIR   = os.path.join(DATA_DIR, 'crypto_data')
CANDLES_CSV = os.path.join(FILES_DIR, 'btc_15m_candles.csv')
PREDICTIONS = os.path.join(FILES_DIR, 'btc_15m_predictions.csv')
PRED_FIELDS = ['window_start', 'window_end', 'p_up', 'call', 'start_price', 'end_price', 'outcome', 'correct',
               'stake', 'price', 'pnl', 'fee', 'kalshi']
COINBASE    = 'https://api.exchange.coinbase.com/products/{product}/candles'
KALSHI      = 'https://api.elections.kalshi.com/trade-api/v2'   # public market data, no key
KALSHI_SERIES = 'KXBTC15M'
KALSHI_FEE  = 0.07     # taker fee: round_up(0.07 × contracts × P × (1 − P)); KXBTC15M's multiplier is 1
BET_DEADLINE = timedelta(minutes=2)   # later, the market already knows part of the move and the model doesn't
FEATURES    = ['r1', 'r2', 'r4', 'r16', 'r96', 'vol_ratio', 'rsi', 'ema_gap', 'range_pos',
               'hour_sin', 'hour_cos', 'weekend']
DRY_RUN = False


# --- Data ---------------------------------------------------------------------------

def floor_window(t):
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def fetch_candles(start, end):
    """Coinbase 15-minute candles in [start, end), oldest first (300 per request, no key)."""
    rows, t = [], start
    while t < end:
        t2 = min(end, t + 300 * WINDOW)
        r = requests.get(COINBASE.format(product=CFG['product']), timeout=15,
                         params={'granularity': 900, 'start': t.isoformat(), 'end': t2.isoformat()},
                         headers={'User-Agent': 'trading-bot-btc-15m/1.0'})
        r.raise_for_status()
        rows.extend(r.json())
        t = t2
        time.sleep(0.15)                                # stay well under the public rate limit
    df = pd.DataFrame(rows, columns=['time', 'Low', 'High', 'Open', 'Close', 'Volume'])
    df['time'] = pd.to_datetime(df['time'], unit='s', utc=True)
    df = df.drop_duplicates('time').set_index('time').sort_index()
    return df[['Open', 'High', 'Low', 'Close', 'Volume']].astype(float)


def completed(df, now):
    """Drop the candle still forming: one stamped T covers [T, T + 15 min), and Coinbase needs
    ~20 s after that to finish it. Applies to every caller, so the Crypto page can't score a
    window on a half-finished candle either."""
    return df[df.index + WINDOW + FINALIZE <= now]


def recent_candles(now):
    """The last `train_days` (+ warm-up) of completed candles, cached so each run only
    fetches what's new."""
    keep_from = now - timedelta(days=CFG['train_days'] + 3)
    try:
        cached = pd.read_csv(CANDLES_CSV, index_col=0, parse_dates=True)
        cached.index = pd.to_datetime(cached.index, utc=True)
    except (OSError, ValueError):
        cached = pd.DataFrame()
    start = max(keep_from, cached.index[-1] - 2 * WINDOW) if len(cached) else keep_from
    fresh = fetch_candles(start, now)
    df = pd.concat([cached, fresh])
    df = df[~df.index.duplicated(keep='last')].sort_index()
    df = completed(df[df.index >= keep_from], now)
    if not DRY_RUN:
        os.makedirs(FILES_DIR, exist_ok=True)
        df.to_csv(CANDLES_CSV)
    return df


# --- Features and model -------------------------------------------------------------

def build_features(df):
    """Features for each candle from the candles BEFORE it, plus its up/down label.

    Returns are scaled by recent volatility so calm and wild weeks look alike to the
    model. Only the time of day is known in advance; everything else is shifted one
    candle so a row never sees its own candle (no look-ahead).
    """
    c = df['Close']
    lr = np.log(c).diff()
    vol16, vol96 = lr.rolling(16).std(), lr.rolling(96).std()
    f = pd.DataFrame(index=df.index)
    for k in (1, 2, 4, 16, 96):                      # 15 min, 30 min, 1 h, 4 h, 1 day
        f[f'r{k}'] = np.log(c / c.shift(k)) / (vol16 * math.sqrt(k))
    f['vol_ratio'] = np.log(vol16 / vol96)
    f['rsi'] = (RSIIndicator(c, window=14).rsi() - 50) / 50
    f['ema_gap'] = np.log(c / c.ewm(span=20, adjust=False).mean()) / vol16
    lo, hi = df['Low'].rolling(16).min(), df['High'].rolling(16).max()
    f['range_pos'] = (c - lo) / (hi - lo) - 0.5
    f = f.shift(1).replace([np.inf, -np.inf], np.nan)
    hours = df.index.hour + df.index.minute / 60
    f['hour_sin'], f['hour_cos'] = np.sin(2 * np.pi * hours / 24), np.cos(2 * np.pi * hours / 24)
    f['weekend'] = (df.index.dayofweek >= 5).astype(float)
    label = (df['Close'] > df['Open']).astype(float).where(df['Close'].notna())
    return f[FEATURES], label


def fit_logistic(X, y, l2):
    """L2-regularised logistic regression by Newton's method (intercept not penalised)."""
    X = np.c_[np.ones(len(X)), X]
    w = np.zeros(X.shape[1])
    penalty = l2 * np.eye(X.shape[1])
    penalty[0, 0] = 0
    for _ in range(50):
        p = 1 / (1 + np.exp(-X @ w))
        grad = X.T @ (p - y) + penalty @ w
        hess = (X * (p * (1 - p))[:, None]).T @ X + penalty
        step = np.linalg.solve(hess, grad)
        w -= step
        if np.abs(step).max() < 1e-9:
            break
    return w


def fit(features, labels):
    ok = features.notna().all(axis=1) & labels.notna()
    X = features[ok].to_numpy()
    mu, sd = X.mean(axis=0), X.std(axis=0)
    sd[sd == 0] = 1
    return {'mu': mu, 'sd': sd, 'w': fit_logistic((X - mu) / sd, labels[ok].to_numpy(), CFG['l2']),
            'rows': int(ok.sum())}


def predict(model, X):
    z = (np.asarray(X, float) - model['mu']) / model['sd']
    return 1 / (1 + np.exp(-(model['w'][0] + z @ model['w'][1:])))


# --- Live prediction and scoring ------------------------------------------------------

def predict_window(candles, window_start):
    """P(up) for the window starting at `window_start`, trained only on earlier candles."""
    extended = candles.reindex(candles.index.append(pd.DatetimeIndex([window_start])))
    extended = extended[~extended.index.duplicated(keep='first')].sort_index()
    features, labels = build_features(extended)
    train = (features.index < window_start) & \
            (features.index >= window_start - timedelta(days=CFG['train_days']))
    model = fit(features[train], labels[train])
    x = features.loc[[window_start]]
    if x.isna().any(axis=None):
        raise ValueError(f'not enough recent candles to describe the window at {window_start}')
    p = float(predict(model, x.to_numpy())[0])
    return {'window_start': window_start, 'window_end': window_start + WINDOW, 'p_up': p,
            'call': 'UP' if p >= 0.5 else 'DOWN', 'start_price': float(candles['Close'].iloc[-1]),
            'trained_on': model['rows']}


def read_predictions():
    try:
        with open(PREDICTIONS) as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def write_predictions(rows):
    if DRY_RUN:
        return
    os.makedirs(FILES_DIR, exist_ok=True)
    tmp = PREDICTIONS + '.tmp'
    with open(tmp, 'w', newline='') as f:
        w = csv.DictWriter(f, fieldnames=PRED_FIELDS)
        w.writeheader()
        w.writerows({k: r.get(k, '') for k in PRED_FIELDS} for r in rows)
    os.replace(tmp, PREDICTIONS)


def score(rows, candles):
    """Fill in what happened for every finished window (UP if it closed above its open), and
    settle its bet: by Kalshi's result once Kalshi has one, or for older fixed-price bets, by
    the same Coinbase outcome."""
    for r in rows:
        ts = pd.Timestamp(r['window_start'])
        if not r.get('outcome') and ts in candles.index:
            bar = candles.loc[ts]
            r['end_price'] = f"{bar['Close']:.2f}"
            r['outcome'] = 'UP' if bar['Close'] > bar['Open'] else 'DOWN'
            r['correct'] = str(r['call'] == r['outcome'])
        if r.get('stake') and not r.get('pnl') and r.get('outcome'):     # window over
            won = kalshi_won(r) if r.get('kalshi') else r['correct'] == 'True'
            if won is not None:                         # stake buys stake/price contracts, each pays $1 if right
                stake, fee = float(r['stake']), float(r.get('fee') or 0)
                r['pnl'] = f"{(stake / float(r['price']) if won else 0) - stake - fee:.2f}"
    return rows


# --- Kalshi (prices and results for the paper bets) -----------------------------------------

def kalshi_get(path, **params):
    r = requests.get(KALSHI + path, params=params, timeout=10, headers={'User-Agent': 'trading-bot-btc-15m/1.0'})
    r.raise_for_status()
    return r.json()


def kalshi_quote(window_start, up):
    """(ticker, ask) to buy the side we're betting on in this window's Kalshi market. Kalshi
    opens each market 10-20 s into its window, so wait up to 30 s for it to appear."""
    end = window_start + WINDOW
    for attempt in range(7):
        if attempt:
            time.sleep(5)
        market = next((m for m in kalshi_get('/markets', series_ticker=KALSHI_SERIES, status='open')['markets']
                       if pd.Timestamp(m['close_time']) == end and m.get('status') == 'active'), None)
        if market:
            return market['ticker'], float(market['yes_ask_dollars' if up else 'no_ask_dollars'])
    raise LookupError(f'Kalshi has no open market closing at {end:%H:%M} UTC')


def kalshi_won(r):
    """Whether the bet won, once Kalshi has settled its market; None until then."""
    try:
        result = kalshi_get(f"/markets/{r['kalshi']}")['market'].get('result')
    except (requests.RequestException, KeyError, ValueError) as e:
        log.warning(f"Kalshi result for {r['kalshi']} unavailable, retrying next run: {e}")
        return None
    # shortcut: a voided market (result not yes/no) stays riding; settle it by hand if Kalshi ever voids one
    return (result == 'yes') == (r['call'] == 'UP') if result in ('yes', 'no') else None


# --- Paper bets ---------------------------------------------------------------------------

def bankroll(rows):
    """Paper money free to bet: the start, plus settled wins and losses, less stakes and fees still riding."""
    settled = sum(float(r['pnl']) for r in rows if r.get('pnl'))
    riding = sum(float(r['stake']) + float(r.get('fee') or 0) for r in rows if r.get('stake') and not r.get('pnl'))
    return CFG['bankroll_usd'] + settled - riding


def bet_for(rows, p_up, window_start, now):
    """The paper bet on a new call: up to `bet_usd` of whole Kalshi contracts at the live ask, plus
    Kalshi's taker fee, when the model is confident, its probability beats that price (a positive
    expected value), the window has just opened and the bankroll covers it. No Kalshi price, no
    bet: a made-up price would make the P&L meaningless."""
    if max(p_up, 1 - p_up) * 100 < CFG['confident_pct'] or now - window_start > BET_DEADLINE:
        return {}
    try:
        ticker, ask = kalshi_quote(window_start, p_up >= 0.5)
    except (requests.RequestException, LookupError, TypeError, ValueError) as e:
        log.warning(f"No paper bet: no Kalshi price for the window at {window_start:%H:%M} UTC ({e!r})")
        return {}
    contracts = math.floor(CFG['bet_usd'] / ask) if 0 < ask < 1 else 0
    stake = contracts * ask
    fee = math.ceil(round(KALSHI_FEE * contracts * ask * (1 - ask) * 100, 6)) / 100
    if not contracts:
        return {}
    win_prob = max(p_up, 1 - p_up)
    if win_prob * contracts <= stake + fee:     # expected payout ($1 per winning contract) must beat the cost
        print(f"No paper bet: the model gives {win_prob:.1%}, but Kalshi charges "
              f"{(stake + fee) / contracts * 100:.1f}¢ a contract with the fee")
        return {}
    if stake + fee > bankroll(rows):
        return {}
    return {'stake': f'{stake:.2f}', 'price': f'{ask:.4f}', 'fee': f'{fee:.2f}', 'kalshi': ticker}


def bet_summary(rows):
    done = [r for r in rows if r.get('pnl')]
    return {'bankroll': bankroll(rows), 'start': CFG['bankroll_usd'], 'bets': len(done),
            'won': sum(float(r['pnl']) > 0 for r in done), 'pnl': sum(float(r['pnl']) for r in done)}


def accuracy(rows, since=None):
    done = [r for r in rows if r.get('outcome') and (since is None or r['window_start'] >= since)]
    if not done:
        return None
    hits = sum(r['correct'] == 'True' for r in done)
    brier = sum((float(r['p_up']) - (r['outcome'] == 'UP')) ** 2 for r in done) / len(done)
    return {'n': len(done), 'accuracy': hits / len(done) * 100, 'brier': brier}


@contextmanager
def files_lock():
    """The scheduled job and the dashboard can both record calls; one at a time."""
    os.makedirs(FILES_DIR, exist_ok=True)
    with open(os.path.join(FILES_DIR, '.btc15m.lock'), 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def update(now=None):
    """Score finished windows and record the call for the window that just opened.

    The call is only made once Coinbase has the candle that closed at the window's
    start; until then `current` is None and the caller retries. Safe to call from
    several processes: the files are locked and each window is recorded once.
    """
    now = now or datetime.now(timezone.utc)
    window = floor_window(now)
    with files_lock():
        candles = recent_candles(now)
        rows = score(read_predictions(), candles)
        current = next((r for r in rows if r['window_start'] == window.isoformat()), None)
        ready = len(candles) > 0 and candles.index[-1] == window - WINDOW
        if current is None and ready:
            pred = predict_window(candles, window)
            current = {'window_start': window.isoformat(), 'window_end': pred['window_end'].isoformat(),
                       'p_up': f"{pred['p_up']:.4f}", 'call': pred['call'],
                       'start_price': f"{pred['start_price']:.2f}", **bet_for(rows, pred['p_up'], window, now)}
            rows.append(current)
        write_predictions(rows)          # never trim: the bankroll and all-time stats sum every row
    return {'window': window, 'current': current, 'rows': rows, 'ready': ready,
            'last_close': float(candles['Close'].iloc[-1]) if len(candles) else None}


def run_once(now=None):
    now = now or datetime.now(timezone.utc)
    window = floor_window(now)
    if now - window < FINALIZE:
        time.sleep((FINALIZE - (now - window)).total_seconds())   # let Coinbase finish the last candle
        now = datetime.now(timezone.utc)
    # A scheduled run often starts as the Mac wakes, before Wi-Fi is back: ride that out
    result = network.with_retries(lambda: update(now), log, 'BTC 15-minute update')
    cur = result['current']
    if cur is None:
        print(f"BTC {window:%H:%M} UTC: Coinbase hasn't published the last candle yet — try again shortly")
        return
    p = float(cur['p_up'])
    print(f"BTC {window:%H:%M}-{window + WINDOW:%H:%M} UTC: {cur['call']} (P(up) {p * 100:.1f}%, "
          f"confidence {abs(p - 0.5) * 200:.0f}%) | start ${float(cur['start_price']):,.2f}")
    if cur.get('stake'):
        print(f"Paper bet: ${float(cur['stake']):,.2f} on {cur['call']} at {float(cur['price']) * 100:.1f}¢ a contract"
              + (f" + ${float(cur['fee']):.2f} fee ({cur['kalshi']})" if cur.get('kalshi') else ''))
    day = accuracy(result['rows'], (now - timedelta(days=1)).isoformat())
    if day:
        print(f"Last 24 h: {day['accuracy']:.1f}% right over {day['n']} windows (a coin flip is 50%)")
    print_bets(result['rows'])


def print_bets(rows):
    b = bet_summary(rows)
    print(f"Paper bankroll: ${b['bankroll']:,.2f} (started ${b['start']:,.0f}) · {b['bets']} bets settled, "
          f"{b['won']} won, P&L ${b['pnl']:+,.2f}")


def status():
    rows = read_predictions()
    if not rows:
        print('No predictions yet. Run: python btc_predict.py')
        return
    now = datetime.now(timezone.utc)
    print(f"{'window (UTC)':18}{'call':>6}{'P(up)':>8}{'result':>8}")
    for r in rows[-12:]:
        print(f"{r['window_start'][5:16].replace('T', ' '):18}{r['call']:>6}{float(r['p_up']) * 100:>7.1f}%"
              f"{(r['outcome'] or 'open'):>8}{'  ✓' if r['correct'] == 'True' else '  ✕' if r['correct'] == 'False' else ''}")
    print()
    for label, since in (('Last 24 hours', now - timedelta(days=1)), ('Last 7 days', now - timedelta(days=7)),
                         ('All time', None)):
        a = accuracy(rows, since.isoformat() if since else None)
        if a:
            print(f"{label:14} {a['accuracy']:5.1f}% right over {a['n']:>5} windows · Brier {a['brier']:.4f} "
                  f"(a coin flip scores 0.2500)")
    print_bets(rows)


# --- Walk-forward backtest -------------------------------------------------------------

def walk_forward(candles, days):
    """Refit every day on the previous `train_days`, predict that day's windows."""
    features, labels = build_features(candles)
    end = candles.index[-1]
    out = []
    for day in pd.date_range((end - timedelta(days=days)).floor('D'), end, freq='D'):
        train = (features.index < day) & (features.index >= day - timedelta(days=CFG['train_days']))
        test = (features.index >= day) & (features.index < day + timedelta(days=1))
        model = fit(features[train], labels[train])
        X = features[test]
        ok = X.notna().all(axis=1) & labels[test].notna()
        if ok.any():
            out.append(pd.DataFrame({'p_up': predict(model, X[ok].to_numpy()), 'up': labels[test][ok]},
                                    index=X[ok].index))
    return pd.concat(out)


def report(preds):
    n, up = len(preds), preds['up'].mean()
    hit = ((preds['p_up'] >= 0.5) == (preds['up'] == 1)).mean()
    brier = ((preds['p_up'] - preds['up']) ** 2).mean()
    edge = abs(preds['p_up'] - 0.5) * 2 * 100 >= CFG['confident_pct'] * 2 - 100
    conf_hit = ((preds['p_up'][edge] >= 0.5) == (preds['up'][edge] == 1)).mean() if edge.any() else float('nan')
    se = math.sqrt(0.25 / n) * 100
    print(f"{n:,} windows · BTC closed up {up * 100:.1f}% of the time")
    print(f"Model:          {hit * 100:.2f}% right  (coin flip 50%, always-UP {max(up, 1 - up) * 100:.2f}%; "
          f"±{1.96 * se:.2f} points is noise at 95%)")
    print(f"Brier score:    {brier:.4f}  (coin flip 0.2500, lower is better)")
    print(f"Confident calls (P ≥ {CFG['confident_pct']}% either way): {edge.mean() * 100:.1f}% of windows, "
          f"{conf_hit * 100:.1f}% right")
    bets = np.where((preds['p_up'] >= 0.5) == (preds['up'] == 1), 1.0, -1.0)[edge.to_numpy()]
    if len(bets):
        print(f"Paper bets:     $10 per confident call at even odds (50¢) -> {bets.sum() * 10:+,.0f} over "
              f"{len(bets):,} bets, before the market's fees and spread")
    buckets = pd.cut(preds['p_up'], [0, 0.45, 0.48, 0.5, 0.52, 0.55, 1])
    table = preds.groupby(buckets, observed=True)['up'].agg(['count', 'mean'])
    table['mean'] = (table['mean'] * 100).round(1)
    print('\nCalibration: when the model said P(up) was in this range, how often BTC actually rose')
    print(table.rename(columns={'count': 'windows', 'mean': 'rose %'}).to_string())


def backtest(days):
    now = datetime.now(timezone.utc)
    print(f"Downloading {days + CFG['train_days']} days of Coinbase 15-minute candles...")
    candles = completed(fetch_candles(now - timedelta(days=days + CFG['train_days'] + 2), now), now)
    report(walk_forward(candles, days))


def loop():
    while True:
        try:
            run_once()
        except Exception as e:
            print(f"{datetime.now(timezone.utc):%H:%M:%S} prediction failed: {e}", file=sys.stderr)
        nxt = floor_window(datetime.now(timezone.utc)) + WINDOW
        time.sleep(max(1.0, (nxt - datetime.now(timezone.utc)).total_seconds()))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='15-minute Bitcoin up/down prediction (paper bets only).')
    parser.add_argument('--loop', action='store_true', help='predict every 15 minutes, forever')
    parser.add_argument('--status', action='store_true', help='recent calls and running accuracy')
    parser.add_argument('--backtest', action='store_true', help='walk-forward test of the model')
    parser.add_argument('--days', type=int, default=180, help='backtest length in days (default 180)')
    parser.add_argument('--dry-run', action='store_true', help="predict, but don't save anything")
    args = parser.parse_args()
    DRY_RUN = args.dry_run
    if args.backtest:
        backtest(args.days)
    elif args.status:
        status()
    elif args.loop:
        loop()
    else:
        run_once()
