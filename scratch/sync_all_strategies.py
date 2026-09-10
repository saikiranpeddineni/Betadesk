import sqlite3
import json
import urllib.request

# Strategy enablement map
enabled_strategies = {
    "bb_squeeze": True,
    "gap_and_go": True,
    "orb": True,
    "news_breakout": True,
    "momentum": True,
    "trend_pullback": True,
    "rsi2_reversion": True,
    "vwap_reversion": True,
    "relative_strength": True,
    "bear_momentum": False,
}

# 1. Update SQLite app_settings
con = sqlite3.connect('data/alphadesk.db')
cur = con.cursor()

for key in ['paper:strategies', 'strategies']:
    cur.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)", (key, json.dumps(enabled_strategies)))
con.commit()
print("Synchronized data/alphadesk.db with enabled strategies.")

# 2. Push to live server on port 8788
for strat_name, is_enabled in enabled_strategies.items():
    url = f"http://127.0.0.1:8788/api/strategies/{strat_name}"
    payload = {"enabled": is_enabled}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='PUT'
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            print(f"Live server 8788 updated {strat_name} (enabled={is_enabled}): status={resp.getcode()}")
    except Exception as e:
        print(f"Live server 8788 error updating {strat_name}: {e}")

