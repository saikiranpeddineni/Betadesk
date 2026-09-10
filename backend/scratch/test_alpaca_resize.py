import asyncio
from unittest.mock import MagicMock, patch

from app.brokers.alpaca import AlpacaBroker
from app.core.logging import applog

async def test_resize_fallback():
    # Mock Alpaca API
    broker = AlpacaBroker("fake_key", "fake_secret", paper=True)
    
    # Mock an open bracket order
    mock_order = MagicMock()
    mock_order.id = "fake-order-id"
    mock_order.symbol = "AMD"
    mock_order.qty = "50"
    mock_order.side = "buy"
    mock_order.type = "OrderType.STOP"
    mock_order.stop_price = "100.0"
    
    broker._client.get_orders = MagicMock(return_value=[mock_order])
    
    # Mock replace_order_by_id to raise the specific Alpaca exception
    def mock_replace(*args, **kwargs):
        raise Exception("qty cannot be changed for advanced orders (42210000)")
        
    broker._client.replace_order_by_id = MagicMock(side_effect=mock_replace)
    broker._client.cancel_order_by_id = MagicMock()
    broker._client.submit_order = MagicMock()
    
    print("Testing resize_protective_orders with advanced order exception...")
    await broker.resize_protective_orders("AMD", 25.0)
    
    # Verify that it caught the exception, cancelled the order, and submitted a new one
    broker._client.cancel_order_by_id.assert_called_once_with("fake-order-id")
    broker._client.submit_order.assert_called_once()
    
    submitted_req = broker._client.submit_order.call_args[0][0]
    print(f"Success! Fallback triggered.")
    print(f"Cancelled old order: fake-order-id")
    print(f"Submitted new order: {type(submitted_req).__name__} for {submitted_req.qty} shares at stop {submitted_req.stop_price}")

if __name__ == "__main__":
    asyncio.run(test_resize_fallback())
