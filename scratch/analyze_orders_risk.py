import sqlite3
import json
import pandas as pd

conn = sqlite3.connect('data/alphadesk.db')
orders_df = pd.read_sql_query("SELECT * FROM orders WHERE ts LIKE '2026-09-08%' ORDER BY ts ASC", conn)

order_list = []
for idx, r in orders_df.iterrows():
    p = json.loads(r['payload']) if r['payload'] else {}
    order_list.append({
        'ts': r['ts'],
        'symbol': p.get('symbol'),
        'side': p.get('side'),
        'qty': p.get('qty'),
        'order_type': p.get('order_type'),
        'filled_avg_price': p.get('filled_avg_price'),
        'stop_loss': p.get('stop_loss'),
        'take_profit': p.get('take_profit'),
        'strategy': p.get('strategy'),
        'reason': p.get('reason'),
        'leg': p.get('leg')
    })

odf = pd.DataFrame(order_list)

# Calculate planned dollar risk
odf['planned_risk_per_share'] = (odf['filled_avg_price'] - odf['stop_loss']).abs()
odf['planned_total_risk'] = odf['planned_risk_per_share'] * odf['qty']
odf['position_value'] = odf['filled_avg_price'] * odf['qty']

print("="*100)
print(f"{'TS':<20} {'SYM':<5} {'STRAT':<14} {'SIDE':<5} {'QTY':<7} {'PX':<7} {'SL':<7} {'TP':<7} {'RISK($)':<8} {'POS_VAL($)':<10} {'REASON'}")
print("="*100)
for idx, r in odf.iterrows():
    ts_short = r['ts'][11:19]
    print(f"{ts_short:<8} {r['symbol']:<5} {str(r['strategy']):<14} {r['side']:<5} {r['qty']:<7.0f} {r['filled_avg_price'] or 0:<7.2f} {r['stop_loss'] or 0:<7.2f} {r['take_profit'] or 0:<7.2f} ${r['planned_total_risk'] or 0:<7.2f} ${r['position_value'] or 0:<9.2f} {str(r['reason'])[:35]}")

odf.to_csv('scratch/orders_20260908_analyzed.csv', index=False)
