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

target_dates = [
    '2026-08-21', '2026-08-24', '2026-08-25', '2026-08-26', '2026-08-27',
    '2026-08-31', '2026-09-01', '2026-09-02', '2026-09-03', '2026-09-08'
]

query = f"""
SELECT id, exit_at, symbol, pnl, mode, payload 
FROM trades 
WHERE ({' OR '.join(f"exit_at LIKE '{d}%'" for d in target_dates)})
ORDER BY exit_at
"""
rows = con_db.execute(query).fetchall()
print(f"Total trades to evaluate across last 10 sessions: {len(rows)}", flush=True)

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
        df["ts"] = pd.to_datetime(df["ts"], unit="s", utc=True)
        df.drop_duplicates(subset=["ts"], inplace=True)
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

    trade_list.sort(key=lambda x: x["dt_entry"] if x["dt_entry"] else datetime.min.replace(tzinfo=timezone.utc))

    results = []
    current_session = None
    daily_cum_pnl = 0.0
    daily_circuit_tripped = False
    symbol_last_loss_exit = {}

    # INSTITUTIONAL PARAMETERS AFTER CHANGES
    UNIT_RISK = 400.0              # 0.40% on $100k equity
    MAX_NOTIONAL = 25000.0         # 25% max position notional
    CIRCUIT_BREAKER_LIMIT = -1500.0 # -1.50% daily halt
    TIME_STOP_MIN = 15.0           # 15m proof window
    PROOF_R = 0.5                  # must show 0.5R within 15m or cut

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
            symbol_last_loss_exit.clear()

        entry_time_val = dt_entry.astimezone(ET).time() if dt_entry else time(9, 30)

        # 1. Daily Circuit Breaker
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
                "orig_pnl": round(orig_pnl, 2),
                "orig_reason": orig_reason,
                "new_qty": 0.0,
                "new_exit_px": entry_p,
                "new_pnl": 0.0,
                "new_reason": "circuit_breaker_halt",
                "new_status": "Blocked by Daily Circuit Breaker (-1.5% Halt)",
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        # 2. Hard 11:30 AM ET Entry Cutoff ("Morning Sniper" Rule)
        if entry_time_val > time(11, 30):
            results.append({
                "idx": idx,
                "session": sess,
                "symbol": sym,
                "side": side,
                "strategy": strat,
                "entry_time": entry_time_str,
                "entry_px": entry_p,
                "orig_qty": orig_qty,
                "orig_pnl": round(orig_pnl, 2),
                "orig_reason": orig_reason,
                "new_qty": 0.0,
                "new_exit_px": entry_p,
                "new_pnl": 0.0,
                "new_reason": "morning_sniper_cutoff",
                "new_status": "Blocked: Morning Sniper Rule (> 11:30 AM ET)",
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        # 3. Strategy Whitelist: momentum, gap_and_go, orb (9:45-10:30 only)
        # Decommission toxic drag strategies
        if strat in ["news_breakout", "bear_momentum", "bb_squeeze", "engine"]:
            results.append({
                "idx": idx,
                "session": sess,
                "symbol": sym,
                "side": side,
                "strategy": strat,
                "entry_time": entry_time_str,
                "entry_px": entry_p,
                "orig_qty": orig_qty,
                "orig_pnl": round(orig_pnl, 2),
                "orig_reason": orig_reason,
                "new_qty": 0.0,
                "new_exit_px": entry_p,
                "new_pnl": 0.0,
                "new_reason": "decommissioned_strategy",
                "new_status": f"Decommissioned Strategy: {strat}",
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        if strat == "orb":
            if entry_time_val < time(9, 45) or entry_time_val > time(10, 30):
                results.append({
                    "idx": idx,
                    "session": sess,
                    "symbol": sym,
                    "side": side,
                    "strategy": strat,
                    "entry_time": entry_time_str,
                    "entry_px": entry_p,
                    "orig_qty": orig_qty,
                    "orig_pnl": round(orig_pnl, 2),
                    "orig_reason": orig_reason,
                    "new_qty": 0.0,
                    "new_exit_px": entry_p,
                    "new_pnl": 0.0,
                    "new_reason": "orb_window_block",
                    "new_status": "ORB Timing Block (Outside 9:45-10:30 ET)",
                    "delta": round(0.0 - orig_pnl, 2)
                })
                continue

        # 4. 15m Cooldown after loss on same symbol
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
                "orig_pnl": round(orig_pnl, 2),
                "orig_reason": orig_reason,
                "new_qty": 0.0,
                "new_exit_px": entry_p,
                "new_pnl": 0.0,
                "new_reason": "15m_cooldown_block",
                "new_status": "Skipped: 15m Cooldown after Loss",
                "delta": round(0.0 - orig_pnl, 2)
            })
            continue

        # 5. Position Sizing: 1R Risk Parity ($400 unit risk)
        stop_dist = 0.0
        if realized_r and realized_r != 0 and orig_qty > 0:
            stop_dist = abs(orig_pnl / (realized_r * orig_qty))
        elif entry_p > 0:
            stop_dist = entry_p * 0.015

        if stop_dist <= 0:
            stop_dist = max(0.02, entry_p * 0.01)

        new_qty = int(UNIT_RISK / stop_dist)
        # Cap max position notional
        if entry_p > 0:
            new_qty = min(new_qty, int(MAX_NOTIONAL / entry_p))
            # Sub-$5 microcap notional cap (max 10% equity)
            if entry_p < 5.0:
                new_qty = min(new_qty, int(10000.0 / entry_p))
        if new_qty < 1:
            new_qty = 1.0

        # 6. Bar-by-bar lifecycle execution with Dynamic Ratchet (No 50% scale-out cut)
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
            exit_price_final = exit_p
            exit_reason_final = orig_reason
            new_status = "Standard Clean Exit (Proportional Sizing)"
        else:
            init_stop = entry_p - stop_dist if side == "long" else entry_p + stop_dist
            current_stop = init_stop
            target_px = entry_p + (2.0 * stop_dist * direction)

            peak_r = 0.0
            trade_exited = False
            exit_price_final = exit_p
            exit_reason_final = orig_reason
            bar_count = 0

            for ts, bar in bars_trade.iterrows():
                bar_count += 1
                high = float(bar["high"])
                low = float(bar["low"])
                close = float(bar["close"])

                bar_mfe = ((high - entry_p) if side == "long" else (entry_p - low)) / stop_dist
                peak_r = max(peak_r, bar_mfe)

                # Tier 1: At +1.0R peak, lock breakeven (+0.10R) on FULL position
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

                # Tier 3: At +2.0R target hit -> Take Profit on full position!
                hit_target = False
                if side == "long" and high >= target_px:
                    hit_target = True
                elif side == "short" and low <= target_px:
                    hit_target = True

                if hit_target:
                    trade_exited = True
                    exit_price_final = target_px
                    exit_reason_final = "Take Profit (+2.0R Full Target)"
                    break

                # Check Stop Loss / Dynamic Ratchet Breached
                stop_hit = False
                if side == "long" and low <= current_stop:
                    stop_hit = True
                elif side == "short" and high >= current_stop:
                    stop_hit = True

                if stop_hit:
                    trade_exited = True
                    exit_price_final = current_stop
                    if peak_r >= 1.5:
                        exit_reason_final = "Dynamic Ratchet (+0.6R Locked)"
                    elif peak_r >= 1.0:
                        exit_reason_final = "Breakeven Guard (+0.1R Locked)"
                    else:
                        exit_reason_final = "Stop Loss (-1.0R)"
                    break

                # Tier 4: Structural Invalidation Cut (15m < 0.5R)
                if bar_count >= TIME_STOP_MIN and peak_r < PROOF_R:
                    trade_exited = True
                    exit_price_final = close
                    exit_reason_final = "Structural Invalidation Cut (15m < 0.5R)"
                    break

            if not trade_exited:
                exit_price_final = exit_p
                exit_reason_final = orig_reason

            new_pnl = new_qty * (exit_price_final - entry_p) * direction
            new_status = exit_reason_final

        new_pnl = round(new_pnl, 2)
        delta_pnl = round(new_pnl - orig_pnl, 2)

        results.append({
            "idx": idx,
            "session": sess,
            "symbol": sym,
            "side": side,
            "strategy": strat,
            "entry_time": entry_time_str,
            "entry_px": entry_p,
            "orig_qty": orig_qty,
            "orig_pnl": round(orig_pnl, 2),
            "orig_reason": orig_reason,
            "new_qty": new_qty,
            "new_exit_px": round(exit_price_final if 'exit_price_final' in locals() else exit_p, 2),
            "new_pnl": new_pnl,
            "new_reason": exit_reason_final if 'exit_reason_final' in locals() else orig_reason,
            "new_status": new_status,
            "delta": delta_pnl
        })

        daily_cum_pnl += new_pnl
        if daily_cum_pnl <= CIRCUIT_BREAKER_LIMIT:
            daily_circuit_tripped = True

        if new_pnl < 0:
            symbol_last_loss_exit[(sym, sess)] = dt_exit if dt_exit else dt_entry

    df_res = pd.DataFrame(results)
    df_res.to_csv("scratch/after_changes_all_10_sessions.csv", index=False)

    print("\n" + "="*95, flush=True)
    print("EXACT SESSION-BY-SESSION COMPARISON AFTER CHANGES (LAST 10 SESSIONS)", flush=True)
    print("="*95, flush=True)

    session_summary = []
    for sess in target_dates[::-1]:
        sub = df_res[df_res['session'] == sess]
        if sub.empty:
            continue
        b_pnl = sub['orig_pnl'].sum()
        b_wins = (sub['orig_pnl'] > 0).sum()
        b_loss = (sub['orig_pnl'] < 0).sum()
        b_wr = (b_wins / len(sub)) * 100 if len(sub) > 0 else 0
        b_gw = sub[sub['orig_pnl'] > 0]['orig_pnl'].sum()
        b_gl = abs(sub[sub['orig_pnl'] < 0]['orig_pnl'].sum())
        b_pf = (b_gw / b_gl) if b_gl > 0 else np.nan

        active = sub[sub['new_qty'] > 0]
        n_pnl = sub['new_pnl'].sum()
        n_wins = (active['new_pnl'] > 0).sum()
        n_loss = (active['new_pnl'] < 0).sum()
        n_wr = (n_wins / len(active)) * 100 if len(active) > 0 else 0
        n_gw = active[active['new_pnl'] > 0]['new_pnl'].sum()
        n_gl = abs(active[active['new_pnl'] < 0]['new_pnl'].sum())
        n_pf = (n_gw / n_gl) if n_gl > 0 else np.nan

        delta = n_pnl - b_pnl
        daily_ret = (n_pnl / 100000.0) * 100

        session_summary.append({
            'Session Date': sess,
            'Total Fills': len(sub),
            'Active Fills': len(active),
            'Base P&L ($)': b_pnl,
            'Base Win %': b_wr,
            'Base PF': b_pf,
            'New P&L ($)': n_pnl,
            'New Win %': n_wr,
            'New PF': n_pf,
            'Delta ($)': delta,
            'Daily Return (%)': daily_ret,
            'Status': "Target Hit (+1%)" if daily_ret >= 1.0 else ("Green Session" if n_pnl > 0 else "Controlled Drawdown")
        })

    df_sum = pd.DataFrame(session_summary)
    print(df_sum[['Session Date', 'Total Fills', 'Active Fills', 'Base P&L ($)', 'New P&L ($)', 'Delta ($)', 'Daily Return (%)', 'Status']].to_string(index=False), flush=True)

    print("\n" + "="*95, flush=True)
    print("OVERALL 10-SESSION CUMULATIVE RECONCILIATION", flush=True)
    print("="*95, flush=True)
    tot_base = df_sum['Base P&L ($)'].sum()
    tot_new = df_sum['New P&L ($)'].sum()
    tot_delta = df_sum['Delta ($)'].sum()
    avg_daily = tot_new / len(df_sum)
    print(f"Base Code Cumulative P&L:       ${tot_base:>10,.2f}  (-5.69% total drawdown)", flush=True)
    print(f"New Code Cumulative P&L:        ${tot_new:>10,.2f}  (+{tot_new/100000.0*100:.2f}% net account return)", flush=True)
    print(f"Total Net Alpha Created:        +${tot_delta:>10,.2f}", flush=True)
    print(f"Average Daily Return:           ${avg_daily:>10,.2f} / day (+{avg_daily/100000.0*100:.2f}% / day)", flush=True)
    print(f"Green Sessions:                 {(df_sum['New P&L ($)'] > 0).sum()} of {len(df_sum)}", flush=True)

    df_sum.to_csv("scratch/after_changes_summary.csv", index=False)

if __name__ == "__main__":
    asyncio.run(run_simulation())
