from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest

os.environ.setdefault("DISCORD_TOKEN", "offline-test-token")

# The bundled test Python and the bot venv use different Pillow binaries.
# This workflow does not render images, so a narrow import stub keeps the
# test focused on the database state machine.
pil_stub = ModuleType("PIL")
pil_stub.Image = object()
sys.modules.setdefault("PIL", pil_stub)

from database import Database, utc_now
from cogs.stat_scanner import StatScannerCog


GUILD_ID = 1513600555690234030
STAFF_ID = 10


class FakeBot:
    def __init__(self, db):
        self.db = db

    def get_cog(self, _name: str):
        return None


class StatLedgerCycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "cycle.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.cog = StatScannerCog(FakeBot(self.db))
        self.tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
                   guild_id,name,mode,format,max_teams,best_of,status,
                   created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                GUILD_ID,
                "Ledger Cycle",
                "1v1",
                "round_robin",
                2,
                3,
                "open",
                STAFF_ID,
                utc_now(),
            ),
        )
        self.team1 = await self.db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
            (self.tournament_id, "Alpha", "A"),
        )
        self.team2 = await self.db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
            (self.tournament_id, "Beta", "B"),
        )
        self.user1 = 1001
        self.user2 = 1002
        for team_id, user_id, name in (
            (self.team1, self.user1, "One"),
            (self.team2, self.user2, "Two"),
        ):
            await self.db.execute(
                """INSERT INTO roster_members(
                       tournament_id,team_id,user_id,display_name)
                   VALUES(?,?,?,?)""",
                (self.tournament_id, team_id, user_id, name),
            )
        self.match_id = await self.db.execute(
            """INSERT INTO matches(
                   tournament_id,round_number,team1_id,team2_id,best_of,
                   team1_score,team2_score,status)
               VALUES(?,?,?,?,?,?,?,'completed')""",
            (
                self.tournament_id,
                1,
                self.team1,
                self.team2,
                3,
                2,
                0,
            ),
        )
        self.batch_id = await self.db.execute(
            """INSERT INTO stat_scan_batches(
                   guild_id,tournament_id,match_id,submitted_by,image_urls,
                   status,raw_result,extraction_confidence,created_at)
               VALUES(?,?,?,?,?,'pending','{}',1,?)""",
            (
                GUILD_ID,
                self.tournament_id,
                self.match_id,
                STAFF_ID,
                '["offline.png"]',
                utc_now(),
            ),
        )
        for number, user_id, team_id, name, goals in (
            (1, self.user1, self.team1, "One", 2),
            (2, self.user2, self.team2, "Two", 0),
        ):
            await self.db.execute(
                """INSERT INTO stat_scan_rows(
                       batch_id,row_number,detected_name,user_id,team_id,
                       goals,confidence,resolution)
                   VALUES(?,?,?,?,?,?,1,'staff')""",
                (
                    self.batch_id,
                    number,
                    name,
                    user_id,
                    team_id,
                    goals,
                ),
            )

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def assert_projection(self, expected_goals: int, expected_rows: int):
        row = await self.db.fetchone(
            """SELECT COUNT(*) rows,COALESCE(SUM(goals),0) goals
               FROM player_event_stats WHERE tournament_id=?""",
            (self.tournament_id,),
        )
        self.assertEqual(row["rows"], expected_rows)
        self.assertEqual(row["goals"], expected_goals)

    async def test_approve_undo_reapprove_undo_is_exact(self):
        success, _, _ = await self.cog.approve_batch_data(
            self.batch_id,
            GUILD_ID,
            STAFF_ID,
            "Offline initial approval",
            force=True,
        )
        self.assertTrue(success)
        await self.assert_projection(2, 2)

        success, _ = await self.cog.reverse_batch_data(
            self.batch_id,
            GUILD_ID,
            STAFF_ID,
            "Evidence needs correction",
        )
        self.assertTrue(success)
        await self.assert_projection(0, 0)

        success, _, _ = await self.cog.approve_batch_data(
            self.batch_id,
            GUILD_ID,
            STAFF_ID,
            "Corrected evidence reapproved",
            force=True,
        )
        self.assertTrue(success)
        await self.assert_projection(2, 2)

        success, _ = await self.cog.reverse_batch_data(
            self.batch_id,
            GUILD_ID,
            STAFF_ID,
            "Second reversible audit",
        )
        self.assertTrue(success)
        await self.assert_projection(0, 0)

        applications = await self.db.fetchone(
            """SELECT COUNT(*) total FROM stat_ledger_entries
               WHERE source_type='stat_batch' AND source_id=?
                 AND entry_type='APPLY'""",
            (self.batch_id,),
        )
        reversals = await self.db.fetchone(
            """SELECT COUNT(*) total FROM stat_ledger_entries
               WHERE source_type='stat_batch' AND source_id=?
                 AND entry_type='REVERSE'""",
            (self.batch_id,),
        )
        self.assertEqual(applications["total"], 4)
        self.assertEqual(reversals["total"], 4)


if __name__ == "__main__":
    unittest.main()
