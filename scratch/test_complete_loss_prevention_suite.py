import sqlite3
import json
import pandas as pd
from datetime import datetime, timezone, time, timedelta
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")
con_db = sqlite3.connect("data/alphadesk.db")
con_cache = sqlite3.connect("data/bars_cache.db")

target_dates = [
    "2026-09-08", "2026-09-03", "2026-09-02", "2026-09-01", "2026-08-31",
    "2026-08-27", "2026-08-26", "2026-08-25", "2026-08-24", "2026-08-21"
]

query = f"""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE ({' OR '.join(f"exit_at LIKE '{d}%'" for d in target_dates)})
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

async def run_suite_simulation():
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
        except:
            realized_r = None

        try:
            if "T" in entry_at_str:
                dt_entry = datetime.fromisoformat(entry_at_str.replace("Z", "+00:00"))
            else:
                dt_entry = datetime.strptime(entry_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except:
            dt_entry = None

        try:
            if "T" in exit_at_str:
                dt_exit = datetime.fromisoformat(exit_at_str.replace("Z", "+00:00"))
            else:
                dt_exit = datetime.strptime(exit_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except:
            dt_exit = None

        sess = dt_entry.astimezone(ET).strftime("%Y-%m-%d") if dt_entry else exit_at_str[:10]
        trade_list.append({
            "idx": idx, "sess": sess, "sym": sym, "strat": strat, "side": side,
            "entry_p": entry_p, "exit_p": exit_p, "orig_qty": orig_qty,
            "orig_pnl": orig_pnl, "realized_r": realized_r, "direction": direction,
            "dt_entry": dt_entry, "dt_exit": dt_exit
        })

    # Compare:
    # 1. Base Realized P&L
    # 2. Refined Model (What we have now)
    # 3. Institutional Loss-Protected Model (Layered defense)

    results_base = []
    results_current = []
    results_protected = []
    details_protected = []

    for item in trade_list:
        sym = item["sym"]
        sess = item["sess"]
        strat = item["strat"]
        side = item["side"]
        entry_p = item["entry_p"]
        exit_p = item["exit_p"]
        orig_qty = item["orig_qty"]
        orig_pnl = item["orig_pnl"]
        direction = item["direction"]
        realized_r = item["realized_r"]
        dt_entry = item["dt_entry"]
        dt_exit = item["dt_exit"]

        results_base.append({"sess": sess, "pnl": orig_pnl})

        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)
        
        # Standard filter: 14:00 cutoff, decommission bear_momentum/engine, valid ORB
        if entry_time_val >= time(14, 0) or strat in ["bear_momentum", "engine"]:
            results_current.append({"sess": sess, "pnl": 0.0})
            results_protected.append({"sess": sess, "pnl": 0.0})
            continue

        if strat == "orb" and (entry_time_val < time(9, 45) or entry_time_val > time(10, 30)):
            results_current.append({"sess": sess, "pnl": 0.0})
            results_protected.append({"sess": sess, "pnl": 0.0})
            continue

        # Stop distance
        stop_dist = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            stop_dist = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            stop_dist = entry_p * 0.015
        if stop_dist <= 0:
            stop_dist = max(0.02, entry_p * 0.01)

        # Pull bars
        df_bars = await get_day_bars(sym, sess)
        bars_trade = pd.DataFrame()
        if not df_bars.empty and dt_entry and dt_exit:
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            bars_trade = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit + timedelta(minutes=1))]

        # --- CURRENT MODEL SIMULATION ---
        UNIT_RISK = 400.0
        qty_curr = int(UNIT_RISK / stop_dist)
        if entry_p > 0:
            qty_curr = min(qty_curr, int(25000.0 / entry_p))
            if entry_p < 5.0:
                qty_curr = min(qty_curr, int(10000.0 / entry_p))
        if qty_curr < 1: qty_curr = 1.0

        if bars_trade.empty:
            pnl_curr = orig_pnl * (qty_curr / orig_qty) if orig_qty > 0 else 0.0
        else:
            init_stop_c = entry_p - stop_dist if side == "long" else entry_p + stop_dist
            curr_stop_c = init_stop_c
            target_px_c = entry_p + (2.0 * stop_dist * direction)
            peak_r_c = 0.0
            exit_px_c = exit_p

            for ts, bar in bars_trade.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])
                mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                peak_r_c = max(peak_r_c, mfe)
                if peak_r_c >= 1.5:
                    t2 = entry_p + (0.6 * stop_dist * direction)
                    curr_stop_c = max(curr_stop_c, t2) if side == "long" else min(curr_stop_c, t2)
                elif peak_r_c >= 1.0:
                    t1 = entry_p + (0.1 * stop_dist * direction)
                    curr_stop_c = max(curr_stop_c, t1) if side == "long" else min(curr_stop_c, t1)
                
                if (side == "long" and high >= target_px_c) or (side == "short" and low <= target_px_c):
                    exit_px_c = target_px_c; break
                if (side == "long" and low <= curr_stop_c) or (side == "short" and high >= curr_stop_c):
                    exit_px_c = curr_stop_c; break

            pnl_curr = qty_curr * (exit_px_c - entry_p) * direction
        results_current.append({"sess": sess, "pnl": round(pnl_curr, 2)})

        # --- INSTITUTIONAL LOSS-PROTECTED MODEL ---
        # 1. Penny Stock Floor: filter sub-$3 garbage
        if entry_p < 3.0:
            results_protected.append({"sess": sess, "pnl": 0.0})
            continue

        # 2. Anti-Chase Max Stop Distance Gate: reject if stop_dist > 2.0% of price
        stop_pct = (stop_dist / entry_p) * 100.0 if entry_p > 0 else 0.0
        if stop_pct > 2.0:
            # Over-extended setup!
            results_protected.append({"sess": sess, "pnl": 0.0})
            continue

        # 3. Dynamic Notional Cap:
        # $3-$15: max $12,000 notional (12%)
        # $15-$50: max $15,000 notional (15%)
        # >$50: max $20,000 notional (20%)
        if entry_p < 15.0:
            max_notional_p = 12000.0
        elif entry_p <= 50.0:
            max_notional_p = 15000.0
        else:
            max_notional_p = 20000.0

        # Strict Dollar Risk Parity: max $350 risk
        qty_prot = int(350.0 / stop_dist)
        if entry_p > 0:
            qty_prot = min(qty_prot, int(max_notional_p / entry_p))
        if qty_prot < 1: qty_prot = 1.0

        # 4. Calibrated Price Stop Cap: min(-1.0R, -1.50% price move)
        init_stop_p = entry_p - stop_dist if side == "long" else entry_p + stop_dist
        cap_stop_p = entry_p * (1.0 - 0.015) if side == "long" else entry_p * (1.0 + 0.015)
        if side == "long":
            init_stop_p = max(init_stop_p, cap_stop_p)
        else:
            init_stop_p = min(init_stop_p, cap_stop_p)

        if bars_trade.empty:
            pnl_prot = orig_pnl * (qty_prot / orig_qty) if orig_qty > 0 else 0.0
        else:
            curr_stop_p = init_stop_p
            target_px_p = entry_p + (2.0 * stop_dist * direction)
            peak_r_p = 0.0
            exit_px_p = exit_p

            for ts, bar in bars_trade.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])
                mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                peak_r_p = max(peak_r_p, mfe)
                if peak_r_p >= 1.5:
                    t2 = entry_p + (0.6 * stop_dist * direction)
                    curr_stop_p = max(curr_stop_p, t2) if side == "long" else min(curr_stop_p, t2)
                elif peak_r_p >= 1.0:
                    t1 = entry_p + (0.1 * stop_dist * direction)
                    curr_stop_p = max(curr_stop_p, t1) if side == "long" else min(curr_stop_p, t1)
                
                if (side == "long" and high >= target_px_p) or (side == "short" and low <= target_px_p):
                    exit_px_p = target_px_p; break
                if (side == "long" and low <= curr_stop_p) or (side == "short" and high >= curr_stop_p):
                    exit_px_p = curr_stop_p; break

            pnl_prot = qty_prot * (exit_px_p - entry_p) * direction

        pnl_prot = round(pnl_prot, 2)
        results_protected.append({"sess": sess, "pnl": pnl_prot})
        details_protected.append({
            "sess": sess, "sym": sym, "strat": strat, "entry_p": entry_p,
            "orig_pnl": orig_pnl, "pnl_curr": round(pnl_curr, 2), "pnl_prot": pnl_prot
        })

    df_b = pd.DataFrame(results_base)
    df_c = pd.DataFrame(results_current)
    df_p = pd.DataFrame(results_protected)

    print("="*90)
    print("10-SESSION CUMULATIVE COMPARISON: LOSS-PROTECTED ARCHITECTURE VS BASE")
    print("="*90)
    
    sess_summary = []
    for s in target_dates[::-1]:
        b_val = df_b[df_b["sess"] == s]["pnl"].sum()
        c_val = df_c[df_c["sess"] == s]["pnl"].sum()
        p_val = df_p[df_p["sess"] == s]["pnl"].sum()
        sess_summary.append({
            "Session": s,
            "Base P&L": round(b_val, 2),
            "Current New P&L": round(c_val, 2),
            "Loss-Protected P&L": round(p_val, 2),
            "Delta vs Base": round(p_val - b_val, 2)
        })

    df_summary = pd.DataFrame(sess_summary)
    print(df_summary.to_string(index=False))

    print("="*90)
    print(f"CUMULATIVE BASE P&L:           ${df_summary['Base P&L'].sum():9.2f}")
    print(f"CUMULATIVE CURRENT NEW P&L:    ${df_summary['Current New P&L'].sum():9.2f}")
    print(f"CUMULATIVE LOSS-PROTECTED P&L: ${df_summary['Loss-Protected P&L'].sum():9.2f}")
    print(f"TOTAL NET ALPHA CREATED:       ${df_summary['Loss-Protected P&L'].sum() - df_summary['Base P&L'].sum():9.2f}")
    print("="*90)

    # Check maximum single trade loss under Loss-Protected Model:
    df_det = pd.DataFrame(details_protected)
    print(f"\nLargest single-trade loss in Base:           ${df_b['pnl'].min():.2f}")
    print(f"Largest single-trade loss in Loss-Protected: ${df_det['pnl_prot'].min():.2f}")
    print(f"Count of trades losing > -$350 in Base:           {(df_b['pnl'] < -350).sum()}")
    print(f"Count of trades losing > -$350 in Loss-Protected: {(df_det['pnl_prot'] < -350).sum()}")

import asyncio
asyncio.run(run_suite_simulation())
con_db.close()
con_cache.close()
