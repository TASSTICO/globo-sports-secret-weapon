"""Read-only production sanity report for a deployed Globo database."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path


CHECKS = {
    "published_cards": (
        "SELECT COUNT(*) FROM player_profiles "
        "WHERE card_message_url IS NOT NULL OR player_card_url IS NOT NULL"
    ),
    "draft_pool": "SELECT COUNT(*) FROM event_draft_pool WHERE tournament_id=2",
    "captain_pool": "SELECT COUNT(*) FROM draft_captain_applications WHERE tournament_id=2",
    "pending_ladder_evidence": (
        "SELECT COUNT(*) FROM ladder_evidence_packages "
        "WHERE active=1 AND status='pending'"
    ),
    "pending_stat_batches": (
        "SELECT COUNT(*) FROM stat_scan_batches "
        "WHERE status IN ('pending','needs_review')"
    ),
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    path = args.database.expanduser().resolve()
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        print("quick_check", connection.execute("PRAGMA quick_check").fetchone()[0])
        print("foreign_keys", len(connection.execute("PRAGMA foreign_key_check").fetchall()))
        print(
            "schema",
            connection.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0],
        )
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for label, query in CHECKS.items():
            table = query.split("FROM ", 1)[1].split()[0]
            if table not in tables:
                print(label, "unavailable")
                continue
            print(label, connection.execute(query).fetchone()[0])
        draft = connection.execute(
            """SELECT signup_channel_id,signup_message_id,team_count,
                      roster_size,signup_cap,roster_cap
               FROM draft_event_settings WHERE tournament_id=2"""
        ).fetchone()
        print("draft_panel", tuple(draft) if draft else "missing")
    finally:
        connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
