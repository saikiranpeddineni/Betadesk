import asyncio
import pandas as pd
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from app.data.manager import make_provider
from app.config import Settings

ET = ZoneInfo("America/New_York")

async def analyze():
    settings = Settings()
    provider = make_provider("alpaca", settings)
    
    # 2026-08-18 data
    start = datetime(2026, 8, 18, 9, 30, tzinfo=ET)
    end = datetime(2026, 8, 18, 12, 0, tzinfo=ET)
    
    trades = [
        {"symbol": "MU", "side": "short", "entry_price": 939.30, "exit_time": "11:31", "exit_price": 943.78, "start": "11:00"},
        {"symbol": "SPY", "side": "short", "entry_price": 767.37, "exit_time": "11:29", "exit_price": 768.00, "start": "11:00"},
        {"symbol": "QQQ", "side": "short", "entry_price": 717.01, "exit_time": "11:29", "exit_price": 717.91, "start": "11:00"},
        {"symbol": "NVDA", "side": "short", "entry_price": 218.90, "exit_time": "11:04", "exit_price": 219.40, "start": "10:45"},
        {"symbol": "AMZN", "side": "long", "entry_price": 261.47, "exit_time": "11:00", "exit_price": 262.12, "start": "10:30"},
        {"symbol": "META", "side": "short", "entry_price": 547.64, "exit_time": "11:00", "exit_price": 549.97, "start": "10:30"},
        {"symbol": "MU", "side": "short", "entry_price": 951.60, "exit_time": "10:29", "exit_price": 958.88, "start": "10:00"},
        {"symbol": "NVDA", "side": "short", "entry_price": 219.09, "exit_time": "10:26", "exit_price": 220.00, "start": "10:00"},
        {"symbol": "QQQ", "side": "short", "entry_price": 717.70, "exit_time": "10:24", "exit_price": 719.29, "start": "10:00"},
        {"symbol": "SPY", "side": "short", "entry_price": 767.86, "exit_time": "10:17", "exit_price": 768.66, "start": "09:45"},
        {"symbol": "MU", "side": "short", "entry_price": 955.50, "exit_time": "09:57", "exit_price": 963.17, "start": "09:45"},
    ]
    
    print("MFE Analysis for Aug 18 Trades:\n")
    for i, t in enumerate(trades):
        sym = t["symbol"]
        df = await provider.get_bars(sym, "1Min", start, end)
        if df.empty:
            print(f"No data for {sym}")
            continue
            
        df = df.tz_convert(ET)
        
        exit_dt = datetime.strptime(f"2026-08-18 {t['exit_time']}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        start_trade = datetime.strptime(f"2026-08-18 {t['start']}", "%Y-%m-%d %H:%M").replace(tzinfo=ET)
        
        df_active = df[(df.index >= start_trade) & (df.index <= exit_dt)]
        
        if df_active.empty:
            continue
            
        if t["side"] == "short":
            peak_price = df_active['low'].min()
            peak_time = df_active['low'].idxmin().strftime('%H:%M')
            max_profit = t['entry_price'] - peak_price
        else:
            peak_price = df_active['high'].max()
            peak_time = df_active['high'].idxmax().strftime('%H:%M')
            max_profit = peak_price - t['entry_price']
            
        max_profit_pct = (max_profit / t['entry_price']) * 100
        
        print(f"[{i+1}] --- {sym} ({t['side'].capitalize()}) Exit: {t['exit_time']} ---")
        print(f"Entry Price : {t['entry_price']}")
        print(f"Peak Price  : {peak_price:.2f} (at {peak_time} ET)")
        print(f"Max Profit  : ${max_profit:.2f} per share ({max_profit_pct:.2f}%)")
        print(f"Exit Price  : {t['exit_price']}")
        actual_profit = (t['entry_price'] - t['exit_price']) if t["side"] == "short" else (t['exit_price'] - t['entry_price'])
        print(f"Final P&L   : ${actual_profit:.2f} per share\n")

if __name__ == "__main__":
    asyncio.run(analyze())
