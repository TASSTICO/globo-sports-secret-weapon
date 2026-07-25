from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from database import Database, utc_now


class Ladder3v3SecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "ladder.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.guild_id = 1513600555690234030
        self.tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                self.guild_id,
                "Ladder seed",
                "3v3",
                "ladder",
                25,
                3,
                "live",
                1,
                utc_now(),
            ),
        )
        for rank, user_id in enumerate(range(1001, 1026), 1):
            await self.db.execute(
                """INSERT INTO placement_rankings(
                   tournament_id,rank_number,team_position,team_id,user_id,
                   display_name,performance_points,generated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (
                    self.tournament_id,
                    rank,
                    rank,
                    rank,
                    user_id,
                    f"Player {rank}",
                    0,
                    utc_now(),
                ),
            )

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def make_challenge(
        self, *, status: str = "accepted", evidence: str = "g1\ng2"
    ) -> int:
        challenge_id = await self.db.execute(
            """INSERT INTO challenges(
               guild_id,challenger_id,defender_id,challenger_rank,defender_rank,
               status,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (self.guild_id, 1015, 1012, 15, 12, status, utc_now()),
        )
        await self.db.execute(
            """INSERT INTO ladder_challenge_details(
               challenge_id,deadline_at,challenger_score,defender_score,evidence_url)
               VALUES(?,?,?,?,?)""",
            (challenge_id, utc_now(), 2, 0, evidence),
        )
        return challenge_id

    async def test_roster_overlap_and_other_active_challenge_are_blocked(self):
        first = await self.make_challenge()
        await self.db.replace_ladder_squad(
            challenge_id=first,
            side="challenger",
            captain_id=1015,
            starter_ids=(1016, 1017),
            substitute_id=1018,
            actor_id=1015,
        )
        with self.assertRaisesRegex(ValueError, "opposing squad"):
            await self.db.replace_ladder_squad(
                challenge_id=first,
                side="defender",
                captain_id=1012,
                starter_ids=(1013, 1016),
                substitute_id=None,
                actor_id=1012,
            )

        second = await self.make_challenge()
        with self.assertRaisesRegex(ValueError, "another active"):
            await self.db.replace_ladder_squad(
                challenge_id=second,
                side="challenger",
                captain_id=1015,
                starter_ids=(1019, 1020),
                substitute_id=None,
                actor_id=1015,
            )

    async def test_approval_is_exactly_once_and_atomic(self):
        challenge_id = await self.make_challenge(status="awaiting_review")
        row, _movement, climbed = await self.db.apply_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=9999,
            review_note="Approved rehearsal",
        )
        self.assertEqual(row["id"], challenge_id)
        self.assertEqual(climbed, 3)
        challenger = await self.db.fetchone(
            """SELECT rank_number FROM placement_rankings
               WHERE tournament_id=? AND user_id=?""",
            (self.tournament_id, 1015),
        )
        self.assertEqual(challenger["rank_number"], 12)
        stats = await self.db.fetchone(
            """SELECT matches,wins,ranks_climbed FROM challenge_player_stats
               WHERE guild_id=? AND user_id=?""",
            (self.guild_id, 1015),
        )
        self.assertEqual(tuple(stats), (1, 1, 3))

        with self.assertRaises(ValueError):
            await self.db.apply_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=9999,
                review_note="Duplicate click",
            )
        unchanged = await self.db.fetchone(
            """SELECT matches,wins,ranks_climbed FROM challenge_player_stats
               WHERE guild_id=? AND user_id=?""",
            (self.guild_id, 1015),
        )
        self.assertEqual(tuple(unchanged), (1, 1, 3))

    async def test_incomplete_evidence_rolls_back_everything(self):
        challenge_id = await self.make_challenge(
            status="awaiting_review", evidence="only-one-game"
        )
        with self.assertRaisesRegex(ValueError, "unique game sheet"):
            await self.db.apply_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=9999,
                review_note="Must fail",
            )
        challenge = await self.db.fetchone(
            "SELECT status FROM challenges WHERE id=?", (challenge_id,)
        )
        rank = await self.db.fetchone(
            """SELECT rank_number FROM placement_rankings
               WHERE tournament_id=? AND user_id=?""",
            (self.tournament_id, 1015),
        )
        self.assertEqual(challenge["status"], "awaiting_review")
        self.assertEqual(rank["rank_number"], 15)


if __name__ == "__main__":
    unittest.main()
