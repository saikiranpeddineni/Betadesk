import urllib.request
import json

req = urllib.request.urlopen('http://127.0.0.1:8788/api/logs')
logs = json.loads(req.read().decode())
print(f"Total logs in buffer: {len(logs)}")
for l in logs[-50:]:
    print(f"[{l.get('ts')}] [{l.get('level')}] [{l.get('source')}] {l.get('message')}")
