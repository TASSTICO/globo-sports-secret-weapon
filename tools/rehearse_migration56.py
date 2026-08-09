from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from database import Database


async def rehearse(source_path: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="globo-migration56-") as temp_dir:
        rehearsal_path = Path(temp_dir) / "rehearsal.db"
        source = sqlite3.connect(source_path)
        destination = sqlite3.connect(rehearsal_path)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

        db = Database(str(rehearsal_path))
        await db.connect()
        try:
            await db.create_tables()
            integrity = await db.fetchone("PRAGMA integrity_check")
            foreign_keys = await db.fetchall("PRAGMA foreign_key_check")
            migration = await db.fetchone(
                "SELECT name FROM schema_migrations WHERE version=56"
            )
            required = {
                "draft_event_settings",
                "draft_captain_applications",
                "draft_team_identities",
                "draft_notification_receipts",
            }
            tables = {
                str(row["name"])
                for row in await db.fetchall(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            state_columns = await db._table_columns("draft_state")
            required_state = {
                "timer_expires_at",
                "paused",
                "current_round",
                "extension_used_json",
            }

            if str(integrity[0]).lower() != "ok":
                raise RuntimeError(f"integrity_check failed: {integrity[0]}")
            if foreign_keys:
                raise RuntimeError(f"foreign_key_check found {len(foreign_keys)} issue(s)")
            if not migration or migration["name"] != "snake_draft_league":
                raise RuntimeError("migration 56 was not recorded correctly")
            if required - tables:
                raise RuntimeError(f"missing draft tables: {sorted(required - tables)}")
            if required_state - state_columns:
                raise RuntimeError(
                    f"missing draft_state columns: {sorted(required_state - state_columns)}"
                )
        finally:
            await db.close()

    print("PASS: production backup migrated to v56 with integrity preserved")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Rehearse migration 56 on an isolated SQLite backup."
    )
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    source = args.source.expanduser().resolve()
    if not source.is_file():
        raise SystemExit(f"Database not found: {source}")
    asyncio.run(rehearse(source))


if __name__ == "__main__":
    main()
