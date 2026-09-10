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

async def run_stop_loss_study():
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
            "idx": idx,
            "sess": sess,
            "sym": sym,
            "strat": strat,
            "side": side,
            "entry_p": entry_p,
            "exit_p": exit_p,
            "orig_qty": orig_qty,
            "orig_pnl": orig_pnl,
            "realized_r": realized_r,
            "direction": direction,
            "dt_entry": dt_entry,
            "dt_exit": dt_exit
        })

    # Test 3 models across all historical trades:
    # Model A: Baseline -1.0R stop loss
    # Model B: Proposed min(-1.0R, -1.0% price move)
    # Model C: Volatility cap min(-1.0R, -1.5% price move)
    # Model D: Volatility cap min(-1.0R, -2.0% price move)

    results_A = []
    results_B = []
    results_C = []
    results_D = []
    premature_exits_B = []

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

        # Basic filter (skip trades after 14:00 or invalid ORB)
        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)
        if entry_time_val >= time(14, 0):
            continue
        if strat == "orb" and (entry_time_val < time(9, 45) or entry_time_val > time(10, 30)):
            continue
        if strat in ["bear_momentum", "engine"]:
            continue

        stop_dist = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            stop_dist = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            stop_dist = entry_p * 0.015
        if stop_dist <= 0:
            stop_dist = max(0.02, entry_p * 0.01)

        UNIT_RISK = 400.0
        qty = int(UNIT_RISK / stop_dist)
        if entry_p > 0:
            qty = min(qty, int(25000.0 / entry_p))
            if entry_p < 5.0:
                qty = min(qty, int(10000.0 / entry_p))
        if qty < 1: qty = 1.0

        # Pull bars
        df_bars = await get_day_bars(sym, sess)
        bars_trade = pd.DataFrame()
        if not df_bars.empty and dt_entry and dt_exit:
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            bars_trade = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit + timedelta(minutes=1))]

        if bars_trade.empty:
            pnl_base = orig_pnl * (qty / orig_qty) if orig_qty > 0 else 0.0
            results_A.append(pnl_base)
            results_B.append(pnl_base)
            results_C.append(pnl_base)
            results_D.append(pnl_base)
            continue

        # Simulate execution under different stop models
        def simulate_trade(max_price_pct_loss=None):
            init_stop = entry_p - stop_dist if side == "long" else entry_p + stop_dist
            
            # If max_price_pct_loss is set, cap the stop distance
            if max_price_pct_loss is not None:
                pct_stop = entry_p * (1.0 - max_price_pct_loss) if side == "long" else entry_p * (1.0 + max_price_pct_loss)
                # whichever reaches earlier (tighter stop)
                if side == "long":
                    init_stop = max(init_stop, pct_stop)
                else:
                    init_stop = min(init_stop, pct_stop)

            current_stop = init_stop
            peak_r = 0.0
            max_adverse_pct = 0.0
            exit_px = exit_p

            for ts, bar in bars_trade.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])

                bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                bar_mae_pct = ((entry_p - low) if side == "long" else (high - entry_p)) / entry_p * 100
                peak_r = max(peak_r, bar_mfe)
                max_adverse_pct = max(max_adverse_pct, bar_mae_pct)

                # Ratchet rules
                if peak_r >= 1.5:
                    t2 = entry_p + (0.6 * stop_dist * direction)
                    current_stop = max(current_stop, t2) if side == "long" else min(current_stop, t2)
                elif peak_r >= 1.0:
                    t1 = entry_p + (0.1 * stop_dist * direction)
                    current_stop = max(current_stop, t1) if side == "long" else min(current_stop, t1)

                # Check Stop Breach
                if side == "long" and low <= current_stop:
                    exit_px = current_stop
                    break
                elif side == "short" and high >= current_stop:
                    exit_px = current_stop
                    break

            trade_pnl = qty * (exit_px - entry_p) * direction
            return trade_pnl, peak_r, max_adverse_pct

        pnl_A, peak_A, mae_A = simulate_trade(max_price_pct_loss=None)
        pnl_B, peak_B, mae_B = simulate_trade(max_price_pct_loss=0.010) # 1.0% cap
        pnl_C, peak_C, mae_C = simulate_trade(max_price_pct_loss=0.015) # 1.5% cap
        pnl_D, peak_D, mae_D = simulate_trade(max_price_pct_loss=0.020) # 2.0% cap

        results_A.append(pnl_A)
        results_B.append(pnl_B)
        results_C.append(pnl_C)
        results_D.append(pnl_D)

        # Check if Model B caused a premature exit on a winner!
        if pnl_A > 50.0 and pnl_B < 0:
            premature_exits_B.append({
                "session": sess,
                "sym": sym,
                "strat": strat,
                "entry_p": entry_p,
                "pnl_baseline": round(pnl_A, 2),
                "pnl_1pct_cut": round(pnl_B, 2),
                "peak_r": round(peak_A, 2),
                "mae_pct": round(mae_A, 2)
            })

    s_A = pd.Series(results_A)
    s_B = pd.Series(results_B)
    s_C = pd.Series(results_C)
    s_D = pd.Series(results_D)

    print("="*85)
    print("10-SESSION QUANTITATIVE STUDY: IMPACT OF HARD PRICE STOP LOSS CAPS")
    print("="*85)
    
    models = [
        ("Model A: Baseline -1.0R (No Price Cap)", s_A),
        ("Model B: min(-1.0R, -1.0% Price Move)", s_B),
        ("Model C: min(-1.0R, -1.5% Price Move)", s_C),
        ("Model D: min(-1.0R, -2.0% Price Move)", s_D),
    ]
    
    for name, s in models:
        total_pnl = s.sum()
        wins = (s > 0).sum()
        losses = (s < 0).sum()
        win_rate = (wins / len(s)) * 100 if len(s) > 0 else 0
        gross_win = s[s > 0].sum()
        gross_loss = abs(s[s < 0].sum())
        pf = gross_win / gross_loss if gross_loss > 0 else 999.0
        avg_trade = s.mean()
        print(f"{name:42s} | P&L: ${total_pnl:8.2f} | WinRate: {win_rate:4.1f}% | PF: {pf:4.2f} | Avg: ${avg_trade:5.2f}")

    print("\n" + "="*85)
    print(f"PREMATURE PANIC EXITS UNDER MODEL B (-1.0% Price Cap): {len(premature_exits_B)} Winning Trades Killed!")
    print("="*85)
    df_prem = pd.DataFrame(premature_exits_B)
    if not df_prem.empty:
        print(df_prem.to_string(index=False))

import asyncio
asyncio.run(run_stop_loss_study())
con_db.close()
con_cache.close()
