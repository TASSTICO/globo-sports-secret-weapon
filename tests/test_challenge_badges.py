from __future__ import annotations

import tempfile
import unittest
import sqlite3
from pathlib import Path

from challenge_badges import BADGES_BY_CODE, earned_badges
from database import Database, utc_now


class ChallengeBadgeCatalogTests(unittest.TestCase):
    def test_per_game_thresholds_never_aggregate_across_games(self):
        first = {badge.code for badge in earned_badges({"goals": 2})}
        second = {badge.code for badge in earned_badges({"goals": 1})}
        self.assertIn("brace", first)
        self.assertNotIn("hat_trick", first | second)

    def test_requested_player_reward_badges_are_registered(self):
        expected = {
            "hat_trick",
            "shot_stopper",
            "provider",
            "iron_wall",
            "clean_sweep",
            "captains_choice",
            "event_mvp",
        }
        self.assertTrue(expected.issubset(BADGES_BY_CODE))

    def test_tiers_match_the_public_progression(self):
        self.assertEqual(BADGES_BY_CODE["first_blood"].rarity, "common")
        self.assertEqual(BADGES_BY_CODE["hat_trick"].rarity, "rare")
        self.assertEqual(BADGES_BY_CODE["four_goal_force"].rarity, "elite")
        self.assertEqual(
            BADGES_BY_CODE["five_star_finisher"].rarity,
            "legendary",
        )
        self.assertEqual(BADGES_BY_CODE["total_dominion"].rarity, "secret")
        self.assertFalse(BADGES_BY_CODE["hat_trick"].announce_unlock)
        self.assertTrue(BADGES_BY_CODE["five_star_finisher"].announce_unlock)


class ChallengeBadgeDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "badges.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.guild_id = 77
        self.tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,
               created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                self.guild_id,
                "Badge seed",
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

    async def _challenge_with_stats(self) -> int:
        challenge_id = await self.db.execute(
            """INSERT INTO challenges(
               guild_id,challenger_id,defender_id,challenger_rank,
               defender_rank,status,created_at)
               VALUES(?,?,?,?,?,'accepted',?)""",
            (self.guild_id, 1015, 1012, 15, 12, utc_now()),
        )
        await self.db.execute(
            """INSERT INTO ladder_challenge_details(
               challenge_id,deadline_at,challenger_score,defender_score,
               evidence_url)
               VALUES(?,?,2,0,'g1\ng2')""",
            (challenge_id, utc_now()),
        )
        await self.db.replace_ladder_squad(
            challenge_id=challenge_id,
            side="challenger",
            captain_id=1015,
            starter_ids=(1016, 1017),
            substitute_id=None,
            actor_id=1015,
        )
        await self.db.replace_ladder_squad(
            challenge_id=challenge_id,
            side="defender",
            captain_id=1012,
            starter_ids=(1013, 1014),
            substitute_id=None,
            actor_id=1012,
        )
        await self.db.execute(
            "UPDATE challenges SET status='awaiting_review' WHERE id=?",
            (challenge_id,),
        )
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
                500,
                600,
                now,
                now,
            ),
        )
        item_ids = []
        for game in (1, 2):
            digest = f"{game:064x}"
            item_ids.append(
                await self.db.execute(
                    """INSERT INTO ladder_evidence_items(
                       package_id,game_number,source_attachment_id,
                       original_filename,source_url,content_hash,
                       archive_channel_id,archive_message_id,archive_url,
                       archive_hash,archived_at,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        package_id,
                        game,
                        700 + game,
                        f"game-{game}.png",
                        f"https://example/game-{game}.png",
                        digest,
                        800,
                        900,
                        f"https://example/archive-{game}.png",
                        digest,
                        now,
                        now,
                    ),
                )
            )
        # Every 3v3 screenshot stages exactly six player rows. A supporting
        # squad player earns a Legendary badge in game one; game two proves
        # that thresholds are evaluated per game rather than aggregated.
        roster_ids = (1012, 1013, 1014, 1015, 1016, 1017)
        for game, item_id, scorer_goals in (
            (1, item_ids[0], 5),
            (2, item_ids[1], 1),
        ):
            for user_id in roster_ids:
                goals = scorer_goals if user_id == 1016 else 0
                await self.db.execute(
                    """INSERT INTO ladder_game_stat_rows(
                       evidence_item_id,package_id,challenge_id,game_number,
                       guild_id,user_id,detected_name,goals,assists,
                       interceptions,saves,mvps,confidence,status,created_at,
                       updated_at)
                       VALUES(?,?,?,?,?,?,?,?,0,0,0,0,0.99,'pending',?,?)""",
                    (
                        item_id,
                        package_id,
                        challenge_id,
                        game,
                        self.guild_id,
                        user_id,
                        f"Player {user_id - 1000}",
                        goals,
                        now,
                        now,
                    ),
                )
        return challenge_id

    async def test_awards_are_exactly_once_and_reversal_safe(self):
        challenge_id = await self._challenge_with_stats()
        await self.db.apply_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=999,
            review_note="Badge approval",
        )
        performance = await self.db.fetchone(
            """SELECT goals FROM challenge_player_performance
               WHERE challenge_id=? AND user_id=1016""",
            (challenge_id,),
        )
        self.assertEqual(performance["goals"], 6)
        legendary = await self.db.fetchall(
            """SELECT * FROM badge_award_events
               WHERE challenge_id=? AND user_id=1016
                 AND badge_code='five_star_finisher'
                 AND event_type='APPLY'""",
            (challenge_id,),
        )
        self.assertEqual(len(legendary), 1)
        receipts = await self.db.fetchall(
            """SELECT * FROM badge_announcement_receipts
               WHERE guild_id=? AND user_id=1016
                 AND badge_code='five_star_finisher'""",
            (self.guild_id,),
        )
        self.assertEqual(len(receipts), 1)

        await self.db.reverse_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=999,
            reason="Badge reversal test",
        )
        active = await self.db.fetchall(
            """SELECT a.id FROM badge_award_events a
               WHERE a.challenge_id=? AND a.event_type='APPLY'
                 AND NOT EXISTS(
                   SELECT 1 FROM badge_award_events r
                   WHERE r.reverses_event_id=a.id
                     AND r.event_type='REVERSE'
                 )""",
            (challenge_id,),
        )
        self.assertEqual(active, [])
        self.assertIsNone(
            await self.db.fetchone(
                """SELECT * FROM challenge_player_stats
                   WHERE guild_id=? AND user_id=1016""",
                (self.guild_id,),
            )
        )
        # Permanent receipt prevents announcement spam after correction.
        receipts_after = await self.db.fetchall(
            """SELECT * FROM badge_announcement_receipts
               WHERE guild_id=? AND user_id=1016
                 AND badge_code='five_star_finisher'""",
            (self.guild_id,),
        )
        self.assertEqual(len(receipts_after), 1)

    async def test_private_unlock_receipts_group_repeated_badges_once(self):
        challenge_id = await self._challenge_with_stats()
        await self.db.apply_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=999,
            review_note="Private badge delivery test",
        )
        expected_codes = {
            badge.code
            for stats in ({"goals": 5}, {"goals": 1})
            for badge in earned_badges(stats)
        }
        rows = await self.db.fetchall(
            """SELECT receipt.user_id,award.badge_code,receipt.status
               FROM badge_private_delivery_receipts receipt
               JOIN badge_award_events award
                 ON award.id=receipt.award_event_id
               WHERE receipt.guild_id=? AND receipt.challenge_id=?
                 AND receipt.user_id=1016
               ORDER BY award.badge_code""",
            (self.guild_id, challenge_id),
        )
        self.assertEqual(
            {str(row["badge_code"]) for row in rows},
            expected_codes,
        )
        self.assertEqual(len(rows), len(expected_codes))
        self.assertTrue(all(row["status"] == "PENDING" for row in rows))

    async def test_final_game_rows_cannot_be_reprocessed_or_deleted(self):
        challenge_id = await self._challenge_with_stats()
        await self.db.apply_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=999,
            review_note="Immutable row approval",
        )
        row = await self.db.fetchone(
            """SELECT * FROM ladder_game_stat_rows
               WHERE challenge_id=? ORDER BY id LIMIT 1""",
            (challenge_id,),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.execute(
                """UPDATE ladder_game_stat_rows
                   SET goals=99,status='pending' WHERE id=?""",
                (row["id"],),
            )
        await self.db.connection.rollback()
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.execute(
                "DELETE FROM ladder_game_stat_rows WHERE id=?",
                (row["id"],),
            )
        await self.db.connection.rollback()

        await self.db.reverse_ladder_result(
            challenge_id=challenge_id,
            reviewer_id=999,
            reason="Immutable reversal check",
        )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.execute(
                """UPDATE ladder_game_stat_rows
                   SET status='pending' WHERE id=?""",
                (row["id"],),
            )
        await self.db.connection.rollback()

    async def test_wrong_guild_stat_row_blocks_the_entire_approval(self):
        challenge_id = await self._challenge_with_stats()
        await self.db.execute(
            """UPDATE ladder_game_stat_rows SET guild_id=?
               WHERE id=(
                   SELECT id FROM ladder_game_stat_rows
                   WHERE challenge_id=? ORDER BY id LIMIT 1
               )""",
            (self.guild_id + 1, challenge_id),
        )
        with self.assertRaisesRegex(ValueError, "exact evidence package"):
            await self.db.apply_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=999,
                review_note="Must roll back",
            )
        challenge = await self.db.fetchone(
            "SELECT status FROM challenges WHERE id=?",
            (challenge_id,),
        )
        self.assertEqual(challenge["status"], "awaiting_review")
        self.assertEqual(
            await self.db.fetchall(
                """SELECT * FROM badge_award_events
                   WHERE challenge_id=?""",
                (challenge_id,),
            ),
            [],
        )

    async def test_low_confidence_stat_row_blocks_the_entire_approval(self):
        challenge_id = await self._challenge_with_stats()
        await self.db.execute(
            """UPDATE ladder_game_stat_rows SET confidence=0.89
               WHERE id=(
                   SELECT id FROM ladder_game_stat_rows
                   WHERE challenge_id=? ORDER BY id LIMIT 1
               )""",
            (challenge_id,),
        )
        with self.assertRaisesRegex(ValueError, "below 90% confidence"):
            await self.db.apply_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=999,
                review_note="Must roll back",
            )
        challenge = await self.db.fetchone(
            "SELECT status FROM challenges WHERE id=?",
            (challenge_id,),
        )
        self.assertEqual(challenge["status"], "awaiting_review")

    async def test_incomplete_player_rows_block_the_entire_approval(self):
        challenge_id = await self._challenge_with_stats()
        await self.db.execute(
            """DELETE FROM ladder_game_stat_rows
               WHERE id=(
                   SELECT id FROM ladder_game_stat_rows
                   WHERE challenge_id=? AND game_number=1
                   ORDER BY id LIMIT 1
               )""",
            (challenge_id,),
        )
        with self.assertRaisesRegex(ValueError, "exactly six"):
            await self.db.apply_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=999,
                review_note="Incomplete OCR must not apply",
            )
        challenge = await self.db.fetchone(
            "SELECT status FROM challenges WHERE id=?",
            (challenge_id,),
        )
        self.assertEqual(challenge["status"], "awaiting_review")

    async def test_reversing_one_source_preserves_same_badge_from_another(self):
        first_challenge_id = await self._challenge_with_stats()
        await self.db.apply_ladder_result(
            challenge_id=first_challenge_id,
            reviewer_id=999,
            review_note="First legitimate source",
        )
        now = utc_now()
        second_challenge_id = await self.db.execute(
            """INSERT INTO challenges(
               guild_id,challenger_id,defender_id,challenger_rank,
               defender_rank,status,created_at)
               VALUES(?,?,?,?,?,'accepted',?)""",
            (self.guild_id, 1020, 1019, 20, 19, now),
        )
        package_id = await self.db.execute(
            """INSERT INTO ladder_evidence_packages(
               guild_id,challenge_id,revision,status,active,
               challenger_score,defender_score,submitted_by,
               source_channel_id,source_message_id,created_at,updated_at)
               VALUES(?,?,1,'approved',0,2,0,?,?,?,?,?)""",
            (
                self.guild_id,
                second_challenge_id,
                1020,
                1500,
                1600,
                now,
                now,
            ),
        )
        second_item_id = await self.db.execute(
            """INSERT INTO ladder_evidence_items(
               package_id,game_number,source_attachment_id,
               original_filename,source_url,content_hash,
               archive_channel_id,archive_message_id,archive_url,
               archive_hash,archived_at,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                package_id,
                1,
                1701,
                "second-source.png",
                "https://example/second-source.png",
                "f" * 64,
                1800,
                1900,
                "https://example/archive-second-source.png",
                "f" * 64,
                now,
                now,
            ),
        )
        await self.db.execute(
            """INSERT INTO badge_award_events(
               guild_id,user_id,badge_code,rarity,challenge_id,
               evidence_item_id,game_number,event_type,reverses_event_id,
               operation_key,created_at)
               VALUES(?,?,?,?,?,?,?,'APPLY',NULL,?,?)""",
            (
                self.guild_id,
                1016,
                "five_star_finisher",
                "legendary",
                second_challenge_id,
                second_item_id,
                1,
                "badge:apply:second-source:1016:five_star_finisher",
                now,
            ),
        )

        await self.db.reverse_ladder_result(
            challenge_id=first_challenge_id,
            reviewer_id=999,
            reason="Reverse only the first source",
        )
        active = await self.db.fetchall(
            """SELECT a.challenge_id FROM badge_award_events a
               WHERE a.guild_id=? AND a.user_id=?
                 AND a.badge_code='five_star_finisher'
                 AND a.event_type='APPLY'
                 AND NOT EXISTS(
                   SELECT 1 FROM badge_award_events r
                   WHERE r.reverses_event_id=a.id
                     AND r.event_type='REVERSE'
                 )""",
            (self.guild_id, 1016),
        )
        self.assertEqual(
            [int(row["challenge_id"]) for row in active],
            [second_challenge_id],
        )


if __name__ == "__main__":
    unittest.main()
