import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone, time, timedelta
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")
con_db = sqlite3.connect("data/alphadesk.db")
con_cache = sqlite3.connect("data/bars_cache.db")

query = """
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE exit_at LIKE '2026-09-01%'
ORDER BY exit_at
"""
rows = con_db.execute(query).fetchall()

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
    start_ms = start_s * 1000
    end_ms = end_s * 1000
    
    rows_c = con_cache.execute("""
        SELECT ts, open, high, low, close, volume 
        FROM bars 
        WHERE provider = 'alpaca' AND symbol = ? AND tf = '1Min'
          AND ((ts >= ? AND ts <= ?) OR (ts >= ? AND ts <= ?))
        ORDER BY ts
    """, (symbol.upper(), start_s, end_s, start_ms, end_ms)).fetchall()
    
    if len(rows_c) >= 50:
        cleaned = []
        for r in rows_c:
            ts_val = r[0]
            ts_sec = ts_val / 1000.0 if len(str(ts_val)) == 13 else float(ts_val)
            cleaned.append((ts_sec, r[1], r[2], r[3], r[4], r[5]))
        df = pd.DataFrame(cleaned, columns=["ts", "open", "high", "low", "close", "volume"])
        df["dt"] = pd.to_datetime(df["ts"], unit="s", utc=True)
        df.set_index("dt", inplace=True)
        bars_memory_cache[key] = df
        return df
    return pd.DataFrame()

async def compare_sept1():
    records = []
    for r in rows:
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
        except:
            realized_r = None

        try:
            if "T" in entry_at_str:
                dt_entry = datetime.fromisoformat(entry_at_str.replace("Z", "+00:00"))
            else:
                dt_entry = datetime.strptime(entry_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except:
            dt_entry = None

        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)

        # Let's calculate:
        # 1. Base PnL (as recorded)
        # 2. Unscaled New PnL (at orig_qty, testing rules without shrinking position)
        # 3. Scaled New PnL ($400 risk parity)

        # Rule check:
        is_blocked = False
        block_reason = ""

        if entry_time_val >= time(14, 0):
            is_blocked = True
            block_reason = "blocked_after_1400"
        elif strat == "orb" and (entry_time_val < time(9, 45) or entry_time_val > time(10, 30)):
            is_blocked = True
            block_reason = "orb_invalid_window"

        # Sizing:
        stop_dist = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            stop_dist = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            stop_dist = entry_p * 0.015
        if stop_dist <= 0:
            stop_dist = max(0.02, entry_p * 0.01)

        UNIT_RISK = 400.0
        scaled_qty = int(UNIT_RISK / stop_dist)
        if entry_p > 0:
            scaled_qty = min(scaled_qty, int(25000.0 / entry_p))
            if entry_p < 5.0:
                scaled_qty = min(scaled_qty, int(10000.0 / entry_p))
        if scaled_qty < 1: scaled_qty = 1.0

        if is_blocked:
            unscaled_pnl = 0.0
            scaled_pnl = 0.0
            status = block_reason
        else:
            # Trailing stop execution: allow runners beyond 2R!
            # If hit 1R -> lock BE (+0.1R)
            # If hit 1.5R -> lock +0.6R
            # If hit 2R -> trail stop at +1.0R, do NOT hard-exit!
            # If hit 3R -> trail stop at +2.0R!
            df_bars = await get_day_bars(sym, "2026-09-01")
            bars_trade = pd.DataFrame()
            if not df_bars.empty and dt_entry:
                bars_utc = df_bars.copy()
                if bars_utc.index.tz is None:
                    bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
                bars_trade = bars_utc[bars_utc.index >= dt_entry]

            if bars_trade.empty:
                unscaled_pnl = orig_pnl
                scaled_pnl = orig_pnl * (scaled_qty / orig_qty)
                status = "clean_scale"
            else:
                init_stop = entry_p - stop_dist if side == "long" else entry_p + stop_dist
                current_stop = init_stop
                peak_r = 0.0
                exit_price = exit_p

                for ts, bar in bars_trade.iterrows():
                    high = float(bar["high"])
                    low = float(bar["low"])

                    bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                    peak_r = max(peak_r, bar_mfe)

                    if peak_r >= 3.0:
                        t3 = entry_p + (2.0 * stop_dist * direction)
                        current_stop = max(current_stop, t3) if side == "long" else min(current_stop, t3)
                    elif peak_r >= 2.0:
                        t2 = entry_p + (1.0 * stop_dist * direction)
                        current_stop = max(current_stop, t2) if side == "long" else min(current_stop, t2)
                    elif peak_r >= 1.5:
                        t15 = entry_p + (0.6 * stop_dist * direction)
                        current_stop = max(current_stop, t15) if side == "long" else min(current_stop, t15)
                    elif peak_r >= 1.0:
                        t1 = entry_p + (0.1 * stop_dist * direction)
                        current_stop = max(current_stop, t1) if side == "long" else min(current_stop, t1)

                    # Stop breach
                    if side == "long" and low <= current_stop:
                        exit_price = current_stop
                        break
                    elif side == "short" and high >= current_stop:
                        exit_price = current_stop
                        break

                unscaled_pnl = round(orig_qty * (exit_price - entry_p) * direction, 2)
                scaled_pnl = round(scaled_qty * (exit_price - entry_p) * direction, 2)
                status = "trailing_ratchet_exit"

        records.append({
            "symbol": sym,
            "strategy": strat,
            "entry_et": dt_entry.astimezone(ET).strftime("%H:%M:%S") if dt_entry else "",
            "orig_qty": orig_qty,
            "scaled_qty": scaled_qty,
            "base_pnl": round(orig_pnl, 2),
            "unscaled_pnl": unscaled_pnl,
            "scaled_pnl": scaled_pnl,
            "status": status
        })

    df_comp = pd.DataFrame(records)
    print("=== SEPTEMBER 1 DETAILED THREE-WAY COMPARISON ===")
    print(df_comp[["symbol", "strategy", "entry_et", "orig_qty", "scaled_qty", "base_pnl", "unscaled_pnl", "scaled_pnl", "status"]].to_string(index=False))
    print("\n" + "="*80)
    print(f"Base P&L Total:      ${df_comp['base_pnl'].sum():.2f}")
    print(f"Unscaled New Rules:  ${df_comp['unscaled_pnl'].sum():.2f}")
    print(f"Scaled $400 Parity:  ${df_comp['scaled_pnl'].sum():.2f}")
    print("="*80)

import asyncio
asyncio.run(compare_sept1())
con_db.close()
con_cache.close()
