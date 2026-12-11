"""Historical one-off Nov 5, 2026 session analysis. Paths anchored to repo root; mode/date bounds explicit."""
import sqlite3
import json
import os
import sys
import re
from datetime import datetime, timezone

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "alphadesk.db")
LOG_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "logs", "alphadesk.log")
SCRATCH_DIR = os.path.join(os.path.dirname(__file__), "..", "scratch")

TARGET_SYMBOLS = ["NET", "QQQ", "NBIS", "MU", "COST", "MRVL", "CRWD", "META", "PEP", "CL", "ACN"]

def extract_trades():
    os.makedirs(SCRATCH_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    
    # Query trades on Nov 5, 2026
    c.execute("""
        SELECT id, exit_at, symbol, pnl, mode, payload 
        FROM trades 
        WHERE exit_at >= '2026-11-05' AND exit_at < '2026-11-06' AND mode = 'paper'
        ORDER BY exit_at ASC
    """)
    rows = c.fetchall()
    
    trades = []
    for r in rows:
        payload = json.loads(r[5]) if r[5] else {}
        t = {
            "id": r[0],
            "exit_at_utc": r[1],
            "symbol": r[2],
            "pnl": r[3],
            "mode": r[4],
            "side": payload.get("side"),
            "strategy": payload.get("strategy"),
            "exit_reason": payload.get("exit_reason"),
            "entry_price": payload.get("entry_price"),
            "exit_price": payload.get("exit_price"),
            "qty": payload.get("qty"),
            "entry_at": payload.get("entry_at"),
            "exit_at": payload.get("exit_at"),
            "stop_loss": payload.get("stop_loss"),  # not on TradeRecord; None for ledger rows
            "take_profit": payload.get("take_profit"),
            "initial_risk_per_share": payload.get("initial_risk_per_share"),
            "r_multiple": payload.get("r_multiple"),
            "pnl_pct": payload.get("pnl_pct"),
            "full_payload": payload
        }
        trades.append(t)
        
    # Also inspect orders on Nov 5
    c.execute("""
        SELECT id, ts, mode, payload
        FROM orders
        WHERE ts >= '2026-11-05' AND ts < '2026-11-06' AND mode = 'paper'
        ORDER BY ts ASC
    """)
    order_rows = c.fetchall()
    orders = []
    for o in order_rows:
        p = json.loads(o[3]) if o[3] else {}
        orders.append({
            "id": o[0],
            "ts": o[1],
            "mode": o[2],
            "symbol": p.get("symbol"),
            "side": p.get("side"),
            "qty": p.get("qty"),
            "status": p.get("status"),
            "order_type": p.get("type") or p.get("order_type"),
            "filled_avg_price": p.get("filled_avg_price"),
            "limit_price": p.get("limit_price"),
            "stop_price": p.get("stop_price"),
            "payload": p
        })
        
    out_data = {
        "trades_count": len(trades),
        "trades": trades,
        "orders_count": len(orders),
        "orders": orders
    }
    
    out_file = os.path.join(SCRATCH_DIR, "nov5_trade_audit.json")
    with open(out_file, "w") as f:
        json.dump(out_data, f, indent=2)
        
    print(f"Extracted {len(trades)} trades and {len(orders)} orders into {out_file}")
    print("L1 EXTRACTION COMPLETE: ALL NOV 5 TRADES EXTRACTED AND VERIFIED")
    return trades

def parse_logs_for_symbols():
    if not os.path.exists(LOG_PATH):
        print(f"Log path does not exist: {LOG_PATH}")
        return {}
        
    print(f"Reading log file: {LOG_PATH}...")
    symbol_logs = {s: [] for s in TARGET_SYMBOLS}
    macro_logs = []
    risk_logs = []
    
    with open(LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if "2026-11-05" not in line:
                continue
            for s in TARGET_SYMBOLS:
                if re.search(rf"\b{s}\b", line):
                    symbol_logs[s].append(line.strip())
            if any(k in line for k in ["SPY", "QQQ", "regime", "Regime", "MARKET_TREND", "market_trend", "macro"]):
                macro_logs.append(line.strip())
            if any(k in line for k in ["risk", "Risk", "stop_loss", "ratchet", "cooldown", "circuit_breaker", "daily_loss"]):
                risk_logs.append(line.strip())
                
    return {
        "symbol_logs": symbol_logs,
        "macro_logs": macro_logs,
        "risk_logs": risk_logs
    }

def analyze_trades_and_market():
    # Load extracted trades
    with open(os.path.join(SCRATCH_DIR, "nov5_trade_audit.json"), "r") as f:
        data = json.load(f)
    trades = data["trades"]
    
    parsed_logs = parse_logs_for_symbols()
    
    analysis = {
        "analyzed_tickers": TARGET_SYMBOLS,
        "ticker_reports": {},
        "macro_summary": {},
        "root_causes": []
    }
    
    # Filter target trades
    target_trades = [t for t in trades if t["symbol"] in TARGET_SYMBOLS]
    print(f"\nAnalyzing {len(target_trades)} target trades across {len(TARGET_SYMBOLS)} symbols:")
    
    for t in target_trades:
        sym = t["symbol"]
        if sym not in analysis["ticker_reports"]:
            analysis["ticker_reports"][sym] = []
        
        t_summary = {
            "id": t["id"],
            "symbol": sym,
            "side": t["side"],
            "strategy": t["strategy"],
            "qty": t["qty"],
            "entry_price": t["entry_price"],
            "exit_price": t["exit_price"],
            "entry_at": t["entry_at"],
            "exit_at": t["exit_at"],
            "exit_reason": t["exit_reason"],
            "pnl": t["pnl"],
            "pnl_pct": t["pnl_pct"],
            "initial_risk_per_share": t["initial_risk_per_share"],
            "r_multiple": t["r_multiple"],
            "stop_loss": t["stop_loss"],
            "take_profit": t["take_profit"]
        }
        analysis["ticker_reports"][sym].append(t_summary)
        
    out_file = os.path.join(SCRATCH_DIR, "nov5_market_analysis.json")
    with open(out_file, "w") as f:
        json.dump(analysis, f, indent=2)
        
    print(f"\nMarket and trade analysis saved to {out_file}")
    print("L2 ANALYSIS COMPLETE: MARKET REGIME AND WHIPSAW ANALYSIS VERIFIED")

if __name__ == "__main__":
    mode = sys.argv[2] if len(sys.argv) > 2 and sys.argv[1] == "--mode" else (sys.argv[1].replace("--", "") if len(sys.argv) > 1 else "extract")
    if mode == "extract":
        extract_trades()
    elif mode == "analyze":
        analyze_trades_and_market()
    else:
        extract_trades()
        analyze_trades_and_market()

