import pandas as pd
import sqlite3
import json

conn = sqlite3.connect('data/alphadesk.db')
cur = conn.cursor()
row = cur.execute("SELECT exit_at, payload FROM trades WHERE exit_at LIKE '2026-09-08%' LIMIT 1").fetchone()
print("Trade exit_at:", row[0])
print("Payload:", row[1])

with open('scratch/20260908_full_log.txt', 'r', encoding='utf-8', errors='ignore') as f:
    for i in range(10):
        print("Log line:", f.readline().strip())
