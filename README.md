# Trading Bot

An automated stock trading bot built in Python using the Alpaca Markets API. The bot scans a watchlist of stocks daily, generates buy and sell signals using a combined RSI, SMA crossover, MACD, and volume strategy, manages trailing stop-losses, and sends real-time Discord notifications. Includes a web dashboard, backtesting engine, and performance analytics.

---

## Features

- **Automated trading** — runs daily at 9:35 AM ET via cron, placing real paper trades through Alpaca
- **Combined strategy** — RSI oversold/overbought + SMA golden/death cross + MACD confirmation + volume filter
- **Trailing stop-loss** — dynamically moves the stop-loss upward as positions gain, locking in profit
- **Web dashboard** — live browser UI showing portfolio value, open positions, signals, and trade log
- **Backtesting engine** — test any strategy against 5 years of historical data with interactive Plotly charts
- **Performance analytics** — win rate, Sharpe ratio, profit factor, max drawdown, cumulative P&L chart
- **Discord notifications** — real-time alerts for buys, sells, stop-losses, daily scans, weekly summaries, and crashes
- **Portfolio tracking** — daily portfolio value saved to CSV for long-term growth analysis
- **Log rotation** — automatic 30-day rolling log with archiving
- **Config-driven** — all parameters controlled from `config.json`, no code changes needed

---

## Strategy

The bot uses a multi-confirmation approach to filter out weak signals and only enter high-conviction trades.

**Buy signal — all four conditions must be true:**
- RSI below the oversold threshold (default: 35)
- Price above the 200-day SMA (uptrend filter)
- MACD line above the signal line (bullish momentum)
- Volume above the 20-day average (conviction filter)

**Sell signal — either condition triggers an exit:**
- RSI above the overbought threshold (default: 70) AND MACD turning bearish
- SMA 50 crosses below SMA 200 (death cross)

**Trailing stop-loss:**
- Initialized at 7% below entry price
- Tracks the highest price reached (high water mark)
- Stop moves up automatically as the position gains
- Exits immediately if price drops 7% below the high water mark

---

## Backtesting Results

Strategy tested against 5 years of historical data with a $10,000 starting capital and 7% stop-loss.

| Ticker | Strategy Return | Buy & Hold | Win Rate | Stop-losses | Max Drawdown |
|--------|----------------|------------|----------|-------------|--------------|
| NVDA   | +158%          | +949%      | 100%     | 0           | -20.85%      |
| MSFT   | +44%           | +44%       | 71.4%    | 1           | -9.82%       |
| SOXX   | +103%          | +333%      | 75%      | 1           | -12.53%      |
| IWM    | +41%           | +38%       | 71.4%    | 2           | -18.26%      |
| QQQ    | +61%           | +110%      | 85.7%    | 1           | -14.31%      |
| SPY    | +37%           | +84%       | 85.7%    | 1           | -12.69%      |
| V      | +43%           | +45%       | 83.3%    | 0           | -11.86%      |
| AMD    | +122%          | +507%      | 85.7%    | 1           | -14.03%      |

Stocks added to watchlist only after passing three criteria: win rate above 60%, fewer than 2 stop-losses hit, and max drawdown under 25%.

---

## Watchlist

```
MSFT, NVDA, META, GOOGL, AMD, V, SPY, QQQ, IWM, XLK, SOXX
```

All tickers are individually backtested before being added. Tickers that failed (TSLA, AMZN, ORCL, LLY, BLK) are excluded.

---

## Project Structure

```
trading-bot/
├── trader.py              # Main bot — runs daily, places orders, manages stops
├── strategy.py            # Signal generation — RSI, SMA, MACD, volume indicators
├── backtest.py            # Backtesting engine with Plotly chart output
├── dashboard.py           # Flask web dashboard
├── analytics.py           # Performance report and analytics charts
├── config.json            # All configurable parameters
├── test_connection.py     # Verify Alpaca API and yfinance connection
├── .env                   # API keys (never committed)
└── .gitignore
```

---

## Setup

### Requirements

- Python 3.9+
- macOS, Linux, or Windows
- Free [Alpaca Markets](https://alpaca.markets) paper trading account

### Installation

```bash
# Clone the repository
git clone https://github.com/Seugene0x/trading-bot.git
cd trading-bot

# Create and activate virtual environment
python3 -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# Install dependencies
pip install alpaca-py yfinance pandas numpy ta python-dotenv flask plotly requests
```

### Configuration

Create a `.env` file in the root folder:

```
ALPACA_API_KEY=your_api_key_here
ALPACA_SECRET_KEY=your_secret_key_here
DISCORD_WEBHOOK_URL=your_webhook_url_here  # optional
```

Edit `config.json` to customize the strategy:

```json
{
  "tickers": ["MSFT", "NVDA", "META", "GOOGL", "AMD", "V", "SPY", "QQQ", "IWM", "XLK", "SOXX"],
  "stop_loss_pct": 0.07,
  "max_positions": 11,
  "rsi_oversold": 35,
  "rsi_overbought": 70,
  "starting_capital": 100000
}
```

### Test the connection

```bash
python3 test_connection.py
```

Expected output: your paper account balance and 5 days of AAPL price data.

---

## Usage

### Run the bot manually

```bash
python3 trader.py
```

### Automate with cron (macOS/Linux)

```bash
crontab -e
```

Add this line to run every weekday at 9:35 AM ET:

```
35 9 * * 1-5 /path/to/venv/bin/python3 /path/to/trading-bot/trader.py >> /path/to/trading-bot/trades.log 2>&1
```

### Launch the dashboard

```bash
python3 dashboard.py
```

Opens automatically at `http://localhost:5001`

### Run a backtest

```bash
python3 backtest.py
```

Generates interactive HTML charts for each ticker in the watchlist.

### View performance analytics

```bash
python3 analytics.py
```

Prints a full performance report to the terminal and generates `performance.html`.

---

## Dashboard

The web dashboard shows:

- Portfolio value, cash, and total P&L
- Open positions with live P&L, entry price, and trailing stop price
- Signal status for all 11 tickers (RSI value, RSI signal, SMA signal)
- Color-coded trade log (green = buy, red = sell, orange = stop-loss)
- Run Bot Now button to trigger the strategy manually

---

## Discord Notifications

When a Discord webhook URL is configured, the bot sends:

- **Green embed** — buy order placed with ticker, shares, price, allocation, and stop
- **Red embed** — sell order placed with ticker, shares, price, and signal
- **Orange embed** — trailing stop triggered with entry, high water mark, exit, and P&L
- **Blue embed** — daily scan complete with portfolio value, cash, positions, and P&L
- **Purple embed** — weekly summary every Monday with week P&L and total P&L
- **Red embed** — crash alert if the bot errors, with the error message

---

## Disclaimer

This project is for educational purposes only. It is not financial advice. Paper trading results do not guarantee future performance with real money. Always do your own research before trading with real capital.

---

## Built With

- [Alpaca Markets API](https://alpaca.markets) — brokerage and order execution
- [yfinance](https://github.com/ranaroussi/yfinance) — historical market data
- [ta](https://github.com/bukosabino/ta) — technical analysis indicators
- [Plotly](https://plotly.com/python/) — interactive charts
- [Flask](https://flask.palletsprojects.com/) — web dashboard
- [pandas](https://pandas.pydata.org/) — data manipulation
