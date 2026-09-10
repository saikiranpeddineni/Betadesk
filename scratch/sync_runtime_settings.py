import sqlite3
import json

con = sqlite3.connect("data/alphadesk.db")

# 1. Update paper:risk_config
r_row = con.execute("SELECT value FROM app_settings WHERE key = 'paper:risk_config'").fetchone()
if r_row:
    rc = json.loads(r_row[0])
    rc["entry_block_windows"] = "15:00-16:00"
    rc["risk_per_trade_pct"] = 0.35
    rc["max_daily_loss_pct"] = 1.50
    rc["min_price"] = 3.0
    rc["max_stop_pct"] = 1.8
    con.execute("UPDATE app_settings SET value = ? WHERE key = 'paper:risk_config'", (json.dumps(rc),))
    print("Updated paper:risk_config in app_settings (entry_block_windows: 15:00-16:00, min_price: 3.0, max_stop_pct: 1.8)")

# Also update global risk_config
r_global = con.execute("SELECT value FROM app_settings WHERE key = 'risk_config'").fetchone()
if r_global:
    rg = json.loads(r_global[0])
    rg["entry_block_windows"] = "15:00-16:00"
    rg["risk_per_trade_pct"] = 0.35
    rg["max_daily_loss_pct"] = 1.50
    rg["min_price"] = 3.0
    rg["max_stop_pct"] = 1.8
    con.execute("UPDATE app_settings SET value = ? WHERE key = 'risk_config'", (json.dumps(rg),))
    print("Updated risk_config in app_settings (entry_block_windows: 15:00-16:00, min_price: 3.0, max_stop_pct: 1.8)")

# 2. Update paper:strategies
s_row = con.execute("SELECT value FROM app_settings WHERE key = 'paper:strategies'").fetchone()
if s_row:
    st = json.loads(s_row[0])
    st["bb_squeeze"]["enabled"] = True
    st["momentum"]["enabled"] = True
    st["gap_and_go"]["enabled"] = True
    st["orb"]["enabled"] = True
    st["bear_momentum"]["enabled"] = False
    if "news_breakout" in st:
        st["news_breakout"]["enabled"] = True
        st["news_breakout"]["params"]["entry_cutoff_time"] = "11:00"
    con.execute("UPDATE app_settings SET value = ? WHERE key = 'paper:strategies'", (json.dumps(st),))
    print("Updated paper:strategies in app_settings (bb_squeeze: True, news_breakout: True)")

# Also update global strategies
s_global = con.execute("SELECT value FROM app_settings WHERE key = 'strategies'").fetchone()
if s_global:
    sg = json.loads(s_global[0])
    if "bb_squeeze" in sg:
        sg["bb_squeeze"]["enabled"] = True
    if "bear_momentum" in sg:
        sg["bear_momentum"]["enabled"] = False
    if "news_breakout" in sg:
        sg["news_breakout"]["enabled"] = True
        sg["news_breakout"]["params"]["entry_cutoff_time"] = "11:00"
    con.execute("UPDATE app_settings SET value = ? WHERE key = 'strategies'", (json.dumps(sg),))
    print("Updated strategies in app_settings (bb_squeeze: True, news_breakout: True)")

con.commit()
con.close()
print("All runtime database settings successfully synchronized.")
