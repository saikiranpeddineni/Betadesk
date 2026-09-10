import asyncio
import sys
import os
import sqlite3
import pandas as pd
from datetime import datetime, UTC
from zoneinfo import ZoneInfo

sys.path.insert(0, "backend")

from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider

ET = ZoneInfo("America/New_York")

async def full_forensics_with_bars():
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
    print(f"Fetching 1-min bars for {len(symbols)} symbols on 2026-08-31...")
    
    start_dt = datetime(2026, 8, 31, 13, 0, tzinfo=UTC)
    end_dt = datetime(2026, 8, 31, 20, 30, tzinfo=UTC)
    
    bars_dict = await provider.get_bars_multi(symbols, timeframe="1Min", start=start_dt, end=end_dt)
    await provider.close()
    
    print("\n" + "="*90)
    print("           2026-08-31 TAPE RECONSTRUCTION & MISSED OPPORTUNITY AUDIT")
    print("="*90)
    
    # Group into campaigns
    grouped = {}
    for t in trades:
        key = (t["symbol"], t.get("side"), t.get("strategy"), t.get("entry_at"))
        if key not in grouped:
            grouped[key] = []
        grouped[key].append(t)
        
    audit_results = []
    for (sym, side, strat, entry_at), exits in grouped.items():
        total_qty = sum(e.get("qty", 0) for e in exits)
        total_pnl = sum(e.get("pnl", 0) for e in exits)
        entry_p = exits[0].get("entry_price", 0)
        basis = total_qty * entry_p
        pnl_pct = (total_pnl / basis * 100) if basis != 0 else 0
        first_exit = exits[0]["exit_at"]
        last_exit = exits[-1]["exit_at"]
        
        df_b = bars_dict.get(sym.upper())
        day_low, day_high, day_close = None, None, None
        post_mfe_pct, post_mfe_dollars, post_mfe_r = 0.0, 0.0, 0.0
        post_close_pnl = 0.0
        
        if df_b is not None and not df_b.empty:
            day_low = df_b["low"].min()
            day_high = df_b["high"].max()
            day_close = df_b["close"].iloc[-1]
            
            # Post exit slice
            try:
                t_exit = datetime.fromisoformat(last_exit.replace("Z", "+00:00"))
                # Filter bars after exit
                after = df_b[df_b.index >= t_exit]
                if not after.empty:
                    if side == "long":
                        best_px = after["high"].max()
                        post_mfe_pct = (best_px - entry_p) / entry_p * 100
                        post_mfe_dollars = (best_px - entry_p) * total_qty
                        post_close_pnl = (day_close - entry_p) * total_qty
                    else:
                        best_px = after["low"].min()
                        post_mfe_pct = (entry_p - best_px) / entry_p * 100
                        post_mfe_dollars = (entry_p - best_px) * total_qty
                        post_close_pnl = (entry_p - day_close) * total_qty
            except Exception as e:
                pass
                
        audit_results.append({
            "Symbol": sym,
            "Side": side,
            "Strategy": strat,
            "Basis": basis,
            "Entry": entry_p,
            "Exits": len(exits),
            "RealizedPnL": total_pnl,
            "RealizedPct": pnl_pct,
            "DayRange": f"${day_low:.2f}-${day_high:.2f}" if day_low else "N/A",
            "PostMFE%": post_mfe_pct,
            "MaxPotential$": post_mfe_dollars,
            "EODHold$": post_close_pnl,
            "ExitFlow": " -> ".join([f"{e.get('exit_reason')} (${e.get('pnl'):.1f})" for e in exits])
        })
        
    df_res = pd.DataFrame(audit_results)
    
    for idx, r in df_res.iterrows():
        print(f"\n[{idx+1:02d}] {r['Symbol']} ({r['Side'].upper()}) | Strat: {r['Strategy']} | Basis: ${r['Basis']:,.2f}")
        print(f"     Realized PnL: ${r['RealizedPnL']:>8.2f} ({r['RealizedPct']:>+6.2f}%) across {r['Exits']} exits")
        print(f"     Exit Sequence: {r['ExitFlow']}")
        print(f"     Day Range: {r['DayRange']} | Post-Exit Max Run: +{r['PostMFE%']:.2f}% (Potential: ${r['MaxPotential$']:>+8.2f}) | EOD Hold: ${r['EODHold$']:>+8.2f}")

if __name__ == "__main__":
    import json
    asyncio.run(full_forensics_with_bars())
