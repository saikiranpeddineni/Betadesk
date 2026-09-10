import urllib.request
import json

with urllib.request.urlopen('http://127.0.0.1:8788/api/strategies') as resp:
    data = json.loads(resp.read().decode())
    print(f"{'Strategy':<20} | Enabled")
    print("-" * 35)
    for s in sorted(data, key=lambda x: x['name']):
        print(f"{s['name']:<20} | {s.get('enabled')}")

with urllib.request.urlopen('http://127.0.0.1:8788/api/settings') as resp:
    settings = json.loads(resp.read().decode())
    print("\nLive Risk Config:")
    for k, v in settings.get('risk', {}).items():
        print(f"  {k}: {v}")
