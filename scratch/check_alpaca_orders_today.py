import os
import sys
sys.path.insert(0, "backend")
from dotenv import load_dotenv
load_dotenv()

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import GetOrdersRequest
from alpaca.trading.enums import QueryOrderStatus

api_key = os.getenv("ALPACA_API_KEY")
api_secret = os.getenv("ALPACA_API_SECRET")
client = TradingClient(api_key, api_secret, paper=True)

req = GetOrdersRequest(status=QueryOrderStatus.ALL, limit=50)
orders = client.get_orders(req)
print(f"Total orders returned from Alpaca: {len(orders)}")
for o in orders:
    created = str(o.created_at)
    if "2026-09-09" in created:
        print(f"[{created}] {o.symbol} {o.side} qty={o.qty} type={o.type} status={o.status} filled_avg={o.filled_avg_price} limit={o.limit_price} stop={o.stop_price}")
