import sqlite3
import json

db_path = "data/alphadesk.db"
conn = sqlite3.connect(db_path)
c = conn.cursor()

c.execute("SELECT value FROM app_settings WHERE key = 'paper:risk_config'")
row = c.fetchone()
if row:
    cfg = json.loads(row[0])
    cfg["cooldown_minutes"] = 15
    cfg["symbol_cooldown_minutes"] = 15
    cfg["enable_daily_profit_lock"] = True
    cfg["daily_profit_lock_arm_pct"] = 2.0
    cfg["daily_profit_lock_giveback_pct"] = 25.0
    cfg["max_position_pct"] = 10.0
    c.execute("UPDATE app_settings SET value = ? WHERE key = 'paper:risk_config'", (json.dumps(cfg, indent=2),))
    conn.commit()
    print("Updated paper:risk_config successfully:")
    print(json.dumps(cfg, indent=2))
else:
    print("paper:risk_config not found!")

conn.close()
