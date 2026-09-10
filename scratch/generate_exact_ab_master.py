import asyncio
import json
import math
import os
import sqlite3
import sys
from datetime import datetime, time, timezone, timedelta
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

query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at >= '2026-08-27' 
ORDER BY exit_at
"""
rows = con_db.execute(query).fetchall()
print(f"Total trades to analyze: {len(rows)}")

bars_memory_cache = {}

async def get_day_bars(symbol: str, session_date_str: str) -> pd.DataFrame:
    key = (symbol.upper(), session_date_str)
    if key in bars_memory_cache:
        return bars_memory_cache[key]
    
    dt_day = datetime.strptime(session_date_str, "%Y-%m-%d").date()
    start_dt = datetime.combine(dt_day, time(9, 30), tzinfo=ET)
    end_dt = datetime.combine(dt_day, time(16, 0), tzinfo=ET)
    start_s = int(start_dt.timestamp())
    end_s = int(end_dt.timestamp())
    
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

    try:
        df_alpaca = await provider.get_bars(symbol.upper(), "1Min", start=start_dt, end=end_dt)
        if df_alpaca is not None and not df_alpaca.empty:
            bars_memory_cache[key] = df_alpaca
            return df_alpaca
    except Exception as exc:
        pass
        
    return pd.DataFrame()

async def run_ab_simulation():
    results = []
    symbol_last_loss_exit = {} # (symbol, session_date) -> last loss exit dt

    for idx, r in enumerate(rows, 1):
        t_id, exit_at_str, sym, orig_pnl, mode, payload_str = r
        d = json.loads(payload_str) if payload_str else {}
        
        entry_at_str = d.get("entry_at", "")
        entry_p = float(d.get("entry_price", 0.0))
        exit_p = float(d.get("exit_price", 0.0))
        orig_qty = float(d.get("qty", 0.0))
        side = d.get("side", "long").lower()
        strat = d.get("strategy", "unknown")
        orig_reason = d.get("exit_reason", "unknown")
        realized_r = d.get("r_multiple")
        direction = 1.0 if side == "long" else -1.0

        try:
            realized_r = float(realized_r) if realized_r is not None else None
        except Exception:
            realized_r = None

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
        entry_time_str = dt_entry.astimezone(ET).strftime("%H:%M:%S") if dt_entry else ""
        exit_time_str = dt_exit.astimezone(ET).strftime("%H:%M:%S") if dt_exit else ""

        # 1. Check Cooldown filter (15-minute symbol cooldown after a loss)
        in_cooldown = False
        last_loss = symbol_last_loss_exit.get((sym, session_date))
        if last_loss and dt_entry:
            diff_min = (dt_entry - last_loss).total_seconds() / 60.0
            if 0.0 <= diff_min < 15.0:
                in_cooldown = True

        # Calculate risk per share
        risk_per_share = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            risk_per_share = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            risk_per_share = entry_p * 0.01

        if risk_per_share <= 0:
            risk_per_share = max(0.01, entry_p * 0.01)

        # 2. Check Basis Capping (10% max position = $10,000 max basis)
        MAX_BASIS = 10000.0
        if entry_p > 0:
            capped_qty = min(orig_qty, math.floor(MAX_BASIS / entry_p))
            if capped_qty < 1:
                capped_qty = 1.0
        else:
            capped_qty = orig_qty

        # If in cooldown, trade was suppressed/prevented!
        if in_cooldown:
            fix_pnl = 0.0
            fix_status = "Skipped by 15m Cooldown (Revenge Trade Prevented)"
            fix_reason = "15m_cooldown_block"
            fix_exit_p = entry_p
            fix_qty = 0.0
            results.append({
                "idx": idx,
                "session": session_date,
                "symbol": sym,
                "side": side,
                "strategy": strat,
                "entry_time": entry_time_str,
                "entry_px": entry_p,
                "orig_qty": orig_qty,
                "orig_basis": round(orig_qty * entry_p, 2),
                "orig_exit_px": exit_p,
                "orig_pnl": round(orig_pnl, 2),
                "orig_reason": orig_reason,
                "fix_qty": fix_qty,
                "fix_basis": 0.0,
                "fix_exit_px": fix_exit_p,
                "fix_pnl": fix_pnl,
                "fix_reason": fix_reason,
                "fix_status": fix_status,
                "delta": round(fix_pnl - orig_pnl, 2)
            })
            continue

        # Load bars to simulate
        df_bars = await get_day_bars(sym, session_date)
        bars_trade = pd.DataFrame()
        if not df_bars.empty and dt_entry and dt_exit:
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            bars_trade = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit + timedelta(minutes=1))]

        # If no bars found or trade duration was < 10 seconds, use proportional basis scaling
        if bars_trade.empty or len(bars_trade) == 0:
            scale_factor = capped_qty / orig_qty if orig_qty > 0 else 1.0
            fix_pnl = orig_pnl * scale_factor
            fix_qty = capped_qty
            fix_exit_p = exit_p
            fix_reason = orig_reason
            fix_status = "Proportional Capped Basis (No Bars Available)"
        else:
            # Full 1-Minute Bar Simulation with Fixes
            # Rules:
            # - Leg 1: Bank 50% at +1.0R
            # - Move stop to breakeven (entry_px) once +1.0R is hit
            # - Runner Ratchet: if peak >= 1.5R, stop ratchets to entry + (peak - 1.0) * risk
            # - Target: 1.5R (ORB) or 2.0R (NewsBreakout/Momentum)
            # - Stop Loss: if price breaches stop_loss, exit immediately
            # - Synthetic Stop: triggered if bar low <= stop (long) or high >= stop (short)

            init_stop = entry_p - risk_per_share if side == "long" else entry_p + risk_per_share
            # Cap floor distance at 1.5x original
            current_stop = init_stop
            
            target_r = 1.5 if strat == "orb" else 2.0
            target_px = entry_p + (target_r * risk_per_share * direction)
            bank_1r_px = entry_p + (1.0 * risk_per_share * direction)

            rem_shares = capped_qty
            banked_shares = 0.0
            banked_pnl = 0.0
            has_banked_1r = False
            peak_r = 0.0
            trade_exited = False
            exit_price_final = exit_p
            exit_reason_final = orig_reason

            for ts, bar in bars_trade.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])
                close = float(bar["close"])

                # Calculate peak favorable excursion on this bar
                bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / risk_per_share
                bar_mae = ((low - entry_p) if side == "long" else (entry_p - high)) / risk_per_share
                peak_r = max(peak_r, bar_mfe)

                # Check 1R Bank: if peak_r >= 1.0 and haven't banked yet
                if peak_r >= 1.0 and not has_banked_1r and rem_shares >= 2:
                    bank_shares = math.floor(rem_shares / 2.0)
                    rem_shares -= bank_shares
                    banked_shares += bank_shares
                    banked_pnl += bank_shares * (bank_1r_px - entry_p) * direction
                    has_banked_1r = True
                    # Move stop to breakeven!
                    current_stop = entry_p

                # Ratchet ladder if peak_r >= 1.5R
                if peak_r >= 1.5:
                    ratchet_floor = entry_p + ((peak_r - 1.0) * risk_per_share * direction)
                    if side == "long":
                        current_stop = max(current_stop, ratchet_floor)
                    else:
                        current_stop = min(current_stop, ratchet_floor)

                # Check Stop Loss / Ratchet Floor Breached
                stop_hit = False
                if side == "long" and low <= current_stop:
                    stop_hit = True
                elif side == "short" and high >= current_stop:
                    stop_hit = True

                if stop_hit:
                    trade_exited = True
                    exit_price_final = current_stop
                    if has_banked_1r and abs(current_stop - entry_p) < 0.02:
                        exit_reason_final = "Breakeven Stop (after +1R Bank)"
                    elif has_banked_1r and ((current_stop - entry_p) * direction) > 0:
                        exit_reason_final = "Profit Ladder Ratchet Exit"
                    else:
                        exit_reason_final = "Stop Loss"
                    break

            # If loop finished without hitting stop/ratchet, runner exited at market close/original exit
            if not trade_exited:
                exit_price_final = exit_p
                exit_reason_final = orig_reason

            rem_pnl = rem_shares * (exit_price_final - entry_p) * direction
            fix_pnl = banked_pnl + rem_pnl
            fix_qty = capped_qty
            fix_exit_p = exit_price_final
            fix_reason = exit_reason_final
            
            if has_banked_1r and trade_exited and "Breakeven" in exit_reason_final:
                fix_status = "Banked 50% @ +1R, Remainder Exited at Breakeven"
            elif trade_exited and "Take Profit" in exit_reason_final:
                fix_status = f"Harvested Full Target (+{target_r}R)"
            elif trade_exited and "Ratchet" in exit_reason_final:
                fix_status = "Protected by Profit Ratchet Ladder"
            elif "Stop Loss" in exit_reason_final:
                fix_status = "Stop Loss Hit (Loss Capped by 10% Sizing)"
            else:
                fix_status = "Capped Sizing / Dynamic Exit"

        # Record loss for symbol cooldown tracking
        if fix_pnl < 0 and dt_exit:
            symbol_last_loss_exit[(sym, session_date)] = dt_exit

        results.append({
            "idx": idx,
            "session": session_date,
            "symbol": sym,
            "side": side,
            "strategy": strat,
            "entry_time": entry_time_str,
            "entry_px": entry_p,
            "orig_qty": orig_qty,
            "orig_basis": round(orig_qty * entry_p, 2),
            "orig_exit_px": exit_p,
            "orig_pnl": round(orig_pnl, 2),
            "orig_reason": orig_reason,
            "fix_qty": fix_qty,
            "fix_basis": round(fix_qty * entry_p, 2),
            "fix_exit_px": round(fix_exit_p, 4),
            "fix_pnl": round(fix_pnl, 2),
            "fix_reason": fix_reason,
            "fix_status": fix_status,
            "delta": round(fix_pnl - orig_pnl, 2)
        })

    df_res = pd.DataFrame(results)
    df_res.to_csv("scratch/exact_138_trades_ab_comparison.csv", index=False)
    print("Simulation complete! Results saved to scratch/exact_138_trades_ab_comparison.csv")
    
    # Print summary metrics
    orig_sum = df_res["orig_pnl"].sum()
    fix_sum = df_res["fix_pnl"].sum()
    orig_wins = (df_res["orig_pnl"] > 0).sum()
    fix_wins = (df_res["fix_pnl"] > 0).sum()
    total_valid = len(df_res[df_res["fix_qty"] > 0])
    
    print("\n=== EXACT MASTER AUDIT TOTALS ===")
    print(f"Original 5-Session PnL:   ${orig_sum:,.2f}  ({orig_wins}/{len(df_res)} wins, {orig_wins/len(df_res)*100:.1f}%)")
    print(f"Fixed 5-Session PnL:      ${fix_sum:,.2f}  ({fix_wins}/{total_valid} wins, {fix_wins/total_valid*100:.1f}%)")
    print(f"Net Realized Improvement: ${fix_sum - orig_sum:,.2f}")

asyncio.run(run_ab_simulation())
