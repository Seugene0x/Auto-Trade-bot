import sys

from alpaca.trading.client import TradingClient
import yfinance as yf

from common import require_env   # loads .env

try:
    api_key, secret_key = require_env('ALPACA_API_KEY', 'ALPACA_SECRET_KEY')
except RuntimeError as e:
    sys.exit(str(e))

# Connect to Alpaca PAPER trading
client = TradingClient(api_key, secret_key, paper=True)
account = client.get_account()
print(f"Paper account value: ${float(account.portfolio_value):,.2f}")
print(f"Buying power:        ${float(account.buying_power):,.2f}")

# Pulls last 30 days of Apple stock data
aapl = yf.download('AAPL', period='1mo', interval='1d')
print("\nAAPL — last 5 days:")
print(aapl[['Open', 'High', 'Low', 'Close', 'Volume']].tail())