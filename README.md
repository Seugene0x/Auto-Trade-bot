# Trading Bot

[![tests](https://github.com/Seugene0x/Auto-Trade-bot/actions/workflows/tests.yml/badge.svg)](https://github.com/Seugene0x/Auto-Trade-bot/actions/workflows/tests.yml)

An automated stock trading bot built in Python using the Alpaca Markets API. The bot scans a watchlist of stocks daily, generates buy and sell signals using a combined RSI, SMA crossover, MACD, and volume strategy, protects every position with a trailing stop held at the broker, and sends real-time Discord notifications. Includes a web dashboard, a portfolio backtesting engine, and performance analytics, and runs on a laptop or on an always-on server with Docker.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/dashboard-dark.png">
    <img src="docs/dashboard-light.png" width="900" alt="The dashboard: portfolio value, return against SPY, drawdown against its auto-halt limit, where the money is, and the safety and schedule checks">
  </picture>
</p>

---

## Features

- **Automated trading** — runs every weekday at 10:00 AM via launchd (catches up automatically if the Mac was asleep), placing paper trades through Alpaca
- **Combined strategy** — RSI dip-buy + SMA golden/death cross + MACD momentum + volume filter
- **Broker-side trailing stop** — a 7% trailing stop order sits at Alpaca for every position, so it's enforced intraday even when the laptop is off
- **No look-ahead** — signals are computed only on completed daily bars, never on today's half-formed bar
- **Broker-grade data** — live signals use Alpaca's consolidated (SIP) daily bars and real-time prices, cross-checked against Yahoo Finance before every buy
- **Earnings filter** — no new positions in the days before a company reports earnings
- **Concentration limit** — caps how many overlapping tech positions can be open at once
- **Idle cash put to work** — money not in a trade is parked in a Treasury-bill ETF (BIL) and sold automatically to fund new buys
- **Optional volatility-based risk** — ATR-sized stops and positions (`risk_model: "atr"`)
- **Web dashboard** — live browser UI showing portfolio value, open positions with live stop levels, signals, and trade log
- **Portfolio backtest** — simulates the exact live rules across the whole watchlist, benchmarked against SPY
- **Performance analytics** — win rate, profit factor, max drawdown, cumulative P&L chart
- **Discord notifications** — buys, sells, trailing-stop exits, daily scans, weekly summaries, and crashes
- **Safety rails** — paper/live account lock, halt switch, loss circuit breaker, price and stale-data checks, order caps, missed-run alerts, and a dead man's switch that alerts you when a run never happens
- **Dry-run mode** — see what the bot would do without placing orders
- **Runs on a server** — Docker image and compose file with a built-in weekday scheduler, so the bot doesn't depend on a laptop being awake
- **Risky crypto bot** — a separate bot trading $10,000 of paper money in crypto around the clock, on its own paper account with its own safety limits
- **15-minute Bitcoin prediction** — predicts whether BTC ends each 15-minute window up or down, scores every call against what happened, and paper-bets the confident ones
- **Config-driven** — all parameters controlled from `config.json`

---

## Strategy

All rules live in `strategy.py` (`compute_signals`), which the live bot, the backtest, and the dashboard all share — so the backtest tests exactly what runs live.

Signals are calculated on the **last completed daily bar** (yesterday's close) and acted on at the 10:00 AM run (half an hour after the open, once spreads have narrowed).

**Data:** the live bot reads split- and dividend-adjusted daily bars from Alpaca's consolidated SIP feed (free plan) and prices orders off Alpaca's real-time IEX quotes. SIP rather than IEX for the bars because IEX is a single exchange carrying ~2–3% of volume, which would break the volume filter. Before any buy, the price must agree with Yahoo Finance within 5%. The backtester uses Yahoo Finance history, since Alpaca's SIP data only goes back to 2016.

**Buy signal — either rule:**
- **RSI dip-buy** — all four must be true:
  - RSI was below the oversold threshold (default 35) at some point in the last 5 days
  - MACD histogram is rising (momentum turning up)
  - Volume above its 20-day average
  - Price above the 200-day SMA (uptrend filter)
- **Golden cross** — SMA 50 crossed above SMA 200 on above-average volume within the last 5 days (and is still above)

**Sell signal — either rule:**
- RSI above the overbought threshold (default 70) AND MACD below its signal line
- Death cross — SMA 50 crossed below SMA 200 within the last 5 days (and is still below)

The 5-day window (`signal_lookback_days`) means a missed run or two doesn't lose a one-day event. It was 3 days until Nov 2026; 5 days added about 2 trades a year and matched or beat 3 days on return in each 5-year test period, with similar drawdowns. A buy is never placed while a sell signal is active.

**Earnings filter:** a buy signal is skipped if the company reports earnings within the next 5 trading days (`earnings_blackout_days`; `0` turns it off). An earnings gap jumps straight past a trailing stop, and a brand-new position has no profit cushion to absorb it. Dates come from Yahoo Finance. Funds have no earnings and are never blocked, and if the date can't be fetched the buy goes ahead with a warning in the log. This is the one live rule the backtest doesn't model: Yahoo's historical earnings dates need an extra scraping dependency, and only 6 of the 11 watchlist tickers are individual stocks.

**Trailing stop-loss:**
- Placed at Alpaca as a `trailing_stop` order (7% trail) immediately after every buy fill
- Alpaca tracks the high-water mark and executes the stop intraday
- Each run checks that every position has a stop and re-creates any that are missing
- Stop exits are reported to Discord on the next run

**Position sizing and limits:**
- `risk_model: "fixed"` (default): each buy is `portfolio value / max_positions` with a 7% trailing stop
- `risk_model: "atr"`: the stop trails 3× ATR (the stock's average daily range) below the high, and each position is sized so hitting the stop loses 0.5% of the portfolio (max 15% per position). Volatile names get smaller positions and wider stops
- Sells execute before buys on each run; no margin is ever used
- At most 4 positions at a time from the overlapping US tech group (MSFT, NVDA, META, GOOGL, AMD, QQQ, XLK, SOXX) — configurable via `position_groups`

**Idle cash:**
- Cash not in a trade is parked in `idle_cash_ticker` (default BIL, a Treasury-bill ETF) so it earns interest instead of 0%
- When a buy signal needs money, the bot sells just enough of the idle fund first; leftover cash is swept back in at the end of each run
- 1% of the portfolio is kept as cash so market orders never come up short
- Set `idle_cash_ticker` to `null` to keep cash idle, or to an S&P 500 fund such as `IVV` to stay in the market between trades (much higher returns *and* drawdowns — see below). Don't use a ticker that's also in `tickers` (e.g. SPY)

---

## Backtest Results

Portfolio backtests with $100,000 starting capital, 0.05% slippage per fill, and the same rules and order of operations as the live bot. Each setup was tested on **three separate 5-year periods** and **two ticker lists**: the watchlist, and the 11 S&P sector ETFs (a list picked without hindsight).

Annual return (CAGR) / worst drawdown:

| Setup | 2011–15 | 2016–20 | 2021–26 |
|---|---|---|---|
| Watchlist, idle cash in **BIL** (default) | +2.4% / -4.5% | +3.1% / -10.2% | +8.1% / -5.5% |
| Watchlist, idle cash in IVV | +12.8% / -18.3% | +15.9% / -34.0% | +15.5% / -25.2% |
| Watchlist, cash left idle (old behaviour) | +2.2% / -5.2% | +2.0% / -9.9% | +5.2% / -8.3% |
| Sector ETFs, idle cash in BIL | +3.1% / -4.6% | +2.0% / -8.0% | +6.6% / -5.2% |
| Sector ETFs, idle cash in IVV | +12.5% / -17.4% | +15.1% / -30.8% | +13.7% / -21.5% |
| **SPY buy & hold** | +12.2% / -18.6% | +15.5% / -33.7% | +13.4% / -24.5% |

The default row uses the current 5-day dip window. The other rows were run with the earlier 3-day window, under which the default setup scored +2.0% / -5.3%, +2.6% / -9.8% and +7.6% / -5.5%.

**What the tests show:**
- **The signals don't beat the market on their own.** On the unbiased sector ETFs, the IVV version tracks SPY to within about ±0.5% a year. The watchlist does slightly better, but it was assembled knowing that NVDA and AMD went on to soar, so part of that is hindsight.
- **BIL keeps the low-risk profile and adds interest.** Drawdowns stay around 10% or less. It helps most when interest rates are high (2021–26) and adds nothing when rates are near zero (2011–15).
- **ATR stops (`risk_model: "atr"`) lowered returns in all 18 comparisons** against the fixed 7% stop, while usually shrinking drawdowns. It's available but off by default.

Reproduce or extend these with:

```bash
python3 backtest.py --start 2016-01-01 --end 2020-12-31
python3 backtest.py --universe sectors                 # no-hindsight ticker list
python3 backtest.py --idle IVV --risk-model atr        # compare setups
```

### Research strategies

Two well-known, published allocation rules were tested with standard settings (no tuning), rebalanced monthly, for comparison with the bot (`--strategy trend|momentum`; the live bot does not trade them):

- **Trend filter:** hold SPY while it closes above its 200-day average, otherwise T-bills (BIL)
- **Asset-class momentum:** hold whichever of US stocks (SPY), international stocks (EFA), bonds (IEF) or gold (GLD) returned the most over 12 months, unless it lagged T-bills

Annual return (CAGR) / worst drawdown:

| Setup | 2011–15 | 2016–20 | 2021–26 | 2011–26 |
|---|---|---|---|---|
| Current bot, watchlist + BIL | +2.4% / -4.5% | +3.1% / -10.2% | +8.1% / -5.5% | +4.6% / -10.3% |
| Bot with the 3-day window, sector ETFs + BIL | +3.1% / -4.6% | +2.0% / -8.0% | +6.6% / -5.2% | +4.1% / -8.0% |
| Trend filter | +9.0% / -17.3% | +9.0% / -22.5% | +6.8% / -25.1% | +8.0% / -25.1% |
| Asset-class momentum | +5.1% / -21.5% | +1.8% / -22.2% | +9.4% / -29.7% | +5.7% / -29.7% |
| **SPY buy & hold** | +12.2% / -18.6% | +15.5% / -33.7% | +12.7% / -24.5% | +13.2% / -33.7% |

Neither research strategy beat holding SPY. The trend filter earned about two-thirds of SPY's return and softened the 2020 crash (-22% vs -34%), but whipsawed in 2022 and fell as far as SPY did. Momentum was worse on both return and risk. The bot's own setup keeps the smallest drawdowns and the best risk-adjusted return (Sharpe 0.9–1.0 over 2011–26 vs SPY's 0.8), at a much lower return. None of these justified changing what the live bot trades.

---

## Watchlist

```
MSFT, NVDA, META, GOOGL, AMD, V, SPY, QQQ, IWM, XLK, SOXX
```

Note that this list is heavily weighted toward US large-cap tech — QQQ, XLK and SOXX all hold NVDA, MSFT and AMD. The `us_tech` position cap limits how much of that overlap the bot can hold at once; adding less-correlated tickers (other sectors, bonds, commodities) would diversify further.

---

## Safety Rails

All in `safety.py`, configured under `"safety"` in `config.json`. "Halted" always means **no new buys** — trailing stops and sell signals keep working, so a halt never leaves positions unprotected.

| Rail | What it does | Setting |
|---|---|---|
| Account lock | Refuses to run if the Alpaca account doesn't match `trading_mode` (paper accounts start with `PA`) or is blocked | `trading_mode` |
| Live-trading guard | Live mode needs separate `ALPACA_LIVE_API_KEY` / `ALPACA_LIVE_SECRET_KEY` **and** `CONFIRM_LIVE_TRADING=yes` in `.env` | — |
| Halt switch | `python3 trader.py --halt "reason"` stops new buys until `--resume` | — |
| Daily loss breaker | Auto-halts if the portfolio fell more than this since the last run | `max_daily_loss_pct` (3) |
| Drawdown breaker | Auto-halts if the portfolio is this far below its peak (peak resets on `--resume`) | `max_drawdown_pct` (15) |
| Price cross-check | Skips a buy if Alpaca's price differs from Yahoo Finance's; no buys at all if Yahoo can't be reached | `max_price_deviation_pct` (5) |
| Stale-data check | Skips a ticker if its latest bar isn't from the last completed trading session | — |
| Order caps | Limits new positions per run, and rejects any single order above a share of the portfolio | `max_new_positions_per_run` (4), `max_order_pct` (20) |
| Margin check | Halts if account cash ever goes negative (the bot is designed never to borrow) | — |
| Missed-run alert | Discord alert listing trading days the bot didn't run (sent on the next run) | — |
| Dead man's switch | Pings a monitor such as [healthchecks.io](https://healthchecks.io) at the start and end of every run, which alerts you if a run never happens, hangs, or crashes. The bot can't report its own absence | `HEALTHCHECK_URL` in `.env` |
| Run lock | Only one `trader.py` can trade at a time (e.g. scheduled run + dashboard button) | — |

```bash
python3 trader.py --status            # mode, halt state, loss-limit headroom
python3 trader.py --halt "on vacation"
python3 trader.py --resume
```

The default loss limits suit the BIL setup (historical worst drawdown under 10%). With `idle_cash_ticker: "IVV"` the bot moves with the market, so raise them or they'll trip in ordinary selloffs.

---

## Crypto Bot (risky, paper only)

A second, separate bot that trades crypto around the clock with **$10,000 of paper money** and deliberately more risk per trade than the stock bot. It runs on **its own Alpaca paper account**, so it can never touch the stock bot's money, positions or safety limits. It refuses to run with the stock bot's keys, on the stock bot's account, or on a live account; there is no live mode. If its account holds more than $10,000, it treats the rest as untouchable and trades only its slice.

| | Stock bot | Crypto bot |
|---|---|---|
| Money | the whole $100k paper account | $10,000 on its own paper account |
| Runs | weekdays at 10:00 | every 30 minutes (:05 and :35), 24/7 |
| Risk per trade | equal-weight positions, 7% trailing stop | 2% of the budget lost if the stop is hit |
| Largest position | 1/11 of the account | 35% of the budget |
| Auto-halt | −3% in a day, −15% from peak | −10% in 24 hours, −30% from peak |

**Strategy** (`crypto_strategy.py`, shared by the live bot and its backtest): buy a coin when its hourly close breaks above its highest price of the last **20 days** while it's in an uptrend (price above its ~50-day average, and the 20-day average above that). The stop trails **16 × the hourly ATR**, about three days of typical movement, below the highest close; the bot also exits on a close below the 10-day low. Crypto has no trailing-stop order type at Alpaca, so the stop is a **stop-limit order held at Alpaca** that the bot ratchets up every run; if a fast drop skips past its limit, the next run sells at market. It runs every 30 minutes, but the signals come from completed hourly bars, so each bar's buy decisions are made once: the :35 run re-checks stops and prices, and won't buy back a coin that was stopped out since the :05 run. Up to 4 coins, 2 new buys per hour, 6 per day, total risk across all open stops capped at 8%, and every buy needs Alpaca's price to agree with Coinbase's within 3%. Watchlist: BTC, ETH, SOL, XRP, DOGE, AVAX, LINK, LTC.

**New coins:** every run checks Alpaca's coin list and sends a Discord alert the first time a coin appears. The bot never trades a new coin on its own: backtest it, then add it to `symbols` in `crypto_config.json`. Alpaca's other memecoins (BONK, PEPE, SHIB, TRUMP, WIF) were backtested in Nov 2026 over 1 and 2.7 years. Each one lowered the bot's return, and holding them lost 39–98%, so none were added. The Crypto page still shows them in a **watch-only** list (`watch_only` in `crypto_config.json`), next to the newest coins on [DexScreener](https://dexscreener.com) that have at least $50K of liquidity and are under a week old. Nothing on either list is ever traded.

**Backtest** on Alpaca's hourly data, $10,000, fees 0.25% plus 0.05% slippage per side (total return / worst drop):

| | 2021 | 2022 | 2023 | 2024 | 2025–26 | 2021–26 |
|---|---|---|---|---|---|---|
| **Crypto bot** | +58% / −17% | −14% / −16% | +8% / −21% | −8% / −30% | −6% / −21% | **+26% / −34%** |
| BTC buy and hold | −0% / −55% | −65% / −67% | +156% / −22% | +120% / −32% | −37% / −56% | +29% / −77% |
| All 8 coins, buy and hold | +231% / −70% | −72% / −76% | +116% / −44% | +195% / −45% | −60% / −71% | +50% / −87% |

What that means:
- It roughly matched holding BTC over five and a half years with **less than half the worst drop**, mainly by sitting out most of 2022's crash. But it **badly lagged the 2023–24 bull market**. "Risky" here means concentrated bets on volatile coins, not a promise of higher returns.
- The first version (2-day breakouts with tight hourly stops) **lost 99%**: hourly breakouts are close to a coin flip, and 0.6% per round trip in costs ate it. Widening the stop fixed it, and results improved steadily from 3 to 16 ATR. 16 was the best of six settings tried on this same data, so expect live results to be somewhat worse than the table.
- Alpaca's history starts in 2021 (XRP only from 2024, AVAX from late 2021).

```bash
python crypto_bot.py --dry-run             # what it would do right now: no orders, no files, no alerts
python crypto_bot.py --backtest --days 730 # replay the rules on the last two years
python crypto_bot.py --status              # slice value, drawdown, positions, halt state
python crypto_bot.py --halt "reason"       # stop new buys (stops and exits keep working); --resume to clear
./install_crypto_schedule.sh               # run it every 30 minutes on the Mac (plus the 15-minute predictor)
```

### 15-minute Bitcoin prediction

`btc_predict.py` answers the question behind the **"BTC Up or Down – 15 minutes"** prediction markets (Polymarket, Kalshi, Robinhood): will Bitcoin end this 15-minute window higher than it started? At the start of every window it retrains a small logistic-regression model on the last 90 days of Coinbase 15-minute candles and predicts the chance of "up". Coinbase feeds the index these markets settle on, while Alpaca's own BTC trades are too thin for 15-minute candles. The inputs are recent returns over 15 minutes to a day (scaled by volatility), RSI, distance from the 20-candle average, position in the 4-hour range, and time of day. **It never trades.** Every call is saved and scored when its window closes, and each confident call (55%+ either way) gets a pretend bet of up to $10 from a $1,000 paper bankroll (`bankroll_usd`, `bet_usd` in `crypto_config.json`). The bet buys whole contracts in Kalshi's matching 15-minute market (`KXBTC15M`) at its live asking price, pays Kalshi's taker fee (0.07 × contracts × price × (1 − price), rounded up to the cent), and is settled by Kalshi's official result, so the P&L is what the same bet would have made on Kalshi. It only bets when the model's probability is higher than that price plus the fee, so by the model's own odds every bet is worth more than it costs; a 56% call skips a market charging 56¢. Kalshi's market data is public, so no account or key is needed. A call made more than 2 minutes into its window gets no bet, since by then the market has seen part of the move and the model hasn't. If Kalshi can't be reached, the call is still recorded but gets no bet.

Walk-forward test over the last 180 days: 17,368 windows, retrained each day on only the 90 days before it.

| | Result |
|---|---|
| BTC closed up | 49.0% of windows |
| Model right | **52.1%** (coin flip 50.0%, always guessing "down" 51.0%; ±0.7 points is noise) |
| When ≥55% confident (20% of windows) | 54.6% right |
| Calibration | windows it rated least likely to rise rose 45.8% of the time; most likely, 55.3% |
| Brier score | 0.2495 (coin flip 0.2500) |

That is a small but real-looking edge, and nowhere near enough to trade spot BTC: a typical 15-minute move is smaller than the ~0.5% round trip in fees. On prediction markets the contracts are priced by other traders and carry fees and spreads, so the edge against a flat 50¢ shown in the backtest would shrink or disappear. Treat it as a scored forecast.

```bash
python btc_predict.py                       # predict the window that just opened, score finished ones
python btc_predict.py --status              # the last calls and running accuracy (24 h, 7 days, all time)
python btc_predict.py --backtest --days 180 # the walk-forward test above
```

### Setting up the crypto bot

1. In Alpaca's dashboard, add a **second paper account** from the account menu with a $10,000 balance, and generate its API keys.
2. Add them to `.env` (the stock bot's keys stay as they are):
   ```
   CRYPTO_ALPACA_API_KEY=...
   CRYPTO_ALPACA_SECRET_KEY=...
   CRYPTO_DISCORD_WEBHOOK_URL=...   # optional; falls back to DISCORD_WEBHOOK_URL
   CRYPTO_HEALTHCHECK_URL=...       # optional; cron "5,35 * * * *", UTC, 30-minute grace
   ```
3. `python crypto_bot.py --dry-run`, then `./install_crypto_schedule.sh`, or on a server `docker compose up -d`, which includes the `crypto` and `btc15m` services. Until the keys exist, a dry run borrows the stock bot's paper keys read-only, so you can try it first.

Its files live in `crypto_data/` (state, value history, log, predictions), separate from the stock bot's. While the Mac sleeps, the stop-limit orders at Alpaca keep protecting open positions.

**Ideas taken from [day-trader-skill](https://github.com/Jakeschincariol/day-trader-skill):** sizing each trade from its stop distance, capping the total risk across open stops (refusing a trade rather than shrinking it), and per-day trade caps. That pack is a hands-on intraday stock toolkit, so its scanner, entry timer and broker skills don't fit an automated bot.

---

## Project Structure

```
trading-bot/
├── trader.py              # Main bot — runs daily, places orders, manages broker-side stops
├── strategy.py            # Signal generation — RSI, SMA, MACD, volume (shared by everything)
├── common.py              # Shared config loading, Alpaca client, position-group and stop helpers
├── network.py             # Retries through network blips; error text without URLs (both bots)
├── safety.py              # Safety rails: account lock, halt switch, circuit breaker, data checks
├── backtest.py            # Portfolio backtest using the live rules, with Plotly chart output
├── dashboard.py           # Flask web dashboard (JSON API + local-only guards)
├── static/                # Dashboard page: HTML, CSS, and hand-drawn SVG charts in plain JS
├── analytics.py           # Performance report and analytics charts
├── config.json            # All configurable parameters
├── install_schedule.sh    # Installs/uninstalls the launchd schedule (macOS)
├── scheduler.py           # Weekday scheduler for servers (runs in Docker)
├── crypto_bot.py          # The risky crypto bot (own paper account, every 30 minutes, 24/7)
├── crypto_strategy.py     # Its breakout rules, sizing and backtest
├── crypto_config.json     # Its settings, including the 15-minute predictor's
├── btc_predict.py         # 15-minute Bitcoin up/down prediction, scored as it goes
├── install_crypto_schedule.sh  # launchd jobs for the crypto bot and the predictor
├── install_dashboard.sh   # launchd job that keeps the dashboard running (macOS)
├── Dockerfile             # One image for the scheduler and the dashboard
├── docker-compose.yml     # Server deployment: scheduler + dashboard + data volume
├── docs/                  # README screenshots
├── test_connection.py     # Verify Alpaca API and yfinance connection
├── tests/                 # pytest suite — fake Alpaca client, synthetic prices, no API keys needed
├── requirements.txt       # Pinned runtime dependencies (requirements-dev.txt adds pytest)
├── .github/workflows/     # CI: runs the test suite on every push and pull request
├── .env                   # API keys (never committed)
├── .env.example           # Every setting with placeholders: copy it to .env
└── .gitignore
```

Runtime files (git-ignored) are written to `DATA_DIR`, which is the project folder unless the environment sets it (Docker uses a volume): `trades.log*`, `bot_state.json`, `portfolio_history.csv`, `HALT`, `.trader.lock`, `schedule.json`. Backtest and analytics output (`backtest_trades.csv`, `*.html`) and `launchd.log` stay in the project folder.

---

## Setup

### Requirements

- Python 3.11+ (CI tests on 3.13)
- macOS, Linux, or Windows
- Free [Alpaca Markets](https://alpaca.markets) paper trading account

### Installation

```bash
# Clone the repository
git clone https://github.com/Seugene0x/Auto-Trade-bot.git
cd Auto-Trade-bot

# Create and activate virtual environment
python3 -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt        # or requirements-dev.txt to also run the tests
```

### Configuration

Copy the template and fill in your own values. `.env` is in `.gitignore` and must never be committed:

```
cp .env.example .env
```

`.env.example` lists every setting (live-trading keys, the crypto bot's keys, Discord, healthchecks.io) with placeholders. Only the two paper keys are required, and the bot stops with an error naming any that are missing:

```
ALPACA_API_KEY=your-paper-api-key-id
ALPACA_SECRET_KEY=your-paper-secret-key
```

A Discord webhook URL works like a password (anyone who has it can post to your channel), so the bots never write it to their logs: a failed alert is logged as just the error type, such as `ConnectionError (DNS lookup failed)`.

Edit `config.json` to customize the strategy:

```json
{
  "trading_mode": "paper",
  "safety": {
    "max_daily_loss_pct": 3,
    "max_drawdown_pct": 15,
    "max_new_positions_per_run": 4,
    "max_order_pct": 20,
    "max_price_deviation_pct": 5
  },

  "tickers": ["MSFT", "NVDA", "META", "GOOGL", "AMD", "V", "SPY", "QQQ", "IWM", "XLK", "SOXX"],
  "max_positions": 11,
  "rsi_oversold": 35,
  "rsi_overbought": 70,
  "signal_lookback_days": 5,
  "earnings_blackout_days": 5,
  "starting_capital": 100000,

  "risk_model": "fixed",
  "stop_loss_pct": 0.07,
  "atr_stop_multiple": 3,
  "risk_per_trade_pct": 0.5,
  "max_position_pct": 15,

  "idle_cash_ticker": "BIL",
  "idle_cash_buffer_pct": 1.0,

  "position_groups": {
    "us_tech": {
      "tickers": ["MSFT", "NVDA", "META", "GOOGL", "AMD", "QQQ", "XLK", "SOXX"],
      "max_positions": 4
    }
  },
  "backtest_slippage_pct": 0.0005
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
python3 trader.py            # normal run (paper account by default)
python3 trader.py --dry-run  # log what it would do — no orders, no file writes, no Discord
python3 trader.py --status   # safety status; see Safety Rails for --halt / --resume
```

### Schedule it (macOS)

```bash
./install_schedule.sh              # runs weekdays at 10:00 AM local time
./install_schedule.sh --uninstall
```

This uses launchd rather than cron: cron silently skips jobs while the Mac is asleep, whereas launchd runs a missed job as soon as the Mac wakes. The installer also removes any old `trader.py` cron entry so the bot doesn't run twice.

To make sure the Mac is awake for the run, also schedule a wake (needs your password):

```bash
sudo pmset repeat wakeorpoweron MTWRF 09:55:00
```

On Linux, use cron (`0 10 * * 1-5 /path/to/venv/bin/python3 /path/to/trading-bot/trader.py`), or better, the Docker setup below.

### Run it on a server (Docker)

A laptop that sleeps, travels or runs out of processes will eventually miss a run. Any always-on Linux server with Docker works; the smallest plan at most cloud providers (1 GB RAM, around $5 a month) is plenty.

1. On the server, install Docker and clone the repo:
   ```bash
   git clone https://github.com/Seugene0x/Auto-Trade-bot.git && cd Auto-Trade-bot
   ```
2. Copy your `.env` over from your laptop:
   ```bash
   scp .env user@your-server:Auto-Trade-bot/.env
   ```
3. Start it:
   ```bash
   docker compose up -d --build
   ```
   `scheduler` runs the bot every weekday at `schedule_time` in `config.json` (10:00 New York time, whatever the server's own time zone), and runs straight away if the server was down at run time during market hours. `dashboard` serves the dashboard on the server's own localhost.
4. **Turn off the laptop schedule** so the account isn't traded twice. On the Mac: `./install_schedule.sh --uninstall`
5. Optional: bring your history along, so the dashboard's chart and the drawdown limit keep their past:
   ```bash
   docker compose cp portfolio_history.csv scheduler:/data/
   docker compose cp bot_state.json scheduler:/data/
   docker compose exec -u root scheduler chown -R bot:bot /data
   ```

The dashboard is never exposed to the internet. Open it from your laptop through an SSH tunnel:

```bash
ssh -N -L 5001:localhost:5001 user@your-server    # then open http://localhost:5001
```

Day to day:

```bash
docker compose logs -f scheduler                          # watch the runs
docker compose exec scheduler python trader.py --status   # safety status
docker compose exec scheduler python trader.py --halt "reason"
git pull && docker compose up -d --build                  # update to the latest code
```

API keys stay in `.env` on the server and reach the containers at runtime; `.dockerignore` keeps them out of the image. Portfolio history, state, logs and the HALT file live in the `botdata` volume, so rebuilds keep them. CI builds the image and imports every entry point on each push.

### Get alerted if a run never happens

The missed-run alert only fires when the bot next runs, so a Mac that's off for a week means a week of silence. A free [healthchecks.io](https://healthchecks.io) check closes that gap:

1. Create a check with schedule **Cron** `0 10 * * 1-5`, the time zone the bot runs in (your Mac's, or `America/New_York` with Docker), and a **30-minute** grace time
2. Under Integrations, choose where alerts go (email by default; Discord is supported)
3. Copy the check's ping URL into `.env` as `HEALTHCHECK_URL`

Every run pings at the start and finish (holidays count, since the bot still runs and finds the market closed). A crash or refused run pings `/fail` with the error attached. Dry runs never ping.

### Launch the dashboard

```bash
python3 dashboard.py
```

Opens automatically at `http://localhost:5001`

To keep it running in the background instead (starts at login, restarts if it stops):

```bash
./install_dashboard.sh              # then open http://localhost:5001
./install_dashboard.sh --uninstall
```

For an app icon, open the page in Safari and choose **File → Add to Dock**: it opens in its own window like an app.

### Run a backtest

```bash
python3 backtest.py                    # last 5 years, settings from config.json
python3 backtest.py --years 10
python3 backtest.py --start 2020-01-01 --end 2023-12-31
python3 backtest.py --universe sectors # the 11 S&P sector ETFs instead of the watchlist
python3 backtest.py --tickers XLV,XLF,GLD,TLT
python3 backtest.py --idle none --risk-model fixed   # override config settings
python3 backtest.py --strategy trend   # research: SPY above its 200-day SMA, else T-bills
python3 backtest.py --strategy momentum  # research: best 12-month asset class, else T-bills
```

Prints a report comparing the strategy to SPY (overall and per year), saves every trade to `backtest_trades.csv`, and writes an interactive equity/drawdown chart to `backtest.html`.

### Run the tests

```bash
pip install -r requirements-dev.txt
pytest
```

The suite (158 tests) runs against a fake Alpaca client and synthetic price data, so it needs no API keys or network. It covers the signal rules (including the look-ahead and warm-up edge cases), the shape of Alpaca's data and the feed it's requested from, the earnings filter, the heartbeat, the backtester's fills and trailing stops, idle-cash funding, every safety rail, the dashboard API (including that other sites can't start a run), the server scheduler's timing across time zones and daylight-saving changes, the crypto bot's orders, safety rails and half-hour schedule against a fake account, retries through network blips (orders are never resent) and alerts that never log their webhook URL, and the 15-minute predictor's no-look-ahead guarantee. GitHub Actions runs it on every push.

### View performance analytics

```bash
python3 analytics.py
```

Prints a full performance report to the terminal and generates `performance.html`.

---

## Dashboard

`python3 dashboard.py` opens a local page at `http://localhost:5001` that answers the day-to-day questions. It uses the same functions the bot trades with, so it can't disagree with what the bot would do:

<p align="center">
  <img src="docs/dashboard-demo.gif" width="900" alt="Demo: hovering the return chart shows the bot and SPY on each day, then the page scrolls to the watchlist's buy checklist and the run history">
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/watchlist-dark.png">
    <img src="docs/watchlist-light.png" width="900" alt="The watchlist: for each ticker, price, 60-day sparkline, RSI, a check or cross for each of the four buy conditions, the trend, next earnings date and the current signal">
  </picture>
</p>

- **Is it working?** Portfolio value and today's change, return since the first run against SPY over the same dates (chart, with a table view), and where the money is: in trades, parked in T-bills, or cash
- **How close is each ticker to a buy?** The watchlist shows every buy condition as a ✓/✕ checklist (RSI dip, above the 200-day average, MACD turning up, volume), the 50/200-day trend, a 60-day price sparkline, the next earnings date (flagged during the blackout), and a plain-English note when a signal fires
- **How much room is left?** Daily-loss and drawdown meters against their auto-halt limits, slots and group caps used, and every position's distance to its broker-side trailing stop
- **Did it run?** Last run and its outcome, missed trading days, the next scheduled run (read from the installed launchd job), and whether the heartbeat monitor and Discord alerts are set up, plus the log of recent runs grouped by run
- **Banners** for anything that needs action: a halt, a position with no stop, missed runs, or a missing schedule
- **Preview run** (a dry run that shows what the bot would do right now) and **Run now** (asks for confirmation first)

**Crypto page** (`/crypto`, or the Stocks / Crypto switch in the header):
- **Bitcoin, next 15 minutes:** the current up/down call with its probability, a countdown to the window's close, whether BTC is up or down within the window right now, accuracy over 24 hours, 7 days and all time, and a strip of recent calls marked right or wrong. Calls are recorded while the page is open or the 15-minute job is installed, and never twice for the same window.
- **The crypto bot's account:** its slice value against the $10,000 budget, the 24-hour loss and drawdown limits as meters, positions with their stop-limit orders at Alpaca, and recent runs. Before its keys are in `.env`, this panel shows the setup steps instead.
- **Coins:** for each coin, how far it is from a 20-day breakout, whether the uptrend checks pass, the distance to its exit line, and how wide its stop would be. These need no keys.
- **Preview run** (dry run) and **Run now** (only once the crypto bot has its own keys)

Light and dark mode follow the system setting. The server only answers requests addressed to `localhost`, and only its own page can start a run (a JSON POST checked against the page's origin), so another website open in your browser can't read the account or trigger orders.

---

## Discord Notifications

When a Discord webhook URL is configured, the bot sends:

- **Green embed** — buy filled, with shares, fill price, allocation, initial stop, and which rule triggered it
- **Red embed** — sell filled, with entry, exit, P&L, and which rule triggered it
- **Orange embed** — trailing stop executed by Alpaca (reported on the next run), with entry, high-water mark, exit, and P&L
- **Blue embed** — daily scan complete with portfolio value, cash, positions, and P&L
- **Purple embed** — weekly summary every Monday with week P&L and total P&L
- **Red embed** — crash alert, circuit breaker or margin halt, the bot refusing to run (account mismatch), or a trailing stop that couldn't be placed
- **Orange embed** — missed trading days, or a failed price check (no buys that run)

---

## Disclaimer

This project is for educational purposes only. It is not financial advice. Paper trading results do not guarantee future performance with real money. Always do your own research before trading with real capital.

---

## Built With

- [Alpaca Markets API](https://alpaca.markets) — brokerage, order execution, and live market data
- [yfinance](https://github.com/ranaroussi/yfinance) — backtest history, the price cross-check, and earnings dates
- [ta](https://github.com/bukosabino/ta) — technical analysis indicators
- [Plotly](https://plotly.com/python/) — interactive charts
- [Flask](https://flask.palletsprojects.com/) — web dashboard
- [pandas](https://pandas.pydata.org/) — data manipulation
