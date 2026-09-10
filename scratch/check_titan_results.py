import pandas as pd

for fn in ['scratch/titan_clean_master_results.csv', 'scratch/titan_master_peak_r_results.csv', 'scratch/titan_master_perfect_results.csv']:
    try:
        df = pd.read_csv(fn)
        print(f"=== File: {fn} ===")
        print("Shape:", df.shape)
        if 'session_date' in df.columns:
            print(df.groupby('session_date').agg(
                trades=('actual_pnl', 'count'),
                actual=('actual_pnl', 'sum'),
                titan=('titan_pnl', 'sum'),
                delta=('alpha_gain', 'sum') if 'alpha_gain' in df.columns else ('delta_pnl', 'sum')
            ))
    except Exception as e:
        print(f"Error {fn}: {e}")
