import sqlite3
import pandas as pd

con = sqlite3.connect('data/bars_cache.db')

tickers = ['AAOI', 'AAPL', 'AEHL', 'ALMS', 'AMD', 'AMZN', 'ANF', 'ARCT', 'ASST', 'AVXL', 'AXON', 'BA', 'BHVN', 'BMNR', 'BNC', 'CIEN', 'CLYM', 'CNXC', 'CRDO', 'CRK', 'CRM', 'CRWD', 'CRWV', 'CYPH', 'DDOG', 'DKS', 'DYN', 'EAF', 'EIX', 'EOSE', 'EPRX', 'FIG', 'FRMI', 'FRVO', 'FWDI', 'GEMI', 'GLXY', 'GOLD', 'GPRK', 'GTLB', 'HOOD', 'HRL', 'IBIT', 'IE', 'IMTX', 'INTC', 'JOBY', 'LIDR', 'LUNR', 'MAIR', 'MARA', 'MDB', 'MEI', 'META', 'METC', 'MNSO', 'MRVL', 'MSFT', 'MSTR', 'MU', 'NBIS', 'NEOV', 'NIO', 'NOW', 'NUR', 'NVDA', 'OABI', 'OKTA', 'OPEN', 'PCG', 'PHVS', 'PRME', 'PURR', 'PYPL', 'QCOM', 'QFIN', 'RARE', 'RGTI', 'ROIV', 'RXRX', 'SAIL', 'SEI', 'SIG', 'SMCI', 'SMMT', 'SMR', 'SMTC', 'SNDK', 'SNOW', 'SOFI', 'SY', 'TBBK', 'TENX', 'TQQQ', 'TSLA', 'TYRA', 'XPEV', 'ZS']

cached_symbols = set([r[0] for r in con.cursor().execute("SELECT DISTINCT symbol FROM bars WHERE tf = '1Min'").fetchall()])

available = [t for t in tickers if t in cached_symbols]
missing = [t for t in tickers if t not in cached_symbols]

print(f"Total tickers requested: {len(tickers)}")
print(f"Available in bars_cache.db: {len(available)}")
print(f"Missing in bars_cache.db: {len(missing)} -> {missing}")

# Check date range for available tickers
if available:
    sample_df = pd.read_sql_query(
        f"SELECT symbol, count(*) as cnt, min(ts), max(ts) FROM bars WHERE tf = '1Min' AND symbol IN ({','.join(['?']*len(available))}) GROUP BY symbol",
        con, params=available
    )
    print("\nBar counts summary for available symbols:")
    print(sample_df.describe())
