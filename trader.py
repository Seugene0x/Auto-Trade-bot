import os
import json
import csv
import logging
import logging.handlers
import requests
from datetime import datetime
from dotenv import load_dotenv
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce
from strategy import get_data, add_indicators, generate_rsi_signals, generate_sma_signals

load_dotenv()

# --- Load config ---
with open('config.json') as f:
    CONFIG = json.load(f)

TICKERS          = CONFIG['tickers']
STOP_LOSS        = CONFIG['stop_loss_pct']
MAX_POSITIONS    = CONFIG['max_positions']
RSI_OVERSOLD     = CONFIG['rsi_oversold']
RSI_OVERBOUGHT   = CONFIG['rsi_overbought']
STARTING_CAPITAL = CONFIG['starting_capital']
STOPS_FILE       = 'stops.json'
PORTFOLIO_CSV    = 'portfolio_history.csv'

# --- Log rotation: keeps 30 days, rotates at midnight ---
log = logging.getLogger()
log.setLevel(logging.INFO)
fmt = logging.Formatter('%(asctime)s | %(levelname)s | %(message)s')

file_handler = logging.handlers.TimedRotatingFileHandler(
    'trades.log', when='midnight', backupCount=30
)
file_handler.setFormatter(fmt)
stream_handler = logging.StreamHandler()
stream_handler.setFormatter(fmt)
log.addHandler(file_handler)
log.addHandler(stream_handler)

# --- Helpers ---
def load_stops():
    try:
        with open(STOPS_FILE) as f:
            return json.load(f)
    except:
        return {}

def save_stops(stops):
    with open(STOPS_FILE, 'w') as f:
        json.dump(stops, f, indent=2)

def get_client():
    return TradingClient(
        os.getenv('ALPACA_API_KEY'),
        os.getenv('ALPACA_SECRET_KEY'),
        paper=True
    )

def market_is_open(client):
    return client.get_clock().is_open

def get_signal(ticker):
    df = get_data(ticker, period='2y')
    df = add_indicators(df)
    df = generate_rsi_signals(df, rsi_oversold=RSI_OVERSOLD, rsi_overbought=RSI_OVERBOUGHT)
    df = generate_sma_signals(df)
    latest = df.iloc[-1]
    return latest['rsi_signal'], latest['sma_signal'], float(latest['Close'])

def place_order(client, ticker, side, qty):
    order = MarketOrderRequest(
        symbol=ticker,
        qty=qty,
        side=side,
        time_in_force=TimeInForce.DAY
    )
    result = client.submit_order(order)
    log.info(f"Order placed: {side.value.upper()} {qty}x {ticker} | ID: {result.id}")
    return result

def notify(title, fields, color=0x3fb950):
    webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
    if not webhook_url:
        return
    embed = {
        'embeds': [{
            'title':  title,
            'color':  color,
            'fields': [{'name': k, 'value': str(v), 'inline': True}
                       for k, v in fields.items()],
            'footer': {'text': datetime.now().strftime('%B %d, %Y at %I:%M %p')}
        }]
    }
    try:
        requests.post(webhook_url, json=embed, timeout=5)
    except:
        pass

def track_portfolio(portfolio_value, cash, num_positions):
    today      = datetime.now().strftime('%Y-%m-%d')
    total_pnl  = round(portfolio_value - STARTING_CAPITAL, 2)
    file_exists = os.path.exists(PORTFOLIO_CSV)

    # Read existing rows to avoid duplicate entries for the same day
    if file_exists:
        with open(PORTFOLIO_CSV) as f:
            rows = list(csv.DictReader(f))
        if rows and rows[-1]['date'] == today:
            log.info("Portfolio already tracked today — skipping duplicate entry")
            return

    with open(PORTFOLIO_CSV, 'a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=['date', 'portfolio_value', 'cash', 'positions', 'total_pnl'])
        if not file_exists:
            writer.writeheader()
        writer.writerow({
            'date':            today,
            'portfolio_value': round(portfolio_value, 2),
            'cash':            round(cash, 2),
            'positions':       num_positions,
            'total_pnl':       total_pnl
        })
    log.info(f"Portfolio tracked: ${portfolio_value:,.2f} | Total P&L: ${total_pnl:+,.2f}")

def send_weekly_summary(portfolio_value):
    if datetime.now().weekday() != 0:  # 0 = Monday
        return

    total_pnl     = portfolio_value - STARTING_CAPITAL
    total_pnl_pct = total_pnl / STARTING_CAPITAL * 100
    week_pnl      = 0
    week_pnl_pct  = 0
    trading_days  = 0

    try:
        with open(PORTFOLIO_CSV) as f:
            rows = list(csv.DictReader(f))
        trading_days = len(rows)
        if len(rows) >= 2:
            week_start   = float(rows[-5]['portfolio_value']) if len(rows) >= 5 else float(rows[0]['portfolio_value'])
            week_pnl     = portfolio_value - week_start
            week_pnl_pct = week_pnl / week_start * 100
    except:
        pass

    log.info("Sending weekly Discord summary")
    notify('Weekly summary', {
        'Portfolio value':   f'${portfolio_value:,.2f}',
        'Week P&L':          f'${week_pnl:+,.2f} ({week_pnl_pct:+.2f}%)',
        'Total P&L':         f'${total_pnl:+,.2f} ({total_pnl_pct:+.2f}%)',
        'Trading days logged': str(trading_days)
    }, color=0x9B59B6)

def run():
    client  = get_client()
    account = client.get_account()
    portfolio_value = float(account.portfolio_value)
    cash            = float(account.cash)
    stops           = load_stops()

    log.info("=" * 55)
    log.info(f"Portfolio: ${portfolio_value:,.2f} | Cash: ${cash:,.2f}")

    if not market_is_open(client):
        log.info("Market is closed — no action taken")
        log.info("=" * 55)
        return

    positions = {p.symbol: p for p in client.get_all_positions()}
    log.info(f"Open positions: {list(positions.keys()) or 'none'}")

    # --- Step 1: Trailing stop check ---
    for ticker, pos in positions.items():
        if ticker not in TICKERS:
            continue
        current = float(pos.current_price)
        entry   = float(pos.avg_entry_price)
        qty     = int(float(pos.qty))

        if ticker not in stops:
            stops[ticker] = {'entry': entry, 'high_water': current}
            log.info(f"{ticker}: initialized trailing stop tracking")

        stops[ticker]['high_water'] = max(stops[ticker]['high_water'], current)
        high_water = stops[ticker]['high_water']
        stop       = high_water * (1 - STOP_LOSS)
        pnl_pct    = (current - entry) / entry * 100

        log.info(f"{ticker}: {qty} shares | Entry: ${entry:.2f} | "
                 f"High: ${high_water:.2f} | Now: ${current:.2f} | "
                 f"P&L: {pnl_pct:+.1f}% | Trail stop: ${stop:.2f}")

        if current <= stop:
            log.info(f"TRAILING STOP hit on {ticker} — exiting position")
            place_order(client, ticker, OrderSide.SELL, qty)
            notify('Trailing stop triggered', {
                'Ticker':     ticker,
                'Shares':     qty,
                'Entry':      f'${entry:.2f}',
                'High water': f'${high_water:.2f}',
                'Exit':       f'${current:.2f}',
                'P&L':        f'${(current - entry) * qty:+.2f} ({pnl_pct:+.1f}%)'
            }, color=0xd29922)
            del stops[ticker]

    save_stops(stops)

    positions  = {p.symbol: p for p in client.get_all_positions()}
    open_slots = MAX_POSITIONS - len(positions)

    # --- Step 2: Check signals ---
    for ticker in TICKERS:
        rsi_sig, sma_sig, price = get_signal(ticker)
        in_position = ticker in positions
        log.info(f"{ticker} | ${price:.2f} | RSI: {rsi_sig} | "
                 f"SMA: {sma_sig} | Holding: {in_position}")

        if in_position and (sma_sig == 'sell' or rsi_sig == 'sell'):
            qty = int(float(positions[ticker].qty))
            log.info(f"SELL signal on {ticker} — exiting {qty} shares")
            place_order(client, ticker, OrderSide.SELL, qty)
            notify('Sell order placed', {
                'Ticker': ticker,
                'Shares': qty,
                'Price':  f'${price:.2f}',
                'Signal': f'RSI: {rsi_sig} | SMA: {sma_sig}'
            }, color=0xf85149)
            if ticker in stops:
                del stops[ticker]
            save_stops(stops)

        elif not in_position and (sma_sig == 'buy' or rsi_sig == 'buy') and open_slots > 0:
            allocation = portfolio_value / MAX_POSITIONS
            shares     = int(allocation // price)
            if shares > 0 and allocation <= cash:
                log.info(f"BUY signal on {ticker} — buying {shares} shares "
                         f"(${allocation:,.2f} allocation)")
                place_order(client, ticker, OrderSide.BUY, shares)
                stops[ticker] = {'entry': price, 'high_water': price}
                save_stops(stops)
                notify('Buy order placed', {
                    'Ticker':       ticker,
                    'Shares':       shares,
                    'Price':        f'${price:.2f}',
                    'Allocation':   f'${allocation:,.2f}',
                    'Trail stop @': f'${price * (1 - STOP_LOSS):.2f}',
                    'Filters':      'MACD + Volume confirmed',
                    'Signal':       f'RSI: {rsi_sig} | SMA: {sma_sig}'
                }, color=0x3fb950)
                open_slots -= 1
            else:
                log.info(f"BUY signal on {ticker} but insufficient cash — skipping")

        else:
            log.info(f"{ticker} — no action")

    # --- Step 3: Track portfolio and weekly summary ---
    track_portfolio(portfolio_value, cash, len(positions))
    send_weekly_summary(portfolio_value)

    notify('Daily scan complete', {
        'Portfolio': f'${portfolio_value:,.2f}',
        'Cash':      f'${cash:,.2f}',
        'Positions': f'{len(positions)} / {MAX_POSITIONS}',
        'P&L':       f'${portfolio_value - STARTING_CAPITAL:+,.2f}'
    }, color=0x4A90D9)

    log.info("=" * 55)

if __name__ == '__main__':
    try:
        run()
    except Exception as e:
        log.error(f"Bot crashed: {e}")
        notify('Bot crashed', {
            'Error':  str(e)[:200],
            'Time':   datetime.now().strftime('%I:%M %p'),
            'Action': 'Check trades.log for details'
        }, color=0xf85149)
        raise