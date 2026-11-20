import os
from dotenv import load_dotenv
from alpaca.trading.client import TradingClient
import yfinance as yf

load_dotenv()

api_key = os.getenv('ALPACA_API_KEY')
secret_key = os.getenv('ALPACA_SECRET_KEY')

# Connect to Alpaca PAPER trading
client = TradingClient(api_key, secret_key, paper=True)
account = client.get_account()
print(f"Paper account value: ${float(account.portfolio_value):,.2f}")
print(f"Buying power:        ${float(account.buying_power):,.2f}")

# Pulls last 30 days of Apple stock data
aapl = yf.download('AAPL', period='1mo', interval='1d')
print("\nAAPL — last 5 days:")
print(aapl[['Open', 'High', 'Low', 'Close', 'Volume']].tail())