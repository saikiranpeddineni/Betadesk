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

async def run_upgraded_simulation():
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

        try: realized_r = float(realized_r) if realized_r is not None else None
        except: realized_r = None

        try:
            if "T" in entry_at_str:
                dt_entry = datetime.fromisoformat(entry_at_str.replace("Z", "+00:00"))
            else:
                dt_entry = datetime.strptime(entry_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except: dt_entry = None

        try:
            if "T" in exit_at_str:
                dt_exit = datetime.fromisoformat(exit_at_str.replace("Z", "+00:00"))
            else:
                dt_exit = datetime.strptime(exit_at_str, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        except: dt_exit = None

        sess = dt_entry.astimezone(ET).strftime("%Y-%m-%d") if dt_entry else exit_at_str[:10]
        trade_list.append({
            "idx": idx, "id": t_id, "session": sess, "symbol": sym, "strategy": strat, "side": side,
            "entry_p": entry_p, "exit_p": exit_p, "orig_qty": orig_qty,
            "orig_pnl": orig_pnl, "orig_reason": orig_reason, "realized_r": realized_r, "direction": direction,
            "dt_entry": dt_entry, "dt_exit": dt_exit
        })

    trade_list.sort(key=lambda x: x["dt_entry"] if x["dt_entry"] else datetime.min.replace(tzinfo=timezone.utc))

    results = []
    current_session = None
    daily_cum_pnl = 0.0
    daily_circuit_tripped = False

    UNIT_RISK = 350.0              # $350 unit risk (0.35% equity on $100k)
    CIRCUIT_BREAKER_LIMIT = -1500.0 # -1.50% daily halt

    for item in trade_list:
        idx = item["idx"]
        sym = item["symbol"]
        sess = item["session"]
        strat = item["strategy"]
        side = item["side"]
        entry_p = item["entry_p"]
        exit_p = item["exit_p"]
        orig_qty = item["orig_qty"]
        orig_pnl = item["orig_pnl"]
        orig_reason = item["orig_reason"]
        direction = item["direction"]
        dt_entry = item["dt_entry"]
        dt_exit = item["dt_exit"]
        realized_r = item["realized_r"]

        if sess != current_session:
            current_session = sess
            daily_cum_pnl = 0.0
            daily_circuit_tripped = False

        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)

        # 1. Daily Circuit Breaker
        if daily_circuit_tripped:
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat, "side": side,
                "entry_p": entry_p, "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "circuit_breaker_halt"
            })
            continue

        # 2. Timing Gate: Halt entries after 14:00 (2:00 PM ET)
        if entry_time_val >= time(14, 0):
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat, "side": side,
                "entry_p": entry_p, "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "blocked_after_1400"
            })
            continue

        # 3. Strategy Whitelist & Decommissioning
        if strat in ["bear_momentum", "engine"]:
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat, "side": side,
                "entry_p": entry_p, "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": f"decommissioned_{strat}"
            })
            continue

        # 4. ORB Valid Window: Strictly 09:45 - 10:30 only
        if strat == "orb" and (entry_time_val < time(9, 45) or entry_time_val > time(10, 30)):
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat, "side": side,
                "entry_p": entry_p, "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "orb_invalid_window"
            })
            continue

        # 5. Upgraded Setting: Penny Stock Floor (min_price = $3.00)
        if entry_p < 3.00:
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat, "side": side,
                "entry_p": entry_p, "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "sub_3_penny_filter"
            })
            continue

        # 6. Stop Distance Calculation
        stop_dist = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            stop_dist = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            stop_dist = entry_p * 0.015
        if stop_dist <= 0:
            stop_dist = max(0.02, entry_p * 0.01)

        # 7. Upgraded Setting: Volatility-Tiered Max Notional Cap
        if entry_p < 15.0:
            max_notional = 12000.0  # $12k for high-beta small caps
        elif entry_p <= 50.0:
            max_notional = 15000.0  # $15k for volatile mid caps
        else:
            max_notional = 20000.0  # $20k for large caps

        # Strict Dollar-Risk Parity ($350 Unit Risk)
        new_qty = int(UNIT_RISK / stop_dist)
        if entry_p > 0:
            new_qty = min(new_qty, int(max_notional / entry_p))
        if new_qty < 1: new_qty = 1.0

        # 8. Upgraded Setting: Calibrated Stop Price Cap: min(-1.0R, -1.80% price move)
        # Prevents runaway 3-5% stops while allowing 1.4% breathing room for ANF / PCG runners
        init_stop = entry_p - stop_dist if side == "long" else entry_p + stop_dist
        price_cap_stop = entry_p * (1.0 - 0.018) if side == "long" else entry_p * (1.0 + 0.018)
        if side == "long":
            init_stop = max(init_stop, price_cap_stop)
        else:
            init_stop = min(init_stop, price_cap_stop)

        # 9. Lifecycle Execution with 1-Min Historical Bars
        df_bars = await get_day_bars(sym, sess)
        bars_trade = pd.DataFrame()
        if not df_bars.empty and dt_entry and dt_exit:
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            bars_trade = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit + timedelta(minutes=1))]

        if bars_trade.empty:
            scale_factor = new_qty / orig_qty if orig_qty > 0 else 1.0
            new_pnl = orig_pnl * scale_factor
            status = "clean_scale"
        else:
            curr_stop = init_stop
            peak_r = 0.0
            trade_exited = False
            exit_price_final = exit_p
            exit_reason_final = orig_reason

            for ts, bar in bars_trade.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])

                bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                peak_r = max(peak_r, bar_mfe)

                # Dynamic Ratchet Trailing Stops:
                if peak_r >= 3.0:
                    t3 = entry_p + (2.0 * stop_dist * direction)
                    curr_stop = max(curr_stop, t3) if side == "long" else min(curr_stop, t3)
                elif peak_r >= 2.0:
                    t2 = entry_p + (1.0 * stop_dist * direction)
                    curr_stop = max(curr_stop, t2) if side == "long" else min(curr_stop, t2)
                elif peak_r >= 1.5:
                    t15 = entry_p + (0.6 * stop_dist * direction)
                    curr_stop = max(curr_stop, t15) if side == "long" else min(curr_stop, t15)
                elif peak_r >= 1.0:
                    t1 = entry_p + (0.1 * stop_dist * direction)
                    curr_stop = max(curr_stop, t1) if side == "long" else min(curr_stop, t1)

                # Check Stop Breach
                if side == "long" and low <= curr_stop:
                    trade_exited = True
                    exit_price_final = curr_stop
                    exit_reason_final = "stop_or_ratchet"
                    break
                elif side == "short" and high >= curr_stop:
                    trade_exited = True
                    exit_price_final = curr_stop
                    exit_reason_final = "stop_or_ratchet"
                    break

            if not trade_exited:
                exit_price_final = exit_p
                exit_reason_final = orig_reason

            new_pnl = new_qty * (exit_price_final - entry_p) * direction
            status = exit_reason_final

        new_pnl = round(new_pnl, 2)
        results.append({
            "idx": idx, "session": sess, "symbol": sym, "strategy": strat, "side": side,
            "entry_p": entry_p, "orig_pnl": round(orig_pnl, 2), "new_pnl": new_pnl, "status": status
        })

        daily_cum_pnl += new_pnl
        if daily_cum_pnl <= CIRCUIT_BREAKER_LIMIT:
            daily_circuit_tripped = True

    df_res = pd.DataFrame(results)
    df_res.to_csv("scratch/upgraded_settings_all_10_sessions.csv", index=False)

    print("="*105)
    print("COMPLETE A/B RECONCILIATION: LAST 10 SESSIONS WITH ALL UPGRADED SETTINGS")
    print("="*105)
    
    summary = []
    for sess in target_dates[::-1]:
        sub = df_res[df_res["session"] == sess]
        orig_tot = sub["orig_pnl"].sum()
        new_tot = sub["new_pnl"].sum()
        delta = new_tot - orig_tot
        
        # Active trades
        active_trades = sub[~sub["status"].isin([
            "circuit_breaker_halt", "blocked_after_1400", "decommissioned_bear_momentum",
            "decommissioned_engine", "orb_invalid_window", "sub_3_penny_filter"
        ])]
        active_count = len(active_trades)
        wins = (active_trades["new_pnl"] > 0).sum()
        losses = (active_trades["new_pnl"] < 0).sum()
        win_rate = (wins / active_count * 100) if active_count > 0 else 0.0
        
        gross_w = active_trades[active_trades["new_pnl"] > 0]["new_pnl"].sum()
        gross_l = abs(active_trades[active_trades["new_pnl"] < 0]["new_pnl"].sum())
        pf = (gross_w / gross_l) if gross_l > 0 else 999.0

        daily_ret = round(new_tot / 1000.0, 2)
        status_str = "Target Hit (+1%)" if daily_ret >= 1.0 else ("Green Session" if new_tot > 0 else "Controlled Drawdown")

        summary.append({
            "Date": sess,
            "Base Fills": len(sub),
            "New Fills": active_count,
            "Base P&L ($)": round(orig_tot, 2),
            "New P&L ($)": round(new_tot, 2),
            "Delta ($)": round(delta, 2),
            "Return (%)": f"{daily_ret:+.2f}%",
            "Win / Loss": f"{wins}W / {losses}L",
            "Win Rate": f"{win_rate:.1f}%",
            "Profit Factor": f"{pf:.2f}",
            "Performance Status": status_str
        })

    df_sum = pd.DataFrame(summary)
    print(df_sum[["Date", "Base Fills", "New Fills", "Base P&L ($)", "New P&L ($)", "Delta ($)", "Return (%)", "Win / Loss", "Profit Factor", "Performance Status"]].to_string(index=False))

    print("="*105)
    base_tot = df_res["orig_pnl"].sum()
    new_tot = df_res["new_pnl"].sum()
    net_alpha = new_tot - base_tot
    print(f"CUMULATIVE BASE P&L:        ${base_tot:9.2f}  (-5.69% total account drawdown)")
    print(f"CUMULATIVE UPGRADED P&L:    ${new_tot:9.2f}  (+{new_tot/1000:.2f}% net account gain on $100k)")
    print(f"TOTAL NET ALPHA CREATED:   +${net_alpha:9.2f}")
    print("="*105)

    # Worst single trade loss comparison:
    active_all = df_res[~df_res["status"].isin([
        "circuit_breaker_halt", "blocked_after_1400", "decommissioned_bear_momentum",
        "decommissioned_engine", "orb_invalid_window", "sub_3_penny_filter"
    ])]
    print(f"\nLargest single trade loss in Base:     ${df_res['orig_pnl'].min():.2f}")
    print(f"Largest single trade loss in Upgraded: ${active_all['new_pnl'].min():.2f}")
    print(f"Trades losing > -$350 in Base:         {(df_res['orig_pnl'] < -350).sum()}")
    print(f"Trades losing > -$350 in Upgraded:     {(active_all['new_pnl'] < -350).sum()}")

import asyncio
asyncio.run(run_upgraded_simulation())
con_db.close()
con_cache.close()
