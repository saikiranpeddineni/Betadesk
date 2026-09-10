import urllib.request
import json

# 1. Update risk config on running server
risk_payload = {
    "entry_block_windows": "15:00-16:00",
    "risk_per_trade_pct": 0.35,
    "max_daily_loss_pct": 1.50,
    "min_price": 3.0,
    "max_stop_pct": 1.8
}

req = urllib.request.Request(
    "http://127.0.0.1:8788/api/settings/risk",
    data=json.dumps(risk_payload).encode(),
    headers={"Content-Type": "application/json"},
    method="PUT"
)
try:
    with urllib.request.urlopen(req) as resp:
        print("Updated running risk config:", resp.getcode())
except Exception as e:
    print("Risk update error:", e)

# 2. Update news_breakout strategy on running server
strat_payload = {
    "enabled": True,
    "params": {
        "entry_cutoff_time": "11:00",
        "start_time": "09:45",
        "atr_stop_mult": 1.25,
        "reward_risk": 2.0,
        "max_stretch_atr": 2.0
    }
}
req2 = urllib.request.Request(
    "http://127.0.0.1:8788/api/strategies/news_breakout",
    data=json.dumps(strat_payload).encode(),
    headers={"Content-Type": "application/json"},
    method="PUT"
)
try:
    with urllib.request.urlopen(req2) as resp:
        print("Updated running news_breakout strategy:", resp.getcode())
except Exception as e:
    print("Strategy update error:", e)

# 3. Update bb_squeeze strategy on running server
bb_payload = {
    "enabled": True,
    "params": {
        "block_lunch": True
    }
}
req3 = urllib.request.Request(
    "http://127.0.0.1:8788/api/strategies/bb_squeeze",
    data=json.dumps(bb_payload).encode(),
    headers={"Content-Type": "application/json"},
    method="PUT"
)
try:
    with urllib.request.urlopen(req3) as resp:
        print("Updated running bb_squeeze strategy:", resp.getcode())
except Exception as e:
    print("Strategy update error:", e)

print("Live server settings push complete.")
