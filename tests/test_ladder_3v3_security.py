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

    async def make_archived_evidence_package(self, challenge_id: int) -> int:
        now = utc_now()
        package_id = await self.db.execute(
            """INSERT INTO ladder_evidence_packages(
               guild_id,challenge_id,revision,status,active,
               challenger_score,defender_score,submitted_by,
               source_channel_id,source_message_id,created_at,updated_at)
               VALUES(?,?,1,'pending',1,2,0,?,?,?,?,?)""",
            (
                self.guild_id,
                challenge_id,
                1015,
                5001,
                6001,
                now,
                now,
            ),
        )
        for game_number in (1, 2):
            digest = f"{game_number:064x}"
            await self.db.execute(
                """INSERT INTO ladder_evidence_items(
                   package_id,game_number,source_attachment_id,
                   original_filename,source_url,content_hash,
                   archive_channel_id,archive_message_id,archive_url,
                   archive_hash,archived_at,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    package_id,
                    game_number,
                    7000 + game_number,
                    f"game-{game_number}.png",
                    f"https://cdn.example/game-{game_number}.png",
                    digest,
                    8001,
                    9001,
                    f"https://cdn.example/archive-game-{game_number}.png",
                    digest,
                    now,
                    now,
                ),
            )
        return package_id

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
        await self.db.replace_ladder_squad(
            challenge_id=second,
            side="challenger",
            captain_id=1022,
            starter_ids=(1016, 1020),
            substitute_id=None,
            actor_id=1022,
        )
        roster = await self.db.fetchall(
            """SELECT user_id FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND side='challenger' AND active=1""",
            (second,),
        )
        self.assertIn(1016, {int(row["user_id"]) for row in roster})

    async def test_roster_change_reset_keeps_proposed_times_non_null(self):
        challenge_id = await self.make_challenge(status="scheduled")
        await self.db.execute(
            """UPDATE ladder_challenge_details
               SET proposed_times=?,scheduled_at=?
               WHERE challenge_id=?""",
            ('["2026-08-02T19:00:00+00:00"]', utc_now(), challenge_id),
        )
        await self.db.execute(
            """UPDATE ladder_challenge_details
               SET proposed_times=?,scheduled_at=NULL
               WHERE challenge_id=?""",
            ("[]", challenge_id),
        )
        row = await self.db.fetchone(
            "SELECT proposed_times,scheduled_at FROM ladder_challenge_details WHERE challenge_id=?",
            (challenge_id,),
        )
        self.assertEqual(row["proposed_times"], "[]")
        self.assertIsNone(row["scheduled_at"])
    async def test_approval_is_exactly_once_and_atomic(self):
        challenge_id = await self.make_challenge(status="awaiting_review")
        await self.make_archived_evidence_package(challenge_id)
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

    async def test_approval_accepts_verified_discord_reencoded_archive(self):
        challenge_id = await self.make_challenge(status="awaiting_review")
        package_id = await self.make_archived_evidence_package(challenge_id)
        await self.db.execute(
            """UPDATE ladder_evidence_items
               SET archive_hash=?
               WHERE package_id=? AND game_number=1""",
            ("f" * 64, package_id),
        )

        row, _movement, climbed = await self.db.apply_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=9999,
            review_note="Discord re-encoded archive approved",
        )

        self.assertEqual(row["id"], challenge_id)
        self.assertEqual(climbed, 3)
        saved = await self.db.fetchone(
            "SELECT status FROM challenges WHERE id=?",
            (challenge_id,),
        )
        self.assertEqual(saved["status"], "completed")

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

    async def test_approved_result_reversal_restores_ranks_and_stats(self):
        challenge_id = await self.make_challenge(status="awaiting_review")
        await self.make_archived_evidence_package(challenge_id)
        before_ranks = [
            tuple(row)
            for row in await self.db.fetchall(
                """SELECT user_id,rank_number FROM placement_rankings
                   WHERE tournament_id=? ORDER BY user_id""",
                (self.tournament_id,),
            )
        ]
        await self.db.apply_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=9999,
            review_note="Rehearsal approval",
        )
        await self.db.reverse_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=9999,
            reason="Rehearsal rollback",
        )
        after_ranks = [
            tuple(row)
            for row in await self.db.fetchall(
                """SELECT user_id,rank_number FROM placement_rankings
                   WHERE tournament_id=? ORDER BY user_id""",
                (self.tournament_id,),
            )
        ]
        self.assertEqual(after_ranks, before_ranks)
        self.assertIsNone(
            await self.db.fetchone(
                """SELECT * FROM challenge_player_stats
                   WHERE guild_id=? AND user_id IN (?,?)""",
                (self.guild_id, 1015, 1012),
            )
        )
        challenge = await self.db.fetchone(
            "SELECT status FROM challenges WHERE id=?",
            (challenge_id,),
        )
        self.assertEqual(challenge["status"], "void")
        package = await self.db.fetchone(
            """SELECT status,active FROM ladder_evidence_packages
               WHERE challenge_id=?""",
            (challenge_id,),
        )
        self.assertEqual(tuple(package), ("approved", 0))
        reversal = await self.db.fetchone(
            """SELECT reversed_at,reversal_reason FROM ladder_result_snapshots
               WHERE challenge_id=?""",
            (challenge_id,),
        )
        self.assertIsNotNone(reversal["reversed_at"])
        self.assertEqual(reversal["reversal_reason"], "Rehearsal rollback")
        with self.assertRaisesRegex(ValueError, "no reversible|already reversed"):
            await self.db.reverse_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=9999,
                reason="Duplicate reversal",
            )

    async def test_availability_is_roster_bound_and_duplicate_safe(self):
        challenge_id = await self.make_challenge()
        await self.db.replace_ladder_squad(
            challenge_id=challenge_id,
            side="challenger",
            captain_id=1015,
            starter_ids=(1016, 1017),
            substitute_id=None,
            actor_id=1015,
        )
        await self.db.execute(
            """INSERT INTO ladder_challenge_availability(
                   challenge_id,user_id,option_index,available,updated_at
               ) VALUES(?,?,?,?,?)""",
            (challenge_id, 1015, 0, 1, utc_now()),
        )
        with self.assertRaises(Exception):
            await self.db.execute(
                """INSERT INTO ladder_challenge_availability(
                       challenge_id,user_id,option_index,available,updated_at
                   ) VALUES(?,?,?,?,?)""",
                (challenge_id, 1015, 0, 1, utc_now()),
            )
        with self.assertRaises(Exception):
            await self.db.execute(
                """INSERT INTO ladder_challenge_availability(
                       challenge_id,user_id,option_index,available,updated_at
                   ) VALUES(?,?,?,?,?)""",
                (challenge_id, 999999, 1, 1, utc_now()),
            )
        saved = await self.db.fetchall(
            """SELECT option_index FROM ladder_challenge_availability
               WHERE challenge_id=? AND user_id=?""",
            (challenge_id, 1015),
        )
        self.assertEqual([row["option_index"] for row in saved], [0])

    async def test_availability_migration_is_recorded(self):
        migration = await self.db.fetchone(
            """SELECT name FROM schema_migrations WHERE version=24"""
        )
        self.assertIsNotNone(migration)
        self.assertEqual(migration["name"], "ladder_availability_heatmap")
        reversal = await self.db.fetchone(
            """SELECT name FROM schema_migrations WHERE version=40"""
        )
        self.assertIsNotNone(reversal)
        self.assertEqual(reversal["name"], "reversible_ladder_results")


if __name__ == "__main__":
    unittest.main()
