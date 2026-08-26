import asyncio
import pandas as pd
from datetime import datetime, time, UTC
from zoneinfo import ZoneInfo
from app.config import get_settings
from app.data.manager import DataManager, make_provider
from pathlib import Path

ET = ZoneInfo("America/New_York")

def parse_time(dt_str):
    # e.g., "Aug 18, 09:35 ET"
    # Assume 2026
    dt_str = f"2026 {dt_str.replace(' ET', '')}"
    dt_et = datetime.strptime(dt_str, "%Y %b %d, %H:%M")
    dt_et = dt_et.replace(tzinfo=ET)
    return dt_et

async def main():
    with open("scratch/recent_trades.txt", "r") as f:
        lines = f.readlines()[1:] # skip header
        
    trades = []
    for line in lines:
        if not line.strip(): continue
        parts = line.strip().split("\t")
        if len(parts) < 11: continue
        trades.append({
            "entry_time": parse_time(parts[0]),
            "exit_time": parse_time(parts[1]),
            "symbol": parts[2],
            "side": parts[3],
            "qty": float(parts[4]),
            "entry": float(parts[5]),
            "exit": float(parts[6]),
            "pnl": float(parts[7]),
            "strategy": parts[9],
            "reason": parts[10]
        })
        
    # Group by entry time and symbol to combine scale-outs
    grouped = {}
    for t in trades:
        key = (t["entry_time"], t["symbol"], t["side"], t["strategy"])
        if key not in grouped:
            grouped[key] = {
                "entry_time": t["entry_time"],
                "last_exit_time": t["exit_time"],
                "symbol": t["symbol"],
                "side": t["side"],
                "qty": 0.0,
                "entry": t["entry"],
                "pnl": 0.0,
                "strategy": t["strategy"],
                "reasons": set()
            }
        grouped[key]["qty"] += t["qty"]
        grouped[key]["pnl"] += t["pnl"]
        grouped[key]["reasons"].add(t["reason"])
        if t["exit_time"] > grouped[key]["last_exit_time"]:
            grouped[key]["last_exit_time"] = t["exit_time"]

    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    
    results = []
    
    for key, g in grouped.items():
        start = g["entry_time"].astimezone(UTC)
        end = datetime.combine(start.date(), time(16, 0), tzinfo=UTC)
        
        raw = await data.history(g["symbol"], "1Min", start, end)
        if raw.empty:
            continue
            
        # Find peak PnL between entry and end of day
        if g["side"] == "long":
            peak_px = raw["high"].max()
            peak_pnl = (peak_px - g["entry"]) * g["qty"]
        else:
            peak_px = raw["low"].min()
            peak_pnl = (g["entry"] - peak_px) * g["qty"]
            
        results.append({
            "Symbol": g["symbol"],
            "Side": g["side"],
            "Strategy": g["strategy"],
            "Entry": g["entry_time"].strftime("%b %d, %H:%M"),
            "Last Exit": g["last_exit_time"].strftime("%H:%M"),
            "Qty": g["qty"],
            "Realized PnL": g["pnl"],
            "Peak PnL": peak_pnl,
            "Missed": peak_pnl - g["pnl"],
            "Reasons": " | ".join(g["reasons"])
        })
        
    df = pd.DataFrame(results)
    df = df.sort_values("Missed", ascending=False)
    
    print(df.to_string(index=False))
    print(f"\nTotal Realized: {df['Realized PnL'].sum():.2f}")
    print(f"Total Peak: {df['Peak PnL'].sum():.2f}")
    
if __name__ == "__main__":
    asyncio.run(main())
