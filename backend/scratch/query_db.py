import sqlite3
import pandas as pd
import glob
import os

def check_all_dbs():
    dbs = glob.glob('data/*.db') + glob.glob('data/*.sqlite3') + glob.glob('*.db')
    for db in dbs:
        print(f"--- Checking {db} ---")
        try:
            conn = sqlite3.connect(db)
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = cursor.fetchall()
            print("Tables:", [t[0] for t in tables])
            for t in tables:
                t_name = t[0]
                if 'trade' in t_name.lower() or 'order' in t_name.lower():
                    print(f"Found table: {t_name} in {db}")
                    df = pd.read_sql_query(f"SELECT * FROM {t_name} LIMIT 5", conn)
                    print(df)
        except Exception as e:
            print("Error reading db:", e)

if __name__ == '__main__':
    check_all_dbs()
