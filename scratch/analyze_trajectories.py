import asyncio
import sys
import os
import json
import sqlite3
import pandas as pd
from datetime import datetime, UTC
from zoneinfo import ZoneInfo

sys.path.insert(0, "backend")

from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider

ET = ZoneInfo("America/New_York")

async def analyze_trajectories():
    settings = get_settings()
    provider = AlpacaDataProvider(settings.alpaca_api_key, settings.alpaca_api_secret)
    
    con_alpha = sqlite3.connect("data/alphadesk.db")
    trades_raw = con_alpha.execute("SELECT id, exit_at, symbol, pnl, mode, payload FROM trades WHERE exit_at >= '2026-08-31' ORDER BY exit_at").fetchall()
    
    trades = []
    for r in trades_raw:
        d = json.loads(r[5]) if r[5] else {}
        d["db_id"] = r[0]
        d["exit_at"] = r[1]
        d["symbol"] = r[2]
        d["pnl"] = r[3]
        d["mode"] = r[4]
        trades.append(d)
        
    symbols = list(set([r["symbol"] for r in trades]))
    start_dt = datetime(2026, 8, 31, 13, 0, tzinfo=UTC)
    end_dt = datetime(2026, 8, 31, 20, 30, tzinfo=UTC)
    
    bars_dict = await provider.get_bars_multi(symbols, timeframe="1Min", start=start_dt, end=end_dt)
    await provider.close()
    
    grouped = {}
    for t in trades:
        key = (t["symbol"], t.get("side"), t.get("strategy"), t.get("entry_at"))
        if key not in grouped:
            grouped[key] = []
        grouped[key].append(t)
        
    print("\n" + "="*95)
    print("      2026-08-31 FORENSIC TAPE ANALYSIS: POST-EXIT RUNS & LOSS ROOT CAUSES")
    print("="*95)
    
    for (sym, side, strat, entry_at), exits in grouped.items():
        total_qty = sum(e.get("qty", 0) for e in exits)
        total_pnl = sum(e.get("pnl", 0) for e in exits)
        entry_p = exits[0].get("entry_price", 0)
        first_exit = exits[0]["exit_at"]
        last_exit = exits[-1]["exit_at"]
        
        df_b = bars_dict.get(sym.upper())
        if df_b is not None and not df_b.empty:
            df_b.index = pd.to_datetime(df_b.index, utc=True)
                
            t_entry = pd.to_datetime(entry_at, utc=True)
            t_exit = pd.to_datetime(last_exit, utc=True)
            
            in_trade_bars = df_b[(df_b.index >= t_entry) & (df_b.index <= t_exit)]
            after_trade_bars = df_b[df_b.index > t_exit]
            
            day_low = df_b["low"].min()
            day_high = df_b["high"].max()
            eod_px = df_b["close"].iloc[-1]
            
            if side == "long":
                best_after_px = after_trade_bars["high"].max() if not after_trade_bars.empty else entry_p
                worst_after_px = after_trade_bars["low"].min() if not after_trade_bars.empty else entry_p
                mfe_after_pct = (best_after_px - entry_p) / entry_p * 100
                mfe_after_dollars = (best_after_px - entry_p) * total_qty
                eod_dollars = (eod_px - entry_p) * total_qty
            else:
                best_after_px = after_trade_bars["low"].min() if not after_trade_bars.empty else entry_p
                worst_after_px = after_trade_bars["high"].max() if not after_trade_bars.empty else entry_p
                mfe_after_pct = (entry_p - best_after_px) / entry_p * 100
                mfe_after_dollars = (entry_p - best_after_px) * total_qty
                eod_dollars = (entry_p - eod_px) * total_qty
                
            print(f"\n[{sym}] {side.upper()} via {strat} | Entry: {str(t_entry)[11:19]} @ ${entry_p:.2f} | Last Exit: {str(t_exit)[11:19]}")
            print(f"  Position Size: {total_qty:.0f} shares (${total_qty*entry_p:,.2f})")
            print(f"  Realized PnL:  ${total_pnl:>+8.2f} ({(total_pnl/(total_qty*entry_p)*100):>+6.2f}%)")
            print(f"  Exit Flow:     {' -> '.join([f'{e.get('exit_reason')} (${e.get('pnl'):.1f})' for e in exits])}")
            print(f"  Day Range:     [${day_low:.2f} - ${day_high:.2f}] | EOD Close: ${eod_px:.2f}")
            print(f"  Post-Exit Run: {mfe_after_pct:>+6.2f}% (${best_after_px:.2f}) -> Potential Max Gain: ${mfe_after_dollars:>+8.2f}")
            print(f"  EOD Full Hold: ${eod_dollars:>+8.2f} ({(eod_dollars/(total_qty*entry_p)*100):>+6.2f}%)")

if __name__ == "__main__":
    asyncio.run(analyze_trajectories())
