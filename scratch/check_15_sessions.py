import pandas as pd

df = pd.read_csv('scratch/all_15_sessions_exact_master_ledger.csv')
print("Total rows:", len(df))
print("Session dates in CSV:", df['session_date'].unique())

session_summary = df.groupby('session_date').agg(
    trades=('actual_pnl', 'count'),
    actual_pnl=('actual_pnl', 'sum'),
    titan_pnl=('titan_pnl', 'sum'),
    delta_pnl=('delta_pnl', 'sum')
).reset_index()

print("\n=== Session Summary in all_15_sessions_exact_master_ledger.csv ===")
print(session_summary.to_string(index=False))
