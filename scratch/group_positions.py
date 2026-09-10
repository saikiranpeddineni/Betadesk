import sqlite3
import json
import pandas as pd

conn = sqlite3.connect('data/alphadesk.db')
trades_df = pd.read_sql_query("SELECT * FROM trades WHERE exit_at LIKE '2026-09-08%'", conn)
orders_df = pd.read_sql_query("SELECT * FROM orders WHERE ts LIKE '2026-09-08%'", conn)

trades_records = []
for idx, r in trades_df.iterrows():
    p = json.loads(r['payload']) if r['payload'] else {}
    trades_records.append({**r.to_dict(), **p})
tdf = pd.DataFrame(trades_records)

orders_records = []
for idx, r in orders_df.iterrows():
    p = json.loads(r['payload']) if r['payload'] else {}
    orders_records.append({**r.to_dict(), **p})
odf = pd.DataFrame(orders_records)

print(f"Trades count: {len(tdf)}, Orders count: {len(odf)}")

# Group trades by symbol and entry_at to identify parent position
tdf['entry_at_dt'] = pd.to_datetime(tdf['entry_at'])
grouped = tdf.groupby(['symbol', 'entry_at', 'strategy', 'side'])

print(f"\nUnique Parent Positions Entered on 2026-09-08: {len(grouped)}")

positions_summary = []
for (sym, entry_time, strat, side), g in grouped:
    tot_qty = g['qty'].sum()
    tot_pnl = g['pnl'].sum()
    legs = len(g)
    entry_px = g['entry_price'].iloc[0]
    exit_reasons = " | ".join(g['exit_reason'].tolist())
    avg_r = g['r_multiple'].mean()
    min_exit = g['exit_at'].min()
    max_exit = g['exit_at'].max()
    dur = (pd.to_datetime(max_exit) - pd.to_datetime(entry_time)).total_seconds() / 60.0
    positions_summary.append({
        'symbol': sym,
        'side': side,
        'strategy': strat,
        'entry_at': entry_time,
        'legs': legs,
        'total_qty': tot_qty,
        'entry_price': entry_px,
        'total_pnl': tot_pnl,
        'avg_r': avg_r,
        'duration_min': dur,
        'exit_reasons': exit_reasons
    })

pdf = pd.DataFrame(positions_summary).sort_values('entry_at')
pdf.to_csv('scratch/positions_20260908.csv', index=False)

print("\n" + "="*80)
print(f"{'SYM':<6} {'SIDE':<5} {'STRATEGY':<15} {'LEGS':<5} {'QTY':<7} {'IN PX':<7} {'PNL ($)':<9} {'AVG R':<6} {'DUR(m)':<7} {'EXIT REASONS'}")
print("="*80)
for _, r in pdf.iterrows():
    print(f"{r['symbol']:<6} {r['side']:<5} {r['strategy']:<15} {r['legs']:<5} {r['total_qty']:<7.0f} {r['entry_price']:<7.2f} ${r['total_pnl']:>8.2f} {r['avg_r']:>5.2f}R {r['duration_min']:>6.1f}m {r['exit_reasons']}")
