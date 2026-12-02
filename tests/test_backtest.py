"""Portfolio simulator mechanics on hand-built price paths."""
import numpy as np
import pandas as pd

from backtest import momentum_targets, simulate, simulate_allocation, trend_targets

IDX = pd.bdate_range('2024-01-01', periods=10)
CFG = {'max_positions': 1, 'position_groups': {}, 'backtest_slippage_pct': 0.0,
       'starting_capital': 10_000, 'idle_cash_ticker': None, 'idle_cash_buffer_pct': 1.0,
       'risk_model': 'fixed', 'stop_loss_pct': 0.07,
       'atr_stop_multiple': 3, 'risk_per_trade_pct': 0.5, 'max_position_pct': 100}


def frame(opens, highs=None, lows=None, buy=(), sell=()):
    o = np.asarray(opens, dtype=float)
    n = len(o)
    df = pd.DataFrame({'Open': o,
                       'High': o if highs is None else np.asarray(highs, float),
                       'Low':  o if lows is None else np.asarray(lows, float),
                       'Close': o}, index=IDX[:n])
    df['atr']  = 1.0
    df['buy']  = [i in buy for i in range(n)]
    df['sell'] = [i in sell for i in range(n)]
    df['rsi_signal'] = np.where(df['buy'], 'buy', np.where(df['sell'], 'sell', 'none'))
    df['sma_signal'] = 'none'
    return df


def run(tickers_frames, cfg=CFG, extra=None):
    data = {'SPY': frame([100] * len(IDX)), **tickers_frames, **(extra or {})}
    return simulate(data, list(tickers_frames), IDX[0], IDX[-1], cfg)


def test_signals_execute_at_the_next_open():
    aaa = frame([100, 100, 102, 104, 104, 106, 106, 106, 106, 106], buy={1}, sell={4})
    t = run({'AAA': aaa})['trades'].iloc[0]
    assert t.entry_date == IDX[2].date() and t.entry_price == 102     # signal on day 1 -> buy day 2 open
    assert t.exit_date == IDX[5].date() and t.exit_price == 106       # signal on day 4 -> sell day 5 open
    assert t.exit_reason.startswith('signal')


def test_trailing_stop_exits_at_the_stop_level():
    aaa = frame(opens=[100, 100, 100, 110, 115, 115, 115, 115, 115, 115],
                highs=[100, 100, 100, 120, 115, 115, 115, 115, 115, 115],
                lows= [100, 100, 100, 105, 110, 115, 115, 115, 115, 115], buy={1})
    t = run({'AAA': aaa})['trades'].iloc[0]
    assert t.exit_reason == 'trailing stop'
    assert t.exit_price == round(120 * 0.93, 2)                        # high-water 120, 7% trail


def test_gap_below_the_stop_fills_at_the_open():
    aaa = frame(opens=[100, 100, 100, 110, 105, 105, 105, 105, 105, 105],
                highs=[100, 100, 100, 120, 105, 105, 105, 105, 105, 105],
                lows= [100, 100, 100, 105, 100, 105, 105, 105, 105, 105], buy={1})
    t = run({'AAA': aaa})['trades'].iloc[0]
    assert t.exit_reason == 'trailing stop (gap down)' and t.exit_price == 105


def test_slots_and_cash_are_respected():
    both = {'AAA': frame([100] * 10, buy={1}), 'BBB': frame([50] * 10, buy={1})}
    res = run(both)
    assert set(res['open_pos']) == {'AAA'}                             # max_positions = 1
    assert res['exposure'].max() <= 1.0 + 1e-9                          # never more than 100% invested


def test_new_positions_per_run_are_capped_like_the_live_bot():
    three = {t: frame([50] * 10, buy={1}) for t in ('AAA', 'BBB', 'CCC')}
    cfg = {**CFG, 'max_positions': 3, 'max_position_pct': 30, 'safety': {'max_new_positions_per_run': 2}}
    assert len(run(three, cfg)['open_pos']) == 2                        # three signals, two buys that morning


def test_idle_cash_is_parked_then_used_to_fund_a_buy():
    bil = frame(100 * 1.0002 ** np.arange(10))
    aaa = frame([100] * 10, buy={5})
    cfg = dict(CFG, idle_cash_ticker='BIL', max_positions=2)            # each position = 50%
    res = run({'AAA': aaa}, cfg=cfg, extra={'BIL': bil})
    assert res['parked'].iloc[2] > 0.95                                  # parked while no trade
    assert 'AAA' in res['open_pos']                                       # bought by selling BIL
    assert 0.45 < res['exposure'].iloc[-1] < 0.55
    assert 0.40 < res['parked'].iloc[-1] < 0.55                          # the rest stays parked
    assert res['equity'].iloc[4] > CFG['starting_capital']               # earned the fund's return


def test_never_borrows_for_a_position_bigger_than_available_cash():
    aaa = frame([100] * 10, buy={1})
    bil = frame([100] * 10)
    res = run({'AAA': aaa}, cfg=dict(CFG, idle_cash_ticker='BIL'), extra={'BIL': bil})
    assert res['open_pos'] == {}            # 100% position + 1% cash buffer doesn't fit -> skipped


# --- Research allocations (--strategy trend / momentum) ---------------------------

def price_frame(idx, closes, sma=None):
    closes = np.asarray(closes, dtype=float)
    df = pd.DataFrame({'Open': closes, 'Close': closes}, index=idx)
    if sma is not None:
        df['sma_200'] = sma
    return df


def test_trend_holds_spy_above_its_average_and_tbills_below():
    idx = pd.bdate_range('2024-01-01', periods=3)
    up   = {'SPY': price_frame(idx, [100, 100, 110], sma=105)}
    down = {'SPY': price_frame(idx, [100, 100, 100], sma=105)}
    assert trend_targets(up, idx[-1]) == {'SPY': 1.0}
    assert trend_targets(down, idx[-1]) == {'BIL': 1.0}


def test_momentum_picks_the_best_asset_only_if_it_beats_cash():
    idx = pd.bdate_range('2023-01-02', periods=300)
    growth = lambda r: 100 * (1 + r) ** np.arange(300)
    data = {t: price_frame(idx, growth(r)) for t, r in
            {'SPY': 0.0004, 'EFA': 0.0002, 'IEF': 0.0001, 'GLD': 0.0006, 'BIL': 0.00015}.items()}
    assert momentum_targets(data, idx[-1]) == {'GLD': 1.0}
    falling = {t: price_frame(idx, growth(-0.0003)) for t in ('SPY', 'EFA', 'IEF', 'GLD')}
    falling['BIL'] = data['BIL']
    assert momentum_targets(falling, idx[-1]) == {'BIL': 1.0}


def test_allocation_trades_only_after_month_end_decisions():
    idx = pd.bdate_range('2024-01-01', '2024-04-30')
    data = {t: price_frame(idx, np.full(len(idx), 100.0)) for t in ('SPY', 'BIL')}
    plan = {1: {'SPY': 1.0}, 2: {'BIL': 1.0}, 3: {'BIL': 1.0}, 4: {'BIL': 1.0}}
    res = simulate_allocation(data, idx[0], idx[-1], CFG, lambda d, day: plan[day.month])
    switch_days = [d for d, _ in res['switches']]
    # Jan 1 decision -> buy SPY Jan 2; Jan 31 keeps SPY; Feb 29 says BIL -> switch Mar 1;
    # Mar 29 keeps BIL -> no trade
    assert switch_days == [idx[1].date(), pd.Timestamp('2024-03-01').date()]
    assert (res['equity'] <= CFG['starting_capital'] + 1e-6).all()            # flat prices, no leverage
