from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from database import Database, utc_now


class SeriesResultExceptionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "exception.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.guild_id = 1513600555690234030
        self.tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                self.guild_id, "Top 25", "5v5", "round robin", 6, 3,
                "live", 1, utc_now(),
            ),
        )
        self.team_b = await self.db.execute(
            "INSERT INTO teams(tournament_id,name) VALUES(?,?)",
            (self.tournament_id, "Team B — GameKing1000"),
        )
        self.team_d = await self.db.execute(
            "INSERT INTO teams(tournament_id,name) VALUES(?,?)",
            (self.tournament_id, "Team D — Kael"),
        )
        self.match_id = await self.db.execute(
            """INSERT INTO matches(
               tournament_id,round_number,team1_id,team2_id,best_of,
               team1_score,team2_score,status,approved_by)
               VALUES(?,?,?,?,3,2,1,'completed',?)""",
            (self.tournament_id, 4, self.team_d, self.team_b, 9999),
        )

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_series_only_exception_is_reversible_and_idempotent(self):
        exception_id = await self.db.grant_series_result_exception(
            guild_id=self.guild_id,
            match_id=self.match_id,
            missing_game_number=2,
            known_winner_team_id=self.team_d,
            reason="Captains and staff certify the Team D 2-1 series result.",
            evidence_basis="Two Team D win sheets are archived; Team B win sheet is missing.",
            approved_by=9999,
        )
        row = await self.db.fetchone(
            "SELECT * FROM match_evidence_exceptions WHERE id=?",
            (exception_id,),
        )
        self.assertEqual(row["scope"], "series_result_only")
        self.assertIsNone(row["revoked_at"])
        with self.assertRaises(Exception):
            await self.db.grant_series_result_exception(
                guild_id=self.guild_id,
                match_id=self.match_id,
                missing_game_number=2,
                known_winner_team_id=self.team_d,
                reason="Duplicate override must be rejected.",
                evidence_basis="The same missing game cannot receive two active exceptions.",
                approved_by=9999,
            )
        await self.db.revoke_series_result_exception(
            guild_id=self.guild_id,
            exception_id=exception_id,
            revoked_by=9999,
            reason="The original screenshot arrived.",
        )
        revoked = await self.db.fetchone(
            "SELECT revoked_at FROM match_evidence_exceptions WHERE id=?",
            (exception_id,),
        )
        self.assertIsNotNone(revoked["revoked_at"])

    async def test_contradictory_winner_is_blocked(self):
        with self.assertRaisesRegex(ValueError, "contradicts"):
            await self.db.grant_series_result_exception(
                guild_id=self.guild_id,
                match_id=self.match_id,
                missing_game_number=2,
                known_winner_team_id=self.team_b,
                reason="This intentionally contradicts the approved series.",
                evidence_basis="QA negative-path validation with sufficient explanation.",
                approved_by=9999,
            )
        count = await self.db.fetchone(
            "SELECT COUNT(*) n FROM match_evidence_exceptions"
        )
        self.assertEqual(count["n"], 0)


if __name__ == "__main__":
    unittest.main()
