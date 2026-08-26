import asyncio
import pandas as pd
from datetime import datetime, time, UTC
from zoneinfo import ZoneInfo
from pathlib import Path
from app.config import get_settings
from app.data.manager import DataManager, make_provider

ET = ZoneInfo("America/New_York")

def parse_time(dt_str):
    # e.g., "Aug 18, 09:35 ET"
    dt_str = f"2026 {dt_str.replace(' ET', '')}"
    dt_et = datetime.strptime(dt_str, "%Y %b %d, %H:%M")
    return dt_et.replace(tzinfo=ET)

async def main():
    settings = get_settings()
    settings.data_provider = "alpaca"
    provider = make_provider("alpaca", settings)
    data = DataManager(provider, Path("alphadesk.db"))
    
    with open("scratch/recent_trades.txt", "r") as f:
        lines = f.readlines()[1:] # skip header
        
    results = []
    
    for line in lines:
        if not line.strip(): continue
        parts = line.strip().split("\t")
        if len(parts) < 11: continue
        
        entry_dt = parse_time(parts[0])
        exit_dt = parse_time(parts[1])
        symbol = parts[2]
        side = parts[3]
        qty = float(parts[4])
        entry_px = float(parts[5])
        exit_px = float(parts[6])
        pnl = float(parts[7])
        strategy = parts[9]
        reason = parts[10]
        
        start_utc = entry_dt.astimezone(UTC)
        end_eod_utc = datetime.combine(start_utc.date(), time(16, 0), tzinfo=UTC)
        
        raw = await data.history(symbol, "1Min", start_utc, end_eod_utc)
        if raw.empty:
            continue
            
        # Segment 1: Entry to Exit
        exit_utc = exit_dt.astimezone(UTC)
        in_trade = raw[(raw.index >= start_utc) & (raw.index <= exit_utc)]
        
        # Segment 2: Entry to EOD
        to_eod = raw[raw.index >= start_utc]
        
        if in_trade.empty:
            in_trade = raw.iloc[:1] # fallback to first bar if duration is < 1min
            
        if side == "long":
            # Entry to Exit
            mfe_in_trade = in_trade["high"].max() - entry_px
            mae_in_trade = in_trade["low"].min() - entry_px # Negative
            
            # Entry to EOD
            mfe_eod = to_eod["high"].max() - entry_px
            mae_eod = to_eod["low"].min() - entry_px
        else:
            # Entry to Exit
            mfe_in_trade = entry_px - in_trade["low"].min()
            mae_in_trade = entry_px - in_trade["high"].max() # Negative
            
            # Entry to EOD
            mfe_eod = entry_px - to_eod["low"].min()
            mae_eod = entry_px - to_eod["high"].max()
            
        # Calculate $ amounts
        mfe_in_trade_pnl = mfe_in_trade * qty
        mae_in_trade_pnl = mae_in_trade * qty
        mfe_eod_pnl = mfe_eod * qty
        mae_eod_pnl = mae_eod * qty
        
        # Diagnostics
        diagnosis = []
        if mae_in_trade_pnl < -100 and pnl < 0:
            diagnosis.append("Entry Worst (Deep Drawdown)")
            
        if mfe_in_trade_pnl > 150 and pnl < 50:
            diagnosis.append("Exit Worst (Gave back profit before exit)")
            
        if mfe_eod_pnl > (pnl + 200) and pnl > 0:
            diagnosis.append("Exit Worst (Exited too early, missed trend)")
            
        if mfe_eod_pnl > 200 and pnl < 0:
            diagnosis.append("Exit Worst (Stopped out right before big move)")
            
        if not diagnosis:
            diagnosis.append("Standard / Acceptable")
            
        results.append({
            "Date": entry_dt.strftime("%b %d"),
            "Symbol": symbol,
            "Side": side,
            "EntryTime": entry_dt.strftime("%H:%M"),
            "ExitTime": exit_dt.strftime("%H:%M"),
            "Realized PnL": round(pnl, 2),
            "MFE (In Trade)": round(mfe_in_trade_pnl, 2),
            "MAE (In Trade)": round(mae_in_trade_pnl, 2),
            "MFE (To EOD)": round(mfe_eod_pnl, 2),
            "Diagnosis": " | ".join(diagnosis),
            "Reason": reason
        })
        
    df = pd.DataFrame(results)
    pd.set_option('display.max_rows', 100)
    pd.set_option('display.max_columns', None)
    pd.set_option('display.width', 1000)
    
    print("\n--- FORENSIC ANALYSIS OF TRADES ---")
    print(df.to_string(index=False))
    
    # Summary
    print("\n--- DIAGNOSIS SUMMARY ---")
    diag_counts = df["Diagnosis"].value_counts()
    for k, v in diag_counts.items():
        print(f"{k}: {v} trades")
        
    total_realized = df["Realized PnL"].sum()
    total_potential = df["MFE (To EOD)"].sum()
    print(f"\nTotal Realized PnL: ${total_realized:.2f}")
    print(f"Total MFE (To EOD) Potential: ${total_potential:.2f}")

if __name__ == "__main__":
    asyncio.run(main())
