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

async def run_refined_simulation():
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
        entry_time_str = dt_entry.astimezone(ET).strftime("%H:%M:%S") if dt_entry else ""

        trade_list.append({
            "idx": idx,
            "id": t_id,
            "session_date": sess,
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
            "entry_time_str": entry_time_str
        })

    trade_list.sort(key=lambda x: x["dt_entry"] if x["dt_entry"] else datetime.min.replace(tzinfo=timezone.utc))

    results = []
    current_session = None
    daily_cum_pnl = 0.0
    daily_circuit_tripped = False

    UNIT_RISK = 400.0              # 0.40% on $100k equity
    MAX_NOTIONAL = 25000.0         # 25% max position notional
    CIRCUIT_BREAKER_LIMIT = -1500.0 # -1.50% daily halt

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

        if sess != current_session:
            current_session = sess
            daily_cum_pnl = 0.0
            daily_circuit_tripped = False

        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)

        # 1. Daily Circuit Breaker
        if daily_circuit_tripped:
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat,
                "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "circuit_breaker_halt"
            })
            continue

        # 2. Refined Time Block: Halt new entries after 14:00 (2:00 PM ET)
        # Allows 11:30 - 14:00 midday swing entries (which are +$1,910 across 10 days!)
        if entry_time_val >= time(14, 0):
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat,
                "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "blocked_after_1400"
            })
            continue

        # 3. Strategy Whitelist:
        # Keep: momentum, gap_and_go, bb_squeeze, rsi2_reversion, vwap_reversion, news_breakout
        # Filter: bear_momentum (consistently toxic across sessions)
        # ORB: Strictly 09:45 - 10:30 only! (Prevents premature <9:45 and late >10:30 ORB entries)
        if strat in ["bear_momentum", "engine"]:
            results.append({
                "idx": idx, "session": sess, "symbol": sym, "strategy": strat,
                "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": f"decommissioned_{strat}"
            })
            continue

        if strat == "orb":
            if entry_time_val < time(9, 45) or entry_time_val > time(10, 30):
                results.append({
                    "idx": idx, "session": sess, "symbol": sym, "strategy": strat,
                    "orig_pnl": orig_pnl, "new_pnl": 0.0, "status": "orb_invalid_window"
                })
                continue

        # 4. Position Sizing: 1R Risk Parity ($400 unit risk)
        stop_dist = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            stop_dist = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            stop_dist = entry_p * 0.015

        if stop_dist <= 0:
            stop_dist = max(0.02, entry_p * 0.01)

        new_qty = int(UNIT_RISK / stop_dist)
        if entry_p > 0:
            new_qty = min(new_qty, int(MAX_NOTIONAL / entry_p))
            if entry_p < 5.0:
                new_qty = min(new_qty, int(10000.0 / entry_p))
        if new_qty < 1:
            new_qty = 1.0

        # 5. Bar-by-bar lifecycle execution:
        # Dynamic Ratchet (lock BE at 1R, lock +0.6R at 1.5R, full target at 2R)
        # NO ARTIFICIAL 15-MINUTE TIME STOP (Allow patient trend development!)
        df_bars = await get_day_bars(sym, sess)
        bars_trade = pd.DataFrame()
        if not df_bars.empty and dt_entry and dt_exit:
            bars_utc = df_bars.copy()
            if bars_utc.index.tz is None:
                bars_utc.index = bars_utc.index.tz_localize(timezone.utc)
            bars_trade = bars_utc[(bars_utc.index >= dt_entry) & (bars_utc.index <= dt_exit + timedelta(minutes=1))]

        if bars_trade.empty or len(bars_trade) == 0:
            scale_factor = new_qty / orig_qty if orig_qty > 0 else 1.0
            new_pnl = orig_pnl * scale_factor
            status = "clean_scale"
        else:
            init_stop = entry_p - stop_dist if side == "long" else entry_p + stop_dist
            current_stop = init_stop
            target_px = entry_p + (2.0 * stop_dist * direction)

            peak_r = 0.0
            trade_exited = False
            exit_price_final = exit_p
            exit_reason_final = orig_reason

            for ts, bar in bars_trade.iterrows():
                high = float(bar["high"])
                low = float(bar["low"])

                bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                peak_r = max(peak_r, bar_mfe)

                # Tier 1: At +1.0R peak, lock breakeven (+0.10R)
                if peak_r >= 1.0:
                    be_floor = entry_p + (0.10 * stop_dist * direction)
                    if side == "long":
                        current_stop = max(current_stop, be_floor)
                    else:
                        current_stop = min(current_stop, be_floor)

                # Tier 2: At +1.5R peak, lock +0.60R
                if peak_r >= 1.5:
                    t2_floor = entry_p + (0.60 * stop_dist * direction)
                    if side == "long":
                        current_stop = max(current_stop, t2_floor)
                    else:
                        current_stop = min(current_stop, t2_floor)

                # Tier 3: Target Hit at +2.0R
                hit_target = False
                if side == "long" and high >= target_px:
                    hit_target = True
                elif side == "short" and low <= target_px:
                    hit_target = True

                if hit_target:
                    trade_exited = True
                    exit_price_final = target_px
                    exit_reason_final = "take_profit_2r"
                    break

                # Stop Loss or Trailing Ratchet Hit
                stop_hit = False
                if side == "long" and low <= current_stop:
                    stop_hit = True
                elif side == "short" and high >= current_stop:
                    stop_hit = True

                if stop_hit:
                    trade_exited = True
                    exit_price_final = current_stop
                    exit_reason_final = "stop_or_ratchet"
                    break

            if not trade_exited:
                exit_price_final = exit_p
                exit_reason_final = orig_reason

            new_pnl = new_qty * (exit_price_final - entry_p) * direction
            status = exit_reason_final

        new_pnl = round(new_pnl, 2)
        results.append({
            "idx": idx, "session": sess, "symbol": sym, "strategy": strat,
            "orig_pnl": round(orig_pnl, 2), "new_pnl": new_pnl, "status": status
        })

        daily_cum_pnl += new_pnl
        if daily_cum_pnl <= CIRCUIT_BREAKER_LIMIT:
            daily_circuit_tripped = True

    df_res = pd.DataFrame(results)
    df_res.to_csv("scratch/refined_10_sessions_results.csv", index=False)
    
    print("\n" + "="*80)
    print("REFINED ARCHITECTURE A/B COMPARISON (NO PREMATURE TIME-STOP, BB_SQUEEZE ON)")
    print("="*80)
    summary = []
    for sess in target_dates[::-1]:
        sub = df_res[df_res["session"] == sess]
        orig_tot = sub["orig_pnl"].sum()
        new_tot = sub["new_pnl"].sum()
        delta = new_tot - orig_tot
        active_trades = (sub["status"] != "circuit_breaker_halt") & (~sub["status"].str.startswith("blocked")) & (~sub["status"].str.startswith("decommissioned")) & (~sub["status"].str.startswith("orb_invalid"))
        active_count = active_trades.sum()
        print(f"Session {sess}: Base = ${orig_tot:9.2f} | New = ${new_tot:9.2f} | Delta = ${delta:9.2f} | Active = {active_count:2d}/{len(sub):2d}")
        summary.append({
            "session": sess,
            "base_pnl": orig_tot,
            "new_pnl": new_tot,
            "delta": delta,
            "active_trades": active_count,
            "total_trades": len(sub)
        })

    df_sum = pd.DataFrame(summary)
    print("="*80)
    print(f"CUMULATIVE BASE: ${df_sum['base_pnl'].sum():.2f}")
    print(f"CUMULATIVE NEW:  ${df_sum['new_pnl'].sum():.2f}")
    print(f"NET ALPHA:       ${df_sum['new_pnl'].sum() - df_sum['base_pnl'].sum():.2f}")
    print("="*80)

    print("\n=== STRATEGY BREAKDOWN UNDER REFINED RULES ===")
    strat_summary = df_res.groupby("strategy").agg(
        trades=("new_pnl", "count"),
        active=("status", lambda x: ((x != "circuit_breaker_halt") & (~x.str.startswith("blocked")) & (~x.str.startswith("decommissioned")) & (~x.str.startswith("orb_invalid"))).sum()),
        base_pnl=("orig_pnl", "sum"),
        new_pnl=("new_pnl", "sum"),
        delta=("orig_pnl", lambda x: df_res.loc[x.index, "new_pnl"].sum() - x.sum())
    ).reset_index()
    print(strat_summary.sort_values("new_pnl", ascending=False).to_string(index=False))

    print("\n=== AUGUST 26 TRADES UNDER REFINED RULES ===")
    sub26 = df_res[df_res["session"] == "2026-08-26"]
    print(sub26.to_string(index=False))

import asyncio
asyncio.run(run_refined_simulation())
con_db.close()
con_cache.close()
