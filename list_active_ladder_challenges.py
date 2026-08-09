import sqlite3

d = sqlite3.connect("globo_sports.db")
d.row_factory = sqlite3.Row
rows = d.execute(
    """
    SELECT
        c.id,
        c.status,
        c.challenger_id,
        c.defender_id,
        c.challenger_rank,
        c.defender_rank,
        d.proposed_times,
        d.scheduled_at
    FROM challenges c
    LEFT JOIN ladder_challenge_details d ON d.challenge_id = c.id
    WHERE c.status IN ('pending','accepted','scheduled','live','overdue')
    ORDER BY c.id DESC
    LIMIT 20
    """
).fetchall()
print("active", len(rows))
for row in rows:
    print(dict(row))
d.close()
