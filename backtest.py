"""Portfolio backtest that follows the same rules as trader.py.

Day-by-day timeline (the live bot's, except that the earnings blackout isn't modelled):
  close of day t   -> signals computed on the completed bar t (compute_signals)
  open of day t+1  -> the morning run (10:00 live; modelled at the day's open):
                      sells first; then buys in ticker order (sized by
                      plan_position, group caps, the new-positions-per-run cap and
                      available money respected),
                      funded by selling the idle-cash ETF if needed; leftover cash
                      is swept back into the idle-cash ETF. Slippage on every fill.
  during day t+1   -> Alpaca's trailing stop exits when Low <= the trailing stop level

Research strategies (--strategy trend|momentum) are simple monthly-rebalanced
allocations used for comparison only; the live bot does not trade them.

Usage:
  python backtest.py                              # last 5 years, settings from config.json
  python backtest.py --years 10
  python backtest.py --start 2016-01-01 --end 2020-12-31
  python backtest.py --universe sectors           # 11 S&P sector ETFs (no hindsight in the picks)
  python backtest.py --idle none --risk-model fixed   # compare against the old behaviour
  python backtest.py --strategy trend             # SPY above its 200-day SMA, else T-bills
  python backtest.py --strategy momentum          # best 12-month asset class, else T-bills
"""
import argparse
import math
import os
from datetime import date, timedelta

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from common import BASE_DIR, CONFIG, blocking_group, plan_position
from strategy import compute_signals, describe, get_data, signal_reasons, split_incomplete_bar, strategy_params

BENCHMARK   = 'SPY'
SECTOR_ETFS = ['XLB', 'XLC', 'XLE', 'XLF', 'XLI', 'XLK', 'XLP', 'XLRE', 'XLU', 'XLV', 'XLY']

# Research strategies: monthly-rebalanced, published-in-the-literature allocations
CASH_ETF      = 'BIL'                              # Treasury bills
MOMENTUM_SET  = ['SPY', 'EFA', 'IEF', 'GLD']       # US stocks, intl stocks, bonds, gold
LOOKBACK_DAYS = 252                                # ~12 months


def trend_targets(data, day):
    """Trend filter: hold SPY while it closes above its 200-day SMA, else T-bills."""
    spy = data['SPY'].loc[:day]
    return {'SPY': 1.0} if spy['Close'].iloc[-1] > spy['sma_200'].iloc[-1] else {CASH_ETF: 1.0}


def trailing_return(data, ticker, day, lookback=LOOKBACK_DAYS):
    close = data[ticker]['Close'].loc[:day]
    if len(close) <= lookback:
        return None
    return close.iloc[-1] / close.iloc[-1 - lookback] - 1


def momentum_targets(data, day):
    """Asset-class momentum: hold the best 12-month performer among stocks, intl
    stocks, bonds and gold — but only if it beat T-bills; otherwise hold T-bills."""
    returns = {t: trailing_return(data, t, day) for t in MOMENTUM_SET if t in data}
    returns = {t: r for t, r in returns.items() if r is not None}
    if not returns:
        return {CASH_ETF: 1.0}
    best = max(returns, key=returns.get)
    cash = trailing_return(data, CASH_ETF, day) or 0.0
    return {best: 1.0} if returns[best] > cash else {CASH_ETF: 1.0}


STRATEGIES = {'trend': (trend_targets, ['SPY', CASH_ETF]),
              'momentum': (momentum_targets, MOMENTUM_SET + [CASH_ETF])}


def simulate_allocation(data, start, end, cfg, targets_fn):
    """Monthly rebalance: decide at each month's last close, trade at the next open.

    Holdings only change when the target changes, so a month that keeps the same
    asset costs nothing. Whole shares, slippage on every fill, never borrows.
    """
    slip    = cfg.get('backtest_slippage_pct', 0.0)
    capital = float(cfg['starting_capital'])
    calendar = data[BENCHMARK].index
    calendar = calendar[(calendar >= pd.Timestamp(start)) & (calendar <= pd.Timestamp(end))]

    def px(t, day, col):
        v = data[t][col].get(day)
        return None if v is None or math.isnan(v) else float(v)

    cash, holdings, current, pending = capital, {}, None, None
    equity, switches = [], []
    for i, day in enumerate(calendar):
        # Morning: act on the decision made at the previous close
        if pending is not None and set(pending) == current:
            pending = None                                              # no change, no cost
        if pending is not None:
            opens = {t: px(t, day, 'Open') for t in set(holdings) | set(pending)}
            if all(v is not None for v in opens.values()):              # else retry next day
                for t, shares in holdings.items():                      # sell everything
                    cash += shares * opens[t] * (1 - slip)
                holdings, pv = {}, cash
                for t, w in pending.items():                            # buy the targets
                    shares = int(pv * w // (opens[t] * (1 + slip)))
                    cash -= shares * opens[t] * (1 + slip)
                    holdings[t] = shares
                switches.append((day.date(), '+'.join(sorted(pending))))
                current, pending = set(pending), None

        value = cash + sum(s * (px(t, day, 'Close') or 0.0) for t, s in holdings.items())
        equity.append(value)

        # Evening: decide on the first day and at every month's last close
        is_month_end = i + 1 < len(calendar) and calendar[i + 1].month != day.month
        if i == 0 or is_month_end:
            pending = targets_fn(data, day)

    return {'equity': pd.Series(equity, index=calendar), 'switches': switches}


def report_allocation(name, res, bench):
    s, b = curve_stats(res['equity']), curve_stats(bench)
    eq = res['equity']
    print(f"\n{'=' * 66}")
    print(f"  RESEARCH STRATEGY: {name}  |  {eq.index[0].date()} -> {eq.index[-1].date()}")
    print(f"  {(trend_targets if name == 'trend' else momentum_targets).__doc__.splitlines()[0]}")
    print(f"{'=' * 66}")
    print(f"  {'':<24}{'Strategy':>14}{'SPY buy & hold':>18}")
    print(f"  {'Total return':<24}{s['total']:>+13.1f}%{b['total']:>+17.1f}%")
    print(f"  {'CAGR':<24}{s['cagr']:>+13.1f}%{b['cagr']:>+17.1f}%")
    print(f"  {'Max drawdown':<24}{s['maxdd']:>13.1f}%{b['maxdd']:>17.1f}%")
    print(f"  {'Sharpe (rf=0)':<24}{s['sharpe']:>14.2f}{b['sharpe']:>18.2f}")
    print(f"  {'Switches':<24}{len(res['switches']):>14}")
    print(f"\n  --- Return by calendar year ---")
    ys, yb = yearly_returns(eq), yearly_returns(bench)
    for year in ys.index:
        mark = '  beat SPY' if ys[year] > yb[year] else ''
        print(f"  {year}   strategy {ys[year]:>+7.1f}%   SPY {yb[year]:>+7.1f}%{mark}")
    recent = ', '.join(f"{d} {t}" for d, t in res['switches'][-8:])
    print(f"\n  Recent switches: {'... ' if len(res['switches']) > 8 else ''}{recent}")
    print("\n  Research only — the live bot does not trade this strategy.")


def load_universe(tickers, start, end, extra=()):
    """Download each ticker with enough warm-up history for the 200-day SMA."""
    warmup = start - timedelta(days=420)
    params = strategy_params(CONFIG)
    data = {}
    for t in sorted(set(tickers) | {BENCHMARK} | {x for x in extra if x}):
        try:
            raw = get_data(t, start=warmup, end=end + timedelta(days=1))   # yfinance `end` is exclusive
        except ValueError:
            print(f"  {t}: no data in this period — skipped")
            continue
        completed, _ = split_incomplete_bar(raw)
        data[t] = compute_signals(completed, **params)
    return data


def simulate(data, tickers, start, end, cfg):
    max_pos  = cfg['max_positions']
    max_new  = cfg.get('safety', {}).get('max_new_positions_per_run', max_pos)
    groups   = cfg.get('position_groups', {})
    slip     = cfg.get('backtest_slippage_pct', 0.0)
    capital  = float(cfg['starting_capital'])
    idle     = cfg.get('idle_cash_ticker') or None
    buf_frac = cfg.get('idle_cash_buffer_pct', 1.0) / 100 if idle else 0.0
    tickers  = [t for t in tickers if t in data]

    calendar = data[BENCHMARK].index
    calendar = calendar[(calendar >= pd.Timestamp(start)) & (calendar <= pd.Timestamp(end))]
    frames = {t: data[t].reindex(calendar) for t in tickers}
    O   = {t: f['Open'].to_numpy(float)  for t, f in frames.items()}
    H   = {t: f['High'].to_numpy(float)  for t, f in frames.items()}
    L   = {t: f['Low'].to_numpy(float)   for t, f in frames.items()}
    C   = {t: f['Close'].to_numpy(float) for t, f in frames.items()}
    ATR = {t: f['atr'].to_numpy(float)   for t, f in frames.items()}
    BUY  = {t: f['buy'].eq(True).to_numpy()  for t, f in frames.items()}
    SELL = {t: f['sell'].eq(True).to_numpy() for t, f in frames.items()}
    if idle:
        idle_f = data[idle].reindex(calendar)
        IO, IC = idle_f['Open'].to_numpy(float), idle_f['Close'].to_numpy(float)

    cash, positions, trades = capital, {}, []
    idle_shares, idle_last = 0, None
    last_close = {}
    equity, invested, parked = [], [], []
    pending_sells, pending_buys = [], []

    def close_trade(t, px, i, reason):
        nonlocal cash
        p = positions.pop(t)
        cash += p['shares'] * px
        trades.append({
            'ticker': t, 'entry_date': p['entry_date'].date(), 'exit_date': calendar[i].date(),
            'hold_days': (calendar[i] - p['entry_date']).days,
            'shares': p['shares'], 'entry_price': round(p['entry_price'], 2), 'exit_price': round(px, 2),
            'size_pct': round(p['size_pct'], 1),
            'pnl': round((px - p['entry_price']) * p['shares'], 2),
            'pnl_pct': round((px - p['entry_price']) / p['entry_price'] * 100, 2),
            'entry_reason': p['reason'], 'exit_reason': reason,
        })

    for i, day in enumerate(calendar):
        has_bar  = {t: not math.isnan(O[t][i]) for t in tickers}
        idle_px  = IO[i] if idle and not math.isnan(IO[i]) else None

        # 1. Morning run at the open — sells first
        for t, reason in pending_sells:
            if t in positions and has_bar[t]:
                close_trade(t, O[t][i] * (1 - slip), i, reason)

        idle_val = idle_shares * (idle_px or idle_last or 0)
        pv_open  = cash + idle_val + sum(p['shares'] * (O[t][i] if has_bar[t] else last_close[t])
                                         for t, p in positions.items())
        buffer   = buf_frac * pv_open

        # Plan buys against cash + what could be raised from the idle ETF
        available = cash + (idle_shares * idle_px * (1 - slip) if idle_px else 0) - buffer
        held, planned = set(positions), []
        for t, reason, atr in pending_buys:
            if (t in held or not has_bar[t] or len(held) >= max_pos or len(planned) >= max_new
                    or blocking_group(t, held, groups)):
                continue
            px   = O[t][i] * (1 + slip)
            plan = plan_position(cfg, pv_open, px, atr)
            cost = plan['shares'] * px
            if plan['shares'] == 0 or cost > available:
                continue
            planned.append((t, reason, plan, px))
            available -= cost
            held.add(t)

        # Raise cash from the idle ETF if the planned buys need it
        need = sum(pl['shares'] * px for _, _, pl, px in planned) + buffer - cash
        if planned and need > 0 and idle_shares and idle_px:
            n = min(idle_shares, math.ceil(need / (idle_px * (1 - slip))))
            cash += n * idle_px * (1 - slip)
            idle_shares -= n

        for t, reason, plan, px in planned:
            cost = plan['shares'] * px
            if cost > cash:
                continue
            cash -= cost
            positions[t] = {'shares': plan['shares'], 'entry_price': px, 'entry_date': day,
                            'hwm': O[t][i], 'trail_price': plan['trail_price'],
                            'trail_pct': (plan['trail_percent'] or 0) / 100,
                            'size_pct': cost / pv_open * 100, 'reason': reason}

        # Sweep spare cash into the idle ETF (only meaningful amounts, to avoid churn)
        if idle_px and cash - buffer > buffer:
            n = int((cash - buffer) // (idle_px * (1 + slip)))
            cash -= n * idle_px * (1 + slip)
            idle_shares += n

        # 2. Intraday: broker-side trailing stop, checked against the high-water mark
        #    through yesterday, then updated with today's high (conservative)
        for t in list(positions):
            if not has_bar[t]:
                continue
            p    = positions[t]
            stop = p['hwm'] - p['trail_price'] if p['trail_price'] else p['hwm'] * (1 - p['trail_pct'])
            if O[t][i] <= stop:
                close_trade(t, O[t][i] * (1 - slip), i, 'trailing stop (gap down)')
            elif L[t][i] <= stop:
                close_trade(t, stop * (1 - slip), i, 'trailing stop')
            else:
                p['hwm'] = max(p['hwm'], H[t][i])

        # 3. Close: mark to market and queue tomorrow's orders
        for t in tickers:
            if has_bar[t]:
                last_close[t] = C[t][i]
        if idle and not math.isnan(IC[i]):
            idle_last = IC[i]
        held_value = sum(p['shares'] * last_close[t] for t, p in positions.items())
        idle_value = idle_shares * (idle_last or 0)
        equity.append(cash + held_value + idle_value)
        invested.append(held_value)
        parked.append(idle_value)

        pending_sells = [(t, 'signal: ' + describe(signal_reasons(frames[t].iloc[i])))
                         for t in positions if has_bar[t] and SELL[t][i]]
        pending_buys  = [(t, describe(signal_reasons(frames[t].iloc[i])), ATR[t][i])
                         for t in tickers if t not in positions and has_bar[t] and BUY[t][i]]

    equity = pd.Series(equity, index=calendar)
    return {
        'equity':   equity,
        'exposure': pd.Series(invested, index=calendar) / equity,
        'parked':   pd.Series(parked, index=calendar) / equity,
        'trades':   pd.DataFrame(trades),
        'open_pos': {t: p['shares'] * (last_close[t] - p['entry_price']) for t, p in positions.items()},
    }


def curve_stats(equity):
    rets   = equity.pct_change().dropna()
    years  = max((equity.index[-1] - equity.index[0]).days / 365.25, 1e-9)
    total  = equity.iloc[-1] / equity.iloc[0] - 1
    sharpe = rets.mean() / rets.std() * np.sqrt(252) if rets.std() > 0 else 0.0
    return {
        'total':  total * 100,
        'cagr':   ((1 + total) ** (1 / years) - 1) * 100,
        'maxdd':  ((equity / equity.cummax()) - 1).min() * 100,
        'sharpe': sharpe,
    }


def yearly_returns(equity):
    year_end = equity.groupby(equity.index.year).last()
    base     = year_end.shift(1)
    base.iloc[0] = equity.iloc[0]
    return (year_end / base - 1) * 100


def benchmark_curve(data, equity):
    spy = data[BENCHMARK]['Close'].reindex(equity.index)
    return spy / spy.iloc[0] * equity.iloc[0]


def report(res, bench, tickers, cfg):
    equity, trades = res['equity'], res['trades']
    s, b = curve_stats(equity), curve_stats(bench)
    idle = cfg.get('idle_cash_ticker') or 'none'
    stops = (f"{cfg['atr_stop_multiple']}x ATR stop, {cfg['risk_per_trade_pct']}% risk per trade"
             if cfg.get('risk_model') == 'atr' else f"{cfg['stop_loss_pct'] * 100:.0f}% stop, equal-size positions")
    w = 66
    print(f"\n{'=' * w}")
    print(f"  PORTFOLIO BACKTEST  |  {equity.index[0].date()} -> {equity.index[-1].date()}")
    print(f"  {len(tickers)} tickers | {stops} | idle cash: {idle}")
    print(f"  {cfg.get('backtest_slippage_pct', 0) * 100:.2f}% slippage per fill, same rules as trader.py")
    print(f"{'=' * w}")
    print(f"  {'':<24}{'Strategy':>14}{'SPY buy & hold':>18}")
    print(f"  {'Final value':<24}{equity.iloc[-1]:>14,.0f}{bench.iloc[-1]:>18,.0f}")
    print(f"  {'Total return':<24}{s['total']:>+13.1f}%{b['total']:>+17.1f}%")
    print(f"  {'CAGR':<24}{s['cagr']:>+13.1f}%{b['cagr']:>+17.1f}%")
    print(f"  {'Max drawdown':<24}{s['maxdd']:>13.1f}%{b['maxdd']:>17.1f}%")
    print(f"  {'Sharpe (rf=0)':<24}{s['sharpe']:>14.2f}{b['sharpe']:>18.2f}")
    print(f"  {'Avg in signal trades':<24}{res['exposure'].mean() * 100:>13.0f}%")
    if idle != 'none':
        print(f"  {'Avg parked in ' + idle:<24}{res['parked'].mean() * 100:>13.0f}%")

    print(f"\n  --- Return by calendar year ---")
    ys, yb = yearly_returns(equity), yearly_returns(bench)
    for year in ys.index:
        mark = '  beat SPY' if ys[year] > yb[year] else ''
        print(f"  {year}   strategy {ys[year]:>+7.1f}%   SPY {yb[year]:>+7.1f}%{mark}")

    print(f"\n  --- Trades ---")
    if trades.empty:
        print("  No completed trades.")
    else:
        wins, losses = trades[trades.pnl > 0], trades[trades.pnl <= 0]
        pf = wins.pnl.sum() / abs(losses.pnl.sum()) if len(losses) and losses.pnl.sum() else float('inf')
        n_stops = trades.exit_reason.str.startswith('trailing stop').sum()
        print(f"  Completed trades:    {len(trades)}  ({n_stops} trailing stops, {len(trades) - n_stops} signal exits)")
        print(f"  Win rate:            {len(wins) / len(trades) * 100:.1f}%")
        print(f"  Avg win / avg loss:  {wins.pnl_pct.mean() if len(wins) else 0:+.1f}% / "
              f"{losses.pnl_pct.mean() if len(losses) else 0:+.1f}%")
        print(f"  Profit factor:       {pf:.2f}")
        print(f"  Avg position size:   {trades.size_pct.mean():.1f}% of portfolio")
        print(f"  Avg hold:            {trades.hold_days.mean():.0f} days")
        if len(trades) < 30:
            print(f"  NOTE: under 30 trades — win rate and profit factor are mostly noise.")

        print(f"\n  {'Ticker':<7}{'Trades':>7}{'Win rate':>10}{'P&L':>12}")
        for t, g in trades.groupby('ticker'):
            print(f"  {t:<7}{len(g):>7}{(g.pnl > 0).mean() * 100:>9.0f}%{g.pnl.sum():>+12,.0f}")

    if res['open_pos']:
        print(f"\n  Still holding: " + ', '.join(f"{t} ({v:+,.0f})" for t, v in res['open_pos'].items()))
    print(f"\n  Results on years you tuned against are optimistic. Check other periods with")
    print(f"  --start/--end and an unbiased ticker list with --universe sectors.")


def save_chart(equity, bench, path):
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.7, 0.3],
                        vertical_spacing=0.06,
                        subplot_titles=('Portfolio value', 'Drawdown (%)'))
    fig.add_trace(go.Scatter(x=equity.index, y=equity, name='Strategy',
                             line=dict(color='#2ECC71', width=2)), row=1, col=1)
    fig.add_trace(go.Scatter(x=bench.index, y=bench, name='SPY buy & hold',
                             line=dict(color='#95A5A6', width=1.5, dash='dash')), row=1, col=1)
    for series, name, color in [(equity, 'Strategy', '#2ECC71'), (bench, 'SPY', '#95A5A6')]:
        dd = (series / series.cummax() - 1) * 100
        fig.add_trace(go.Scatter(x=dd.index, y=dd, name=f'{name} drawdown', showlegend=False,
                                 line=dict(color=color, width=1)), row=2, col=1)
    fig.update_layout(title='Portfolio backtest vs SPY', height=750, hovermode='x unified',
                      template='plotly_dark',
                      legend=dict(orientation='h', yanchor='bottom', y=1.02, xanchor='right', x=1))
    fig.write_html(path)
    print(f"\n  Chart saved -> {path}")


def main():
    parser = argparse.ArgumentParser(description='Portfolio backtest using the live trading rules.')
    parser.add_argument('--years', type=float, default=5, help='length of backtest ending today (default 5)')
    parser.add_argument('--start', type=date.fromisoformat, help='start date YYYY-MM-DD (overrides --years)')
    parser.add_argument('--end', type=date.fromisoformat, default=date.today(), help='end date YYYY-MM-DD')
    parser.add_argument('--universe', choices=['watchlist', 'sectors'], default='watchlist',
                        help="'watchlist' = config tickers, 'sectors' = the 11 S&P sector ETFs")
    parser.add_argument('--tickers', help='comma-separated tickers (overrides --universe)')
    parser.add_argument('--idle', help="idle-cash ETF, or 'none' (default: config idle_cash_ticker)")
    parser.add_argument('--risk-model', choices=['atr', 'fixed'], help='default: config risk_model')
    parser.add_argument('--strategy', choices=['signals', 'trend', 'momentum'], default='signals',
                        help="'signals' = the live bot's rules (default); 'trend' / 'momentum' = "
                             "research allocations for comparison")
    parser.add_argument('--no-chart', action='store_true', help='skip the HTML chart')
    args = parser.parse_args()

    cfg = dict(CONFIG)
    if args.idle is not None:
        cfg['idle_cash_ticker'] = None if args.idle.lower() == 'none' else args.idle.upper()
    if args.risk_model:
        cfg['risk_model'] = args.risk_model

    if args.tickers:
        tickers = [t.strip().upper() for t in args.tickers.split(',') if t.strip()]
    else:
        tickers = SECTOR_ETFS if args.universe == 'sectors' else cfg['tickers']

    end   = args.end
    start = args.start or end - timedelta(days=round(args.years * 365.25))

    if args.strategy != 'signals':
        targets_fn, universe = STRATEGIES[args.strategy]
        print(f"Downloading {len(universe)} tickers...")
        data  = load_universe(universe, start, end)
        res   = simulate_allocation(data, start, end, cfg, targets_fn)
        bench = benchmark_curve(data, res['equity'])
        report_allocation(args.strategy, res, bench)
        if not args.no_chart:
            save_chart(res['equity'], bench, os.path.join(BASE_DIR, 'backtest.html'))
        return

    print(f"Downloading {len(tickers)} tickers...")
    data = load_universe(tickers, start, end, extra=[cfg.get('idle_cash_ticker')])
    res  = simulate(data, tickers, start, end, cfg)
    bench = benchmark_curve(data, res['equity'])

    report(res, bench, [t for t in tickers if t in data], cfg)
    trades_path = os.path.join(BASE_DIR, 'backtest_trades.csv')
    res['trades'].to_csv(trades_path, index=False)
    print(f"  Trade list saved -> {trades_path}")
    if not args.no_chart:
        save_chart(res['equity'], bench, os.path.join(BASE_DIR, 'backtest.html'))


if __name__ == '__main__':
    main()
