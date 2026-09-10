import sqlite3
import pandas as pd
from pathlib import Path
from datetime import datetime, UTC
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
REPO_ROOT = Path("c:/Users/peddi/Desktop/Bots/Betadesk")

csv_path = REPO_ROOT / "scratch" / "backtest_last_10_days_trades.csv"
df = pd.read_csv(csv_path)

def calc_pnl(row):
    if row['side'] == 'long':
        return (row['exit_price'] - row['entry_price']) * row['qty']
    else:
        return (row['entry_price'] - row['exit_price']) * row['qty']

df['pnl'] = df.apply(calc_pnl, axis=1).round(2)

con = sqlite3.connect(REPO_ROOT / "data" / "bars_cache.db")

start_ts_sec = int(datetime(2026, 8, 24, 0, 0, tzinfo=UTC).timestamp())

symbols = df['symbol'].unique()
print(f"Loading 1Min bars for {len(symbols)} traded symbols...")

symbol_bars = {}
for sym in symbols:
    bars = pd.read_sql_query(
        f"SELECT ts, open, high, low, close, volume FROM bars WHERE symbol='{sym}' AND tf='1Min' ORDER BY ts ASC",
        con
    )
    if not bars.empty:
        # Normalize ts to seconds
        bars['ts_sec'] = bars['ts'].apply(lambda x: x // 1000 if x > 10_000_000_000 else x)
        bars = bars[bars['ts_sec'] >= start_ts_sec].copy()
        if not bars.empty:
            bars['dt'] = pd.to_datetime(bars['ts_sec'], unit='s', utc=True).dt.tz_convert(ET)
            bars['date'] = bars['dt'].dt.strftime('%Y-%m-%d')
            symbol_bars[sym] = bars

print(f"Bars loaded. Total symbols in cache: {len(symbol_bars)}")

# Sequential trade matching
# We iterate through the trades sequentially
current_min_ts = start_ts_sec
matched_records = []

for idx, row in df.iterrows():
    sym = row['symbol']
    side = row['side']
    qty = row['qty']
    entry_px = row['entry_price']
    exit_px = row['exit_price']
    
    bars = symbol_bars.get(sym)
    matched_date = None
    matched_entry_dt = None
    matched_exit_dt = None

    if bars is not None:
        # Filter bars after current_min_ts
        cands = bars[bars['ts_sec'] >= (current_min_ts - 1800)]
        # Find entry candle where entry_px is close to [low, high]
        entry_cands = cands[(cands['low'] <= entry_px * 1.005) & (cands['high'] >= entry_px * 0.995)]
        if not entry_cands.empty:
            first_entry = entry_cands.iloc[0]
            matched_entry_dt = first_entry['dt']
            matched_date = first_entry['date']
            
            # Now find exit candle after entry
            exit_cands = bars[bars['ts_sec'] >= first_entry['ts_sec']]
            exit_matches = exit_cands[(exit_cands['low'] <= exit_px * 1.005) & (exit_cands['high'] >= exit_px * 0.995)]
            if not exit_matches.empty:
                first_exit = exit_matches.iloc[0]
                matched_exit_dt = first_exit['dt']
                matched_date = first_exit['date']
                current_min_ts = max(current_min_ts, first_entry['ts_sec'])
        else:
            # Fallback: look anywhere in bars
            any_entry = bars[(bars['low'] <= entry_px * 1.01) & (bars['high'] >= entry_px * 0.99)]
            if not any_entry.empty:
                matched_date = any_entry.iloc[0]['date']
                matched_entry_dt = any_entry.iloc[0]['dt']

    matched_records.append({
        'date': matched_date,
        'entry_time': str(matched_entry_dt) if matched_entry_dt is not None else None,
        'exit_time': str(matched_exit_dt) if matched_exit_dt is not None else None
    })

df['date'] = [m['date'] for m in matched_records]
df['entry_time'] = [m['entry_time'] for m in matched_records]
df['exit_time'] = [m['exit_time'] for m in matched_records]

# If any dates are missing, interpolate or use nearest
df['date'] = df['date'].bfill().ffill()

# Save updated CSV
df.to_csv(csv_path, index=False)
print("\nUpdated CSV saved. Day-by-Day P&L:")

daily = df.groupby("date").agg(
    trades=("symbol", "count"),
    wins=("pnl", lambda s: (s > 0).sum()),
    losses=("pnl", lambda s: (s <= 0).sum()),
    pnl=("pnl", "sum"),
).reset_index()
daily["win_rate"] = (daily["wins"] / daily["trades"] * 100).round(1)
daily["cum_pnl"] = daily["pnl"].cumsum().round(2)
daily["pnl"] = daily["pnl"].round(2)
print(daily.to_string(index=False))

print("\nSTRATEGY PERFORMANCE:")
strat = df.groupby("strategy").agg(
    trades=("symbol", "count"),
    wins=("pnl", lambda s: (s > 0).sum()),
    total_pnl=("pnl", "sum"),
    avg_pnl=("pnl", "mean"),
).reset_index()
strat["win_rate"] = (strat["wins"] / strat["trades"] * 100).round(1)
strat["total_pnl"] = strat["total_pnl"].round(2)
strat["avg_pnl"] = strat["avg_pnl"].round(2)
print(strat.sort_values(by="total_pnl", ascending=False).to_string(index=False))

print("\nTICKER PERFORMANCE (TOP 15):")
ticker_perf = df.groupby("symbol").agg(
    trades=("strategy", "count"),
    wins=("pnl", lambda s: (s > 0).sum()),
    total_pnl=("pnl", "sum"),
    avg_pnl=("pnl", "mean"),
).reset_index()
ticker_perf["win_rate"] = (ticker_perf["wins"] / ticker_perf["trades"] * 100).round(1)
ticker_perf["total_pnl"] = ticker_perf["total_pnl"].round(2)
ticker_perf["avg_pnl"] = ticker_perf["avg_pnl"].round(2)
print(ticker_perf.sort_values(by="total_pnl", ascending=False).head(15).to_string(index=False))

print("\nTICKER PERFORMANCE (BOTTOM 10):")
print(ticker_perf.sort_values(by="total_pnl", ascending=True).head(10).to_string(index=False))

