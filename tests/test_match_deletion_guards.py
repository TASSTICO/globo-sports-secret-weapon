from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from competition_integrity import (
    match_has_official_history,
    protected_match_count,
    team_has_official_history,
)
from database import Database, utc_now


ROOT = Path(__file__).resolve().parents[1]


class MatchDeletionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "guards.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.tournament = await self.db.execute(
            """INSERT INTO tournaments(
                   guild_id,name,mode,format,max_teams,best_of,status,
                   created_by,created_at)
               VALUES(1,'Guard Test','1v1','round_robin',2,3,'open',1,?)""",
            (utc_now(),),
        )
        self.team1 = await self.db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
            (self.tournament, "A", "A"),
        )
        self.team2 = await self.db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
            (self.tournament, "B", "B"),
        )
        self.match = await self.db.execute(
            """INSERT INTO matches(
                   tournament_id,round_number,team1_id,team2_id,best_of)
               VALUES(?,?,?,?,3)""",
            (self.tournament, 1, self.team1, self.team2),
        )

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_clean_draft_match_is_not_protected(self):
        self.assertFalse(
            await match_has_official_history(self.db, self.match)
        )
        self.assertEqual(
            await protected_match_count(self.db, self.tournament),
            0,
        )

    async def test_evidence_protects_match_team_and_schedule(self):
        await self.db.execute(
            """INSERT INTO competition_evidence(
                   guild_id,source_channel_id,source_message_id,
                   competition_type,tournament_id,match_id,
                   original_filename,attachment_url,state,created_at,
                   updated_at)
               VALUES(1,2,3,'tournament',?,?,?,'offline','RECEIVED',?,?)""",
            (
                self.tournament,
                self.match,
                "score.png",
                utc_now(),
                utc_now(),
            ),
        )
        self.assertTrue(
            await match_has_official_history(self.db, self.match)
        )
        self.assertEqual(
            await protected_match_count(self.db, self.tournament),
            1,
        )
        self.assertTrue(
            await team_has_official_history(
                self.db, self.tournament, self.team1
            )
        )

    def test_destructive_commands_use_the_guard(self):
        for relative in (
            "cogs/matches.py",
            "cogs/schedule.py",
            "cogs/teams.py",
        ):
            source = (ROOT / relative).read_text(encoding="utf-8")
            self.assertIn("competition_integrity import", source)


if __name__ == "__main__":
    unittest.main()
