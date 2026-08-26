import sqlite3, json
con = sqlite3.connect(r"data/alphadesk.db")
row = con.execute("SELECT summary, payload FROM backtest_runs WHERE id LIKE '03799b0c93c4%'").fetchone()
s = json.loads(row[0])
print("SUMMARY KEYS:", sorted(s.keys()))
print(json.dumps(s, indent=1, default=str)[:3000])
p = json.loads(row[1])
print("PAYLOAD KEYS:", sorted(p.keys()))
for k in ("config", "params", "settings", "period", "meta"):
    if k in p:
        print(k, "=>", json.dumps(p[k], default=str)[:2000])
# top-level scalars in payload
for k, v in p.items():
    if isinstance(v, (int, float, str, bool)) :
        print(f"{k}: {v}")
