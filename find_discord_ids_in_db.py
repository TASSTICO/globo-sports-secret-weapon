import sqlite3

IDS = ("1533087316329893959", "1533128068363714756")

conn = sqlite3.connect("globo_sports.db")
conn.row_factory = sqlite3.Row
tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
hits = []

for table in tables:
    try:
        columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    except sqlite3.Error:
        continue
    for column in columns:
        lowered = column.lower()
        if "message" not in lowered and "channel" not in lowered and not lowered.endswith("_id"):
            continue
        try:
            rows = conn.execute(
                f"SELECT * FROM {table} WHERE CAST({column} AS TEXT) IN (?,?) LIMIT 10",
                IDS,
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            hits.append((table, column, dict(row)))

print("hits", len(hits))
for table, column, row in hits:
    print("TABLE", table)
    print("COLUMN", column)
    print("ROW", row)

conn.close()
