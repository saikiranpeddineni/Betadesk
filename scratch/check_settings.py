import sqlite3
import json
import pandas as pd

con = sqlite3.connect("data/alphadesk.db")
settings_rows = con.execute("SELECT key, value FROM app_settings").fetchall()
print("=== APP SETTINGS IN DB ===")
for k, v in settings_rows:
    print(f"Key: {k}")
    try:
        val = json.loads(v)
        print(json.dumps(val, indent=2))
    except Exception:
        print(f"  {v}")

# Check .env
print("\n=== .ENV FILE CONTENTS (RELEVANT RISK/FLAGS) ===")
with open(".env", "r") as f:
    for line in f:
        line = line.strip()
        if line and not line.startswith("#"):
            # hide secret keys
            if "KEY" in line or "SECRET" in line or "TOKEN" in line:
                k = line.split("=")[0]
                print(f"{k}=***")
            else:
                print(line)
