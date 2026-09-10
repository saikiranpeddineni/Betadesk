import urllib.request
import json

insights = json.loads(urllib.request.urlopen('http://127.0.0.1:8788/api/insights').read().decode())
print(f"Total insights: {len(insights)}")
for i in insights:
    print(f"[{i.get('ts')}] [{i.get('kind')}] {i.get('title')}: {i.get('detail')}")
