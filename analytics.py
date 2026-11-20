import os
from alpaca.trading.requests import GetOrdersRequest
from alpaca.trading.enums import QueryOrderStatus
from datetime import datetime
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from common import BASE_DIR, CONFIG, get_client, open_trailing_stops, stop_level

STARTING_CAPITAL = float(CONFIG['starting_capital'])
IDLE             = CONFIG.get('idle_cash_ticker')


def fmt_stop(symbol, stops):
    if symbol == IDLE:
        return 'idle cash'
    stop = stop_level(stops.get(symbol))
    return f'${stop:.2f}' if stop else 'NOT SET'

def get_completed_trades(client):
    try:
        orders = client.get_orders(filter=GetOrdersRequest(
            status=QueryOrderStatus.CLOSED, limit=500
        ))
    except Exception as e:
        print(f"Could not fetch orders: {e}")
        return []

    # Idle-cash fund moves are cash management, not trades — keep them out of the stats
    filled    = [o for o in orders if str(o.status.value) == 'filled' and o.symbol != IDLE]
    by_symbol = {}
    for o in filled:
        sym = o.symbol
        if sym not in by_symbol:
            by_symbol[sym] = []
        by_symbol[sym].append({
            'side':  o.side.value,
            'qty':   float(o.filled_qty),
            'price': float(o.filled_avg_price),
            'time':  o.filled_at
        })

    trades = []
    for sym, sym_orders in by_symbol.items():
        sym_orders.sort(key=lambda x: x['time'])
        buy_stack = []
        for o in sym_orders:
            if o['side'] == 'buy':
                buy_stack.append(o)
            elif o['side'] == 'sell' and buy_stack:
                buy     = buy_stack.pop(0)
                pnl     = (o['price'] - buy['price']) * o['qty']
                pnl_pct = (o['price'] - buy['price']) / buy['price'] * 100
                hold    = (o['time'] - buy['time']).days if buy['time'] and o['time'] else 0
                trades.append({
                    'symbol':      sym,
                    'entry_date':  buy['time'].strftime('%Y-%m-%d') if buy['time'] else 'N/A',
                    'exit_date':   o['time'].strftime('%Y-%m-%d') if o['time'] else 'N/A',
                    'hold_days':   hold,
                    'entry_price': buy['price'],
                    'exit_price':  o['price'],
                    'qty':         int(o['qty']),
                    'pnl':         pnl,
                    'pnl_pct':     pnl_pct,
                    'result':      'win' if pnl > 0 else 'loss'
                })

    trades.sort(key=lambda x: x['exit_date'])
    return trades

def print_report(client, trades):
    account       = client.get_account()
    pv            = float(account.portfolio_value)
    cash          = float(account.cash)
    total_pnl     = pv - STARTING_CAPITAL
    total_pnl_pct = total_pnl / STARTING_CAPITAL * 100

    print(f"\n{'='*60}")
    print(f"  PERFORMANCE REPORT  |  {datetime.now().strftime('%B %d, %Y')}")
    print(f"{'='*60}")
    print(f"  Starting capital:    ${STARTING_CAPITAL:>12,.2f}")
    print(f"  Portfolio value:     ${pv:>12,.2f}")
    print(f"  Cash available:      ${cash:>12,.2f}")
    print(f"  Total P&L:           ${total_pnl:>+12,.2f}  ({total_pnl_pct:+.2f}%)")

    print(f"\n{'='*60}")
    print(f"  COMPLETED TRADES")
    print(f"{'='*60}")

    if not trades:
        print("  No completed trades yet — check back once a sell fires.")
    else:
        wins          = [t for t in trades if t['result'] == 'win']
        losses        = [t for t in trades if t['result'] == 'loss']
        win_rate      = len(wins) / len(trades) * 100
        avg_win       = sum(t['pnl_pct'] for t in wins) / len(wins) if wins else 0
        avg_loss      = sum(t['pnl_pct'] for t in losses) / len(losses) if losses else 0
        total_wins    = sum(t['pnl'] for t in wins)
        total_losses  = abs(sum(t['pnl'] for t in losses))
        profit_factor = total_wins / total_losses if total_losses > 0 else float('inf')
        avg_hold      = sum(t['hold_days'] for t in trades) / len(trades)
        best          = max(trades, key=lambda x: x['pnl_pct'])
        worst         = min(trades, key=lambda x: x['pnl_pct'])

        results = [1 if t['result'] == 'win' else 0 for t in trades]
        max_cw = max_cl = cw = cl = 0
        for r in results:
            if r == 1: cw += 1; cl = 0
            else:       cl += 1; cw = 0
            max_cw = max(max_cw, cw)
            max_cl = max(max_cl, cl)

        print(f"  Total trades:        {len(trades)}")
        print(f"  Win rate:            {win_rate:.1f}%  ({len(wins)}W / {len(losses)}L)")
        print(f"  Average win:         {avg_win:+.2f}%")
        print(f"  Average loss:        {avg_loss:+.2f}%")
        print(f"  Profit factor:       {profit_factor:.2f}  (>1.0 is profitable)")
        print(f"  Average hold time:   {avg_hold:.1f} days")
        print(f"  Max consec. wins:    {max_cw}")
        print(f"  Max consec. losses:  {max_cl}")
        print(f"  Best trade:          {best['symbol']} {best['pnl_pct']:+.1f}%  (${best['pnl']:+,.2f})")
        print(f"  Worst trade:         {worst['symbol']} {worst['pnl_pct']:+.1f}%  (${worst['pnl']:+,.2f})")

        print(f"\n  --- Trade history ---")
        for t in trades:
            icon = 'W' if t['result'] == 'win' else 'L'
            print(f"  [{icon}] {t['symbol']:<6}  "
                  f"{t['entry_date']} -> {t['exit_date']}  "
                  f"{t['hold_days']:>3}d  "
                  f"${t['entry_price']:.2f} -> ${t['exit_price']:.2f}  "
                  f"P&L: ${t['pnl']:>+8,.2f} ({t['pnl_pct']:+.1f}%)")

    print(f"\n{'='*60}")
    print(f"  OPEN POSITIONS")
    print(f"{'='*60}")

    positions = client.get_all_positions()
    stops     = open_trailing_stops(client)
    if not positions:
        print("  No open positions.")
    else:
        for p in positions:
            entry   = float(p.avg_entry_price)
            current = float(p.current_price)
            pnl     = float(p.unrealized_pl)
            pnl_pct = (current - entry) / entry * 100
            print(f"  {p.symbol:<6}  {int(float(p.qty))} shares  "
                  f"Entry: ${entry:.2f}  Now: ${current:.2f}  "
                  f"P&L: ${pnl:>+,.2f} ({pnl_pct:+.1f}%)  "
                  f"Trailing stop: {fmt_stop(p.symbol, stops)}")

def generate_chart(trades, positions, stops):
    fig = make_subplots(
        rows=2, cols=2,
        subplot_titles=(
            'P&L per completed trade', 'Win / loss ratio',
            'Cumulative P&L', 'Open positions'
        ),
        specs=[[{'type': 'bar'}, {'type': 'pie'}],
               [{'type': 'scatter'}, {'type': 'table'}]]
    )

    if trades:
        colors   = ['#3fb950' if t['result'] == 'win' else '#f85149' for t in trades]
        labels   = [f"{t['symbol']} {t['exit_date']}" for t in trades]
        pnl_vals = [t['pnl'] for t in trades]

        fig.add_trace(go.Bar(
            x=labels, y=pnl_vals, marker_color=colors,
            name='Trade P&L', showlegend=False
        ), row=1, col=1)

        wins   = sum(1 for t in trades if t['result'] == 'win')
        losses = len(trades) - wins
        fig.add_trace(go.Pie(
            labels=['Wins', 'Losses'],
            values=[max(wins, 0.001), max(losses, 0.001)],
            marker_colors=['#3fb950', '#f85149'],
            hole=0.4
        ), row=1, col=2)

        running    = 0
        cumulative = []
        dates      = []
        for t in trades:
            running += t['pnl']
            cumulative.append(running)
            dates.append(t['exit_date'])

        fig.add_trace(go.Scatter(
            x=dates, y=cumulative,
            mode='lines+markers',
            line=dict(color='#3fb950' if running >= 0 else '#f85149', width=2),
            fill='tozeroy',
            fillcolor='rgba(63,185,80,0.1)' if running >= 0 else 'rgba(248,81,73,0.1)',
            showlegend=False
        ), row=2, col=1)
    else:
        fig.add_annotation(text='No completed trades yet',
                           xref='x domain', yref='y domain',
                           x=0.5, y=0.5, showarrow=False,
                           font=dict(color='#8b949e', size=14),
                           row=1, col=1)

    headers = ['Symbol', 'Shares', 'Entry', 'Current', 'P&L', 'Trailing stop']
    if positions:
        rows = []
        for p in positions:
            entry   = float(p.avg_entry_price)
            current = float(p.current_price)
            pnl     = float(p.unrealized_pl)
            rows.append([
                p.symbol, int(float(p.qty)),
                f'${entry:.2f}', f'${current:.2f}',
                f'${pnl:+,.2f}', fmt_stop(p.symbol, stops)
            ])
        cell_values = list(zip(*rows))
    else:
        cell_values = [[] for _ in headers]

    fig.add_trace(go.Table(
        header=dict(values=headers, fill_color='#21262d',
                    font=dict(color='#e6edf3'), align='left'),
        cells=dict(values=cell_values,
                   fill_color='#161b22',
                   font=dict(color='#e6edf3'), align='left')
    ), row=2, col=2)

    fig.update_layout(
        title=dict(
            text=f'Performance Report — {datetime.now().strftime("%B %d, %Y")}',
            font=dict(size=18)
        ),
        height=800,
        template='plotly_dark'
    )

    path = os.path.join(BASE_DIR, 'performance.html')
    fig.write_html(path)
    print(f"\n  Chart saved -> {path} (open in your browser)")

if __name__ == '__main__':
    client    = get_client()
    trades    = get_completed_trades(client)
    positions = client.get_all_positions()
    print_report(client, trades)
    generate_chart(trades, positions, open_trailing_stops(client))