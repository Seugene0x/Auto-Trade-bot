import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
from strategy import get_data, add_indicators, generate_rsi_signals, generate_sma_signals

def backtest(ticker='AAPL', period='5y', initial_capital=10000.0, stop_loss_pct=0.07):
    print(f"\nRunning backtest for {ticker}...")
    df = get_data(ticker, period)
    df = add_indicators(df)
    df = generate_rsi_signals(df, rsi_oversold=35, rsi_overbought=70)
    df = generate_sma_signals(df)

    cash        = initial_capital
    shares      = 0
    in_position = False
    entry_price = 0.0
    stop_price  = 0.0
    trades      = []
    portfolio_values = []

    for date, row in df.iterrows():
        price      = float(row['Close'])
        sma_signal = row['sma_signal']
        rsi_signal = row['rsi_signal']

        # Priority 1: stop-loss — checked before anything else
        if in_position and price <= stop_price:
            profit     = (price - entry_price) * shares
            profit_pct = (price - entry_price) / entry_price * 100
            cash      += shares * price
            trades.append({'action': 'STOP', 'date': date, 'price': price,
                           'shares': shares, 'profit': profit, 'profit_pct': profit_pct})
            in_position = False
            shares      = 0

        # Priority 2: sell — death cross OR RSI overbought
        elif in_position and (sma_signal == 'sell' or rsi_signal == 'sell'):
            profit     = (price - entry_price) * shares
            profit_pct = (price - entry_price) / entry_price * 100
            cash      += shares * price
            trades.append({'action': 'SELL', 'date': date, 'price': price,
                           'shares': shares, 'profit': profit, 'profit_pct': profit_pct})
            in_position = False
            shares      = 0

        # Priority 3: buy — golden cross OR RSI oversold in uptrend
        elif not in_position and (sma_signal == 'buy' or rsi_signal == 'buy'):
            shares = int(cash // price)
            if shares > 0:
                entry_price = price
                stop_price  = price * (1 - stop_loss_pct)
                cash       -= shares * price
                in_position = True
                trades.append({'action': 'BUY', 'date': date, 'price': price,
                               'shares': shares, 'stop_price': stop_price})

        portfolio_values.append(cash + shares * price)

    final_value  = cash + shares * float(df['Close'].iloc[-1])
    strat_return = (final_value - initial_capital) / initial_capital * 100
    first_price  = float(df['Close'].iloc[0])
    last_price   = float(df['Close'].iloc[-1])
    bh_values    = [initial_capital * (float(p) / first_price) for p in df['Close']]
    bh_return    = (last_price - first_price) / first_price * 100

    pv       = pd.Series(portfolio_values, index=df.index)
    max_dd   = ((pv - pv.cummax()) / pv.cummax() * 100).min()
    exits    = [t for t in trades if t['action'] in ['SELL', 'STOP']]
    stops    = [t for t in trades if t['action'] == 'STOP']
    wins     = sum(1 for t in exits if t['profit'] > 0)
    win_rate = (wins / len(exits) * 100) if exits else 0

    print(f"\n{'='*55}")
    print(f"  BACKTEST: {ticker} | Combined RSI + SMA | {period}")
    print(f"{'='*55}")
    print(f"  Starting capital:    ${initial_capital:>10,.2f}")
    print(f"  Final value:         ${final_value:>10,.2f}")
    print(f"  Strategy return:     {strat_return:>+9.2f}%")
    print(f"  Buy & hold return:   {bh_return:>+9.2f}%")
    print(f"  Max drawdown:        {max_dd:>9.2f}%")
    print(f"  Total exits:         {len(exits)}")
    print(f"  Stop-losses hit:     {len(stops)}")
    print(f"  Win rate:            {win_rate:>9.1f}%")
    print(f"\n  --- Trade log ---")
    for t in trades:
        if t['action'] == 'BUY':
            print(f"  BUY   {t['date'].date()}  ${t['price']:.2f}  "
                  f"x{t['shares']} shares  (stop @ ${t['stop_price']:.2f})")
        elif t['action'] == 'SELL':
            print(f"  SELL  {t['date'].date()}  ${t['price']:.2f}  "
                  f"x{t['shares']} shares  P&L: ${t['profit']:+.2f} ({t['profit_pct']:+.1f}%)")
        else:
            print(f"  STOP  {t['date'].date()}  ${t['price']:.2f}  "
                  f"x{t['shares']} shares  P&L: ${t['profit']:+.2f} ({t['profit_pct']:+.1f}%) ← stop-loss")

    if in_position:
        unrealized = (last_price - entry_price) * shares
        print(f"\n  [Still holding {shares} shares — unrealized P&L: ${unrealized:+.2f}]")

    generate_chart(ticker, period, df, portfolio_values, bh_values, trades)

def generate_chart(ticker, period, df, portfolio_values, bh_values, trades):
    fig = make_subplots(
        rows=3, cols=1,
        shared_xaxes=True,
        subplot_titles=(f'{ticker} price + signals', 'Strategy vs buy & hold', 'RSI'),
        row_heights=[0.5, 0.3, 0.2],
        vertical_spacing=0.06
    )

    # Row 1: Price + moving averages
    fig.add_trace(go.Scatter(x=df.index, y=df['Close'], name='Price',
                             line=dict(color='#4A90D9', width=1.5)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['sma_50'], name='SMA 50',
                             line=dict(color='#F39C12', dash='dash', width=1)), row=1, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=df['sma_200'], name='SMA 200',
                             line=dict(color='#E74C3C', dash='dash', width=1)), row=1, col=1)

    buys  = [t for t in trades if t['action'] == 'BUY']
    sells = [t for t in trades if t['action'] == 'SELL']
    stops = [t for t in trades if t['action'] == 'STOP']

    if buys:
        fig.add_trace(go.Scatter(x=[t['date'] for t in buys], y=[t['price'] for t in buys],
                                 mode='markers', name='Buy',
                                 marker=dict(symbol='triangle-up', size=14, color='#2ECC71')),
                      row=1, col=1)
    if sells:
        fig.add_trace(go.Scatter(x=[t['date'] for t in sells], y=[t['price'] for t in sells],
                                 mode='markers', name='Sell',
                                 marker=dict(symbol='triangle-down', size=14, color='#E74C3C')),
                      row=1, col=1)
    if stops:
        fig.add_trace(go.Scatter(x=[t['date'] for t in stops], y=[t['price'] for t in stops],
                                 mode='markers', name='Stop-loss',
                                 marker=dict(symbol='x', size=14, color='#E67E22')),
                      row=1, col=1)

    # Row 2: Portfolio vs buy & hold
    fig.add_trace(go.Scatter(x=df.index, y=portfolio_values, name='Strategy',
                             line=dict(color='#2ECC71', width=2)), row=2, col=1)
    fig.add_trace(go.Scatter(x=df.index, y=bh_values, name='Buy & hold',
                             line=dict(color='#95A5A6', width=1.5, dash='dash')), row=2, col=1)

    # Row 3: RSI + threshold lines
    x_range = [df.index[0], df.index[-1]]
    fig.add_trace(go.Scatter(x=df.index, y=df['rsi'], name='RSI',
                             line=dict(color='#9B59B6', width=1.5)), row=3, col=1)
    fig.add_trace(go.Scatter(x=x_range, y=[70, 70], mode='lines', showlegend=False,
                             line=dict(color='#E74C3C', dash='dash', width=1),
                             hoverinfo='none'), row=3, col=1)
    fig.add_trace(go.Scatter(x=x_range, y=[35, 35], mode='lines', showlegend=False,
                             line=dict(color='#2ECC71', dash='dash', width=1),
                             hoverinfo='none'), row=3, col=1)

    fig.update_layout(
        title=dict(text=f'{ticker} — Combined RSI + SMA backtest ({period})', font=dict(size=18)),
        height=850,
        hovermode='x unified',
        template='plotly_dark',
        legend=dict(orientation='h', yanchor='bottom', y=1.02, xanchor='right', x=1)
    )

    filename = f'{ticker}_backtest.html'
    fig.write_html(filename)
    print(f"\n  Chart saved → {filename} (open in your browser)")

if __name__ == '__main__':
    for ticker in ['AAPL', 'AVGO', 'ASML', 'GS', 'BLK', 'COST', 'IWM', 'XLK', 'SOXX']:
        backtest(ticker, '5y', 10000.0, stop_loss_pct=0.07)