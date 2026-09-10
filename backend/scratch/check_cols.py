from app.data.store import DataStore

ds = DataStore()
bars = ds.get_bars("AAPL")
print(bars.df.columns if bars else "No bars")
