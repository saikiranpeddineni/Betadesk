import sqlite3
import json

con = sqlite3.connect("data/alphadesk.db")
rows = con.execute("SELECT key, value FROM app_settings").fetchall()
for k, v in rows:
    print(f"KEY: {k}")
    try:
        val = json.loads(v)
        print(json.dumps(val, indent=2))
    except Exception:
        print(v)
    print("-" * 50)
