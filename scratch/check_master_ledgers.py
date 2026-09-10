import os
import pandas as pd

files_to_check = [
    'scratch/all_15_sessions_exact_master_ledger.csv',
    'scratch/titan_15_sessions_exact_master_ledger.csv',
    'scratch/bars_15_sessions.parquet'
]

for f in files_to_check:
    if os.path.exists(f):
        print(f"=== File: {f} ===")
        if f.endswith('.csv'):
            df = pd.read_csv(f)
            print("Shape:", df.shape)
            print("Columns:", df.columns.tolist()[:15])
            if 'date' in df.columns:
                print("Dates:", df['date'].unique())
            elif 'entry_at' in df.columns:
                print("Dates:", df['entry_at'].str[:10].unique())
        elif f.endswith('.parquet'):
            df = pd.read_parquet(f)
            print("Shape:", df.shape)
            print("Columns:", df.columns.tolist())
            if 'date' in df.columns:
                print("Dates:", df['date'].unique())
            elif 'ts' in df.columns:
                print("TS min/max:", df['ts'].min(), df['ts'].max())
            elif df.index.name or isinstance(df.index, pd.DatetimeIndex):
                print("Index min/max:", df.index.min(), df.index.max())
