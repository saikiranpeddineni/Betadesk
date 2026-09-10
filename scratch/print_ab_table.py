import pandas as pd

df = pd.read_csv('scratch/ab_comparison_trade_by_trade.csv')
pd.set_option('display.max_columns', 15)
pd.set_option('display.width', 1000)

print(df[['trade_num', 'symbol', 'strategy', 'side', 'a_qty', 'a_pnl', 'a_r', 'peak_r', 'b_pnl', 'b_r', 'delta_pnl', 'b_action']].to_string())
