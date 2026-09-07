import asyncio
import json
import os
import sqlite3
import sys
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd

sys.path.insert(0, "backend")

from app.config import get_settings
from app.data.alpaca_data import AlpacaDataProvider

ET = ZoneInfo("America/New_York")
settings = get_settings()

provider = AlpacaDataProvider(
    api_key=settings.alpaca_api_key,
    api_secret=settings.alpaca_api_secret,
)

con_db = sqlite3.connect("data/alphadesk.db")
con_cache = sqlite3.connect("data/bars_cache.db")

# 1. Load all trades for the last 5 sessions (>= 2026-08-27)
query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-27' 
ORDER BY exit_at
"""
rows = con_db.execute(query).fetchall()
print(f"Total trades to analyze: {len(rows)}")

# Helper to fetch bars from cache or Alpaca
bars_memory_cache = {}

async def get_day_bars(symbol: str, session_date_str: str) -> pd.DataFrame:
    key = (symbol.upper(), session_date_str)
    if key in bars_memory_cache:
        return bars_memory_cache[key]
    
    # 1. Try bars_cache.db
    # session_date_str is YYYY-MM-DD
    dt_day = datetime.strptime(session_date_str, "%Y-%m-%d").date()
    start_dt = datetime.combine(dt_day, time(9, 30), tzinfo=ET)
    end_dt = datetime.combine(dt_day, time(16, 0), tzinfo=ET)
    start_s = int(start_dt.timestamp())
    end_s = int(end_dt.timestamp())
    
    # Check seconds in db
    rows_c = con_cache.execute("""
        SELECT ts, open, high, low, close, volume 
        FROM bars 
        WHERE symbol = ? AND tf = '1Min' AND length(cast(ts as text)) = 10 AND ts >= ? AND ts <= ?
        ORDER BY ts
    """, (symbol.upper(), start_s, end_s)).fetchall()
    
    if len(rows_c) >= 50:
        df = pd.DataFrame(rows_c, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="s", utc=True)
        df.set_index("ts", inplace=True)
        bars_memory_cache[key] = df
        return df

    # 2. Otherwise fetch from Alpaca
    try:
        df_alpaca = await provider.get_bars(symbol.upper(), "1Min", start=start_dt, end=end_dt)
        if df_alpaca is not None and not df_alpaca.empty:
            bars_memory_cache[key] = df_alpaca
            return df_alpaca
    except Exception as exc:
        print(f"Error fetching {symbol} for {session_date_str} from Alpaca: {exc}")
        
    return pd.DataFrame()

async def analyze_all():
    analyzed_trades = []
    
    for idx, r in enumerate(rows, 1):
        t_id, exit_at_str, sym, pnl, mode, payload_str = r
        d = json.loads(payload_str) if payload_str else {}
        
        entry_at_str = d.get("entry_at", "")
        entry_p = float(d.get("entry_price", 0.0))
        exit_p = float(d.get("exit_price", 0.0))
        qty = float(d.get("qty", 0.0))
        side = d.get("side", "long").lower()
        strat = d.get("strategy", "unknown")
        reason = d.get("exit_reason", "unknown")
        realized_r = d.get("r_multiple")
        if realized_r is not None:
            try:
                realized_r = float(realized_r)
            except Exception:
                realized_r = None

        # Parse timestamps
        try:
            if "T" in entry_at_str:
                dt_entry = datetime.fromisoformat(entry_at_str.replace("Z", "+00:00"))
            else:
                dt_entry = datetime.strptime(entry_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except Exception:
            dt_entry = None

        try:
            if "T" in exit_at_str:
                dt_exit = datetime.fromisoformat(exit_at_str.replace("Z", "+00:00"))
            else:
                dt_exit = datetime.strptime(exit_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except Exception:
            dt_exit = None

        session_date = dt_entry.astimezone(ET).strftime("%Y-%m-%d") if dt_entry else exit_at_str[:10]
        direction = 1.0 if side == "long" else -1.0
        
        # Load 1-min bars
        df_bars = await get_day_bars(sym, session_date)
        
        # Determine risk per share
        # If realized_r and pnl exist, risk_amount = pnl / realized_r
        # Otherwise estimate from initial_risk
        risk_per_share = 0.0
        if realized_r and realized_r != 0 and qty > 0:
            risk_per_share = abs(pnl / (realized_r * qty))
        elif entry_p > 0:
            risk_per_share = entry_p * 0.01 # fallback 1%

        if risk_per_share <= 0:
            risk_per_share = max(0.01, entry_p * 0.01)

        # Slice bars during trade: from dt_entry to dt_exit
        dur_mins = (dt_exit - dt_entry).total_seconds() / 60.0 if (dt_entry and dt_exit) else 0.0
        
        mfe_px = entry_p
        mae_px = entry_p
        mfe_r = 0.0
        mae_r = 0.0
        post_exit_peak_px = exit_p
        post_exit_peak_r = realized_r if realized_r is not None else 0.0

        if not df_bars.empty and dt_entry and dt_exit:
            # During trade bars
            # convert index to UTC
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            else:
                bars_utc.index = bars_utc.index.tz_convert(timezone.utc)
                
            holding_bars = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit)]
            if not holding_bars.empty:
                if direction > 0:
                    mfe_px = float(holding_bars["high"].max())
                    mae_px = float(holding_bars["low"].min())
                    mfe_r = (mfe_px - entry_p) / risk_per_share
                    mae_r = (mae_px - entry_p) / risk_per_share
                else:
                    mfe_px = float(holding_bars["low"].min())
                    mae_px = float(holding_bars["high"].max())
                    mfe_r = (entry_p - mfe_px) / risk_per_share
                    mae_r = (entry_p - mae_px) / risk_per_share
            else:
                # Approximate with exit price
                diff = (exit_p - entry_p) * direction
                mfe_r = max(0.0, diff / risk_per_share)
                mae_r = min(0.0, diff / risk_per_share)

            # Post-exit trajectory (next 60 minutes after exit)
            post_exit_end = dt_exit + pd.Timedelta(minutes=60)
            post_bars = bars_utc[(bars_utc.index > dt_exit) & (bars_utc.index <= post_exit_end)]
            if not post_bars.empty:
                if direction > 0:
                    post_peak = float(post_bars["high"].max())
                    post_exit_peak_px = post_peak
                    post_exit_peak_r = (post_peak - entry_p) / risk_per_share
                else:
                    post_peak = float(post_bars["low"].min())
                    post_exit_peak_px = post_peak
                    post_exit_peak_r = (entry_p - post_peak) / risk_per_share
        
        giveback_r = mfe_r - (realized_r if realized_r is not None else 0.0)

        # Classify trade archetype
        archetype = "Normal Trade"
        if mfe_r >= 1.5 and (realized_r is None or realized_r <= 0.2):
            archetype = "Runner Giveback (Reached +1.5R+, Round-tripped)"
        elif realized_r is not None and realized_r < -0.8 and post_exit_peak_r >= 2.0:
            archetype = "Wick Shakeout / Stop Hunt (Stopped then Launched >= +2R)"
        elif mfe_r >= 1.8 and "scale" not in reason.lower() and (realized_r is None or realized_r < 1.0):
            archetype = "Missing 2R Take-Profit / Scale-Out Blindspot"
        elif dur_mins <= 5.0 and mae_r < -0.8 and mfe_r < 0.3:
            archetype = "Immediate Adverse Move / Top-Tick Exhaustion"
        elif pnl > 0:
            archetype = "Clean Win"
        else:
            archetype = "Standard Loss (Thesis Invalidation)"

        analyzed_trades.append({
            "idx": idx,
            "id": t_id,
            "session_date": session_date,
            "symbol": sym,
            "side": side,
            "strategy": strat,
            "qty": qty,
            "entry_p": entry_p,
            "exit_p": exit_p,
            "basis": round(entry_p * qty, 2),
            "pnl": pnl,
            "realized_r": round(realized_r, 2) if realized_r is not None else 0.0,
            "risk_per_share": round(risk_per_share, 4),
            "dur_mins": round(dur_mins, 1),
            "mfe_px": round(mfe_px, 2),
            "mfe_r": round(mfe_r, 2),
            "mae_px": round(mae_px, 2),
            "mae_r": round(mae_r, 2),
            "post_exit_peak_px": round(post_exit_peak_px, 2),
            "post_exit_peak_r": round(post_exit_peak_r, 2),
            "giveback_r": round(giveback_r, 2),
            "exit_reason": reason,
            "archetype": archetype,
        })

    df_out = pd.DataFrame(analyzed_trades)
    df_out.to_csv("scratch/forensic_138_trades_tape_audit.csv", index=False)
    print("\nSaved 138-trade tape audit to scratch/forensic_138_trades_tape_audit.csv")
    
    print("\n" + "=" * 90)
    print("                138-TRADE TAPE FORENSIC ARCHETYPE BREAKDOWN")
    print("=" * 90)
    for arch, g in df_out.groupby("archetype"):
        net = g["pnl"].sum()
        wins = g[g["pnl"] > 0]
        losses = g[g["pnl"] < 0]
        print(f"{arch:<52} | Trades: {len(g):2d} (W:{len(wins):2d} L:{len(losses):2d}) | Net: ${net:>9.2f} | Avg MFE: +{g['mfe_r'].mean():.2f}R | Avg Realized: {g['realized_r'].mean():.2f}R")

    print("\n" + "=" * 90)
    print("                   WORST LOSSES FORENSIC AUTOPSY (TOP 15)")
    print("=" * 90)
    worst = df_out.sort_values(by="pnl").head(15)
    for _, r in worst.iterrows():
        print(f"#{r['idx']:02d} {r['session_date']} | {r['symbol']:<5} {r['side']:<5} | {r['strategy']:<17} | Basis: ${r['basis']:>8.2f} | PnL: ${r['pnl']:>8.2f} (R: {r['realized_r']:>5.2f}) | MFE: +{r['mfe_r']:>4.2f}R | MAE: {r['mae_r']:>5.2f}R | Post-Peak: +{r['post_exit_peak_r']:>4.2f}R | {r['archetype']}")

    print("\n" + "=" * 90)
    print("                 BIGGEST PEAK GIVEBACKS (MFE >= +1.5R)")
    print("=" * 90)
    givebacks = df_out[df_out["giveback_r"] >= 1.5].sort_values(by="giveback_r", ascending=False).head(15)
    for _, r in givebacks.iterrows():
        print(f"#{r['idx']:02d} {r['session_date']} | {r['symbol']:<5} {r['side']:<5} | {r['strategy']:<17} | MFE: +{r['mfe_r']:>5.2f}R (Px: ${r['mfe_px']:.2f}) -> Exit R: {r['realized_r']:>5.2f} (Px: ${r['exit_p']:.2f}) | PnL: ${r['pnl']:>8.2f} | Surrendered: {r['giveback_r']:.2f}R | {r['exit_reason'][:35]}")

asyncio.run(analyze_all())
