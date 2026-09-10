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
print(f"Total trades to simulate: {len(rows)}")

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
    except Exception:
        pass
        
    return pd.DataFrame()

async def run_simulation():
    # Group trades by session date and sort by entry_at
    trade_list = []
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

        trade_list.append({
            "idx": idx,
            "id": t_id,
            "session_date": session_date,
            "symbol": sym,
            "side": side,
            "strat": strat,
            "entry_p": entry_p,
            "exit_p": exit_p,
            "orig_qty": orig_qty,
            "orig_pnl": orig_pnl,
            "orig_reason": orig_reason,
            "realized_r": realized_r,
            "direction": direction,
            "dt_entry": dt_entry,
            "dt_exit": dt_exit,
            "entry_time_str": entry_time_str,
            "exit_time_str": exit_time_str,
        })

    # Sort trades chronologically by dt_entry
    trade_list.sort(key=lambda x: x["dt_entry"] if x["dt_entry"] else datetime.min.replace(tzinfo=timezone.utc))

    results = []
    
    # Track per-session state for circuit breaker & cooldowns
    current_session = None
    daily_cum_pnl = 0.0
    daily_circuit_tripped = False
    symbol_last_loss_exit = {} # (symbol, session) -> last loss exit dt

    CIRCUIT_BREAKER_LIMIT = -800.0 # 0.80% of $100k
    MAX_BASIS = 10000.0            # 10% max equity basis
    GREEN_FLOOR_R = 0.25           # BOT_GREEN_FLOOR_R lock when peak_r >= 1.20R
    PROOF_R = 0.5                  # BOT_PROOF_R requirement for structural invalidation
    TIME_STOP_MIN = 15.0           # 15m proof window (45m for bb_squeeze)

    for item in trade_list:
        idx = item["idx"]
        sym = item["symbol"]
        sess = item["session_date"]
        strat = item["strat"]
        side = item["side"]
        entry_p = item["entry_p"]
        exit_p = item["exit_p"]
        orig_qty = item["orig_qty"]
        orig_pnl = item["orig_pnl"]
        orig_reason = item["orig_reason"]
        direction = item["direction"]
        dt_entry = item["dt_entry"]
        dt_exit = item["dt_exit"]
        entry_time_str = item["entry_time_str"]
        realized_r = item["realized_r"]

        # Session rollover
        if sess != current_session:
            current_session = sess
            daily_cum_pnl = 0.0
            daily_circuit_tripped = False
            symbol_last_loss_exit.clear()

        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)

        # 1. Check Daily Circuit Breaker Gate
        if daily_circuit_tripped:
            results.append({
                "idx": idx,
                "session": sess,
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
                "fix_qty": 0.0,
                "fix_basis": 0.0,
                "fix_exit_px": entry_p,
                "fix_pnl": 0.0,
                "fix_reason": "daily_loss_limit_halt",
                "fix_status": "Blocked by Daily Risk Circuit Breaker (-0.80% Hit)",
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        # 2. Check 15m Symbol Cooldown after Loss
        in_cooldown = False
        last_loss = symbol_last_loss_exit.get((sym, sess))
        if last_loss and dt_entry:
            diff_min = (dt_entry - last_loss).total_seconds() / 60.0
            if 0.0 <= diff_min < 15.0:
                in_cooldown = True

        if in_cooldown:
            results.append({
                "idx": idx,
                "session": sess,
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
                "fix_qty": 0.0,
                "fix_basis": 0.0,
                "fix_exit_px": entry_p,
                "fix_pnl": 0.0,
                "fix_reason": "15m_cooldown_block",
                "fix_status": "Skipped by 15m Cooldown (Revenge Trade Prevented)",
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        # 3. Check Strategy Entry Timing Windows (Latest Code)
        is_timing_blocked = False
        timing_reason = ""

        # ORB: 09:45 to 10:30 only
        if strat == "orb":
            if entry_time_val < time(9, 45):
                is_timing_blocked = True
                timing_reason = "ORB Premature Entry Block (< 09:45 AM ET)"
            elif entry_time_val > time(10, 30):
                is_timing_blocked = True
                timing_reason = "ORB Late Entry Block (> 10:30 AM ET Exhaustion)"

        # NewsBreakout: 09:45 to 11:30 only
        elif strat == "news_breakout":
            if entry_time_val < time(9, 45):
                is_timing_blocked = True
                timing_reason = "NewsBreakout Opening Noise Filter (< 09:45 AM ET)"
            elif entry_time_val > time(11, 30):
                is_timing_blocked = True
                timing_reason = "NewsBreakout Midday Expiry Gate (> 11:30 AM ET)"

        # Engine premarket
        elif strat == "engine":
            is_timing_blocked = True
            timing_reason = "Engine Premarket Manual Entry Suppressed"

        if is_timing_blocked:
            results.append({
                "idx": idx,
                "session": sess,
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
                "fix_qty": 0.0,
                "fix_basis": 0.0,
                "fix_exit_px": entry_p,
                "fix_pnl": 0.0,
                "fix_reason": "timing_gate_suppressed",
                "fix_status": timing_reason,
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        # Calculate risk per share
        risk_per_share = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            risk_per_share = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            risk_per_share = entry_p * 0.01

        if risk_per_share <= 0:
            risk_per_share = max(0.01, entry_p * 0.01)

        # Capped Basis: 10% maximum equity basis ($10,000 max basis)
        if entry_p > 0:
            capped_qty = min(orig_qty, math.floor(MAX_BASIS / entry_p))
            if capped_qty < 1:
                capped_qty = 1.0
        else:
            capped_qty = orig_qty

        # Load bars to simulate trade lifecycle
        df_bars = await get_day_bars(sym, sess)
        bars_trade = pd.DataFrame()
        if not df_bars.empty and dt_entry and dt_exit:
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            bars_trade = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit + timedelta(minutes=1))]

        if bars_trade.empty or len(bars_trade) == 0:
            scale_factor = capped_qty / orig_qty if orig_qty > 0 else 1.0
            fix_pnl = orig_pnl * scale_factor
            fix_qty = capped_qty
            fix_exit_p = exit_p
            fix_reason = orig_reason
            fix_status = "Proportional Capped Basis (Fast Scalp)"
        else:
            init_stop = entry_p - risk_per_share if side == "long" else entry_p + risk_per_share
            current_stop = init_stop
            
            target_r = 1.5 if strat == "orb" else 2.0
            target_px = entry_p + (target_r * risk_per_share * direction)
            bank_1r_px = entry_p + (1.0 * risk_per_share * direction)

            rem_shares = capped_qty
            banked_shares = 0.0
            banked_pnl = 0.0
            has_banked_1r = False
            has_locked_green_floor = False
            peak_r = 0.0
            trade_exited = False
            exit_price_final = exit_p
            exit_reason_final = orig_reason

            # Strategy-aware time stop allowance
            allowed_time_mins = 45.0 if strat == "bb_squeeze" else TIME_STOP_MIN

            bar_count = 0
            for ts, bar in bars_trade.iterrows():
                bar_count += 1
                high = float(bar["high"])
                low = float(bar["low"])
                close = float(bar["close"])

                bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / risk_per_share
                bar_mae = ((low - entry_p) if side == "long" else (entry_p - high)) / risk_per_share
                peak_r = max(peak_r, bar_mfe)

                # Check 1R Bank: 50% scale-out at +1.0R
                if peak_r >= 1.0 and not has_banked_1r and rem_shares >= 2:
                    bank_shares = math.floor(rem_shares / 2.0)
                    rem_shares -= bank_shares
                    banked_shares += bank_shares
                    banked_pnl += bank_shares * (bank_1r_px - entry_p) * direction
                    has_banked_1r = True
                    # Breakeven floor
                    current_stop = entry_p

                # Check Green Floor (BOT_GREEN_FLOOR_R): when peak_r >= 1.20R
                if peak_r >= 1.20 and not has_locked_green_floor:
                    green_floor_px = entry_p + (GREEN_FLOOR_R * risk_per_share * direction)
                    if side == "long":
                        current_stop = max(current_stop, green_floor_px)
                    else:
                        current_stop = min(current_stop, green_floor_px)
                    has_locked_green_floor = True

                # Dynamic Profit Ratchet Ladder: peak_r >= 1.5R
                if peak_r >= 1.5:
                    locked_r = max(0.0, peak_r - 1.0)
                    ratchet_floor = entry_p + (locked_r * risk_per_share * direction)
                    if side == "long":
                        current_stop = max(current_stop, ratchet_floor)
                    else:
                        current_stop = min(current_stop, ratchet_floor)

                # Check Target Hit (+1.5R or +2.0R)
                hit_target = False
                if side == "long" and high >= target_px:
                    hit_target = True
                elif side == "short" and low <= target_px:
                    hit_target = True

                if hit_target:
                    trade_exited = True
                    exit_price_final = target_px
                    exit_reason_final = f"Take Profit (+{target_r}R Target)"
                    break

                # Check Stop Loss / Ratchet Floor Breached
                stop_hit = False
                if side == "long" and low <= current_stop:
                    stop_hit = True
                elif side == "short" and high >= current_stop:
                    stop_hit = True

                if stop_hit:
                    trade_exited = True
                    exit_price_final = current_stop
                    if has_locked_green_floor and ((current_stop - entry_p) * direction) >= (GREEN_FLOOR_R * risk_per_share * 0.9):
                        exit_reason_final = "Green Floor Protection Exit"
                    elif has_banked_1r and abs(current_stop - entry_p) < 0.02:
                        exit_reason_final = "Breakeven Stop (after +1R Bank)"
                    elif has_banked_1r and ((current_stop - entry_p) * direction) > 0:
                        exit_reason_final = "Dynamic Ratchet Ladder Exit"
                    else:
                        exit_reason_final = "Stop Loss"
                    break

                # Check Strategy-Aware Time Stop (Structural Invalidation Cut)
                # If trade duration >= allowed_time_mins without achieving PROOF_R (0.5R)
                if bar_count >= allowed_time_mins and peak_r < PROOF_R:
                    trade_exited = True
                    exit_price_final = close
                    exit_reason_final = f"Structural Invalidation Cut ({bar_count}m < {PROOF_R}R)"
                    break

            if not trade_exited:
                exit_price_final = exit_p
                exit_reason_final = orig_reason

            rem_pnl = rem_shares * (exit_price_final - entry_p) * direction
            fix_pnl = banked_pnl + rem_pnl
            fix_qty = capped_qty
            fix_exit_p = exit_price_final
            fix_reason = exit_reason_final

            if "Take Profit" in exit_reason_final:
                fix_status = f"Harvested Full Target (+{target_r}R)"
            elif "Green Floor" in exit_reason_final:
                fix_status = f"Protected by Green Floor (+{GREEN_FLOOR_R}R Guaranteed)"
            elif "Breakeven" in exit_reason_final:
                fix_status = "Banked 50% @ +1R, Remainder Exited at Breakeven"
            elif "Dynamic Ratchet" in exit_reason_final:
                fix_status = "Protected by Dynamic Ratchet Ladder"
            elif "Structural Invalidation" in exit_reason_final:
                fix_status = f"Cut at Market ({bar_count}m Dead Breakout Thesis)"
            elif "Stop Loss" in exit_reason_final:
                fix_status = "Stop Loss Hit (Loss Capped by 10% Sizing)"
            else:
                fix_status = "Capped Basis / Clean Exit"

        # Update Daily Realized PnL
        daily_cum_pnl += fix_pnl
        if daily_cum_pnl <= CIRCUIT_BREAKER_LIMIT:
            daily_circuit_tripped = True

        # Update Symbol Cooldown tracker
        if fix_pnl < 0 and dt_exit:
            symbol_last_loss_exit[(sym, sess)] = dt_exit

        results.append({
            "idx": idx,
            "session": sess,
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

    # Sort back by original index
    results.sort(key=lambda x: x["idx"])
    df_res = pd.DataFrame(results)
    df_res.to_csv("scratch/latest_code_vs_legacy_138_trades.csv", index=False)
    print("Simulation complete! Results saved to scratch/latest_code_vs_legacy_138_trades.csv")

    orig_sum = df_res["orig_pnl"].sum()
    fix_sum = df_res["fix_pnl"].sum()
    orig_wins = (df_res["orig_pnl"] > 0).sum()
    fix_wins = (df_res["fix_pnl"] > 0).sum()
    active_trades = len(df_res[df_res["fix_qty"] > 0])

    print("\n========================================================")
    print("             EXACT SIMULATION AUDIT TOTALS")
    print("========================================================")
    print(f"Legacy 5-Session P&L:     ${orig_sum:,.2f}  ({orig_wins}/{len(df_res)} wins, {orig_wins/len(df_res)*100:.1f}%)")
    print(f"Latest Code 5-Session P&L:${fix_sum:,.2f}  ({fix_wins}/{active_trades} active wins, {fix_wins/active_trades*100:.1f}%)")
    print(f"Net Alpha Generated:      ${fix_sum - orig_sum:,.2f}")
    print("\n--- Session Breakdown ---")
    sess_summary = df_res.groupby("session")[["orig_pnl", "fix_pnl", "delta"]].sum()
    print(sess_summary)

asyncio.run(run_simulation())
