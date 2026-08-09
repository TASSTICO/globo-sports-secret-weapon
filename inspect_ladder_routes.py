import sqlite3

conn = sqlite3.connect("globo_sports.db")
conn.row_factory = sqlite3.Row

print("settings")
for row in conn.execute("SELECT * FROM ladder_settings"):
    print(dict(row))

print("details")
for row in conn.execute(
    """
    SELECT
        c.id,
        c.status,
        c.challenger_id,
        c.defender_id,
        d.announcement_thread_id,
        d.announcement_message_id,
        d.public_card_channel_id,
        d.public_card_message_id
    FROM challenges c
    LEFT JOIN ladder_challenge_details d ON d.challenge_id = c.id
    WHERE c.status IN ('pending','accepted','scheduled','live','awaiting_review','overdue')
    ORDER BY c.id
    """
):
    print(dict(row))

conn.close()
