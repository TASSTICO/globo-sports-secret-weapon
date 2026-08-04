from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from cogs.top25_roles import (
    RANK_ROLE_PREFIX,
    TOP25_ROLE_COLOR,
    TOP25_ROLE_NAME,
    rank_role_name,
    standings_signature,
)
from database import Database, utc_now


class Top25VacancyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "vacancy.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.guild_id = 9001
        self.tournament_id = await self.db.execute(
            """
            INSERT INTO tournaments(
                guild_id,name,mode,format,max_teams,best_of,status,
                created_by,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                self.guild_id,
                "Top 25",
                "5v5",
                "round robin",
                6,
                3,
                "completed",
                1,
                utc_now(),
            ),
        )
        for rank in range(1, 26):
            points = 200 - rank
            await self.db.execute(
                """
                INSERT INTO placement_rankings(
                    tournament_id,rank_number,team_position,team_id,user_id,
                    display_name,performance_points,generated_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    self.tournament_id,
                    rank,
                    1,
                    1,
                    1000 + rank,
                    f"Ranked {rank}",
                    points,
                    utc_now(),
                ),
            )
        for user_id, name, points in (
            (2001, "wilhelm", 108),
            (2002, "Doug", 81),
            (2003, "Reserve", 50),
        ):
            await self.db.execute(
                """
                INSERT INTO placement_rankings(
                    tournament_id,rank_number,team_position,team_id,user_id,
                    display_name,performance_points,generated_at
                ) VALUES(?,NULL,?,?,?,?,?,?)
                """,
                (
                    self.tournament_id,
                    6,
                    2,
                    user_id,
                    name,
                    points,
                    utc_now(),
                ),
            )

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_two_vacancies_compact_and_promote_best_reserves(self):
        first = await self.db.vacate_top25_rank(
            guild_id=self.guild_id,
            user_id=1013,
            actor_id=99,
            reason="Voluntary departure",
        )
        second = await self.db.vacate_top25_rank(
            guild_id=self.guild_id,
            user_id=1019,
            actor_id=99,
            reason="Voluntary departure",
        )
        self.assertEqual(first["promoted"]["display_name"], "wilhelm")
        self.assertEqual(second["promoted"]["display_name"], "Doug")

        ranks = await self.db.fetchall(
            """
            SELECT rank_number,user_id
              FROM placement_rankings
             WHERE tournament_id=? AND rank_number IS NOT NULL
             ORDER BY rank_number
            """,
            (self.tournament_id,),
        )
        self.assertEqual([row["rank_number"] for row in ranks], list(range(1, 26)))
        self.assertEqual(ranks[23]["user_id"], 2001)
        self.assertEqual(ranks[24]["user_id"], 2002)
        retired = await self.db.fetchall(
            """
            SELECT user_id,status FROM top25_rank_status
             WHERE guild_id=? ORDER BY user_id
            """,
            (self.guild_id,),
        )
        self.assertEqual(
            [(row["user_id"], row["status"]) for row in retired],
            [(1013, "vacated"), (1019, "vacated")],
        )
        audits = await self.db.fetchone(
            """
            SELECT COUNT(*) total FROM audit_log
             WHERE guild_id=? AND action='top25.rank_vacated'
            """,
            (self.guild_id,),
        )
        self.assertEqual(audits["total"], 2)

    async def test_active_challenge_blocks_vacancy(self):
        await self.db.execute(
            """
            INSERT INTO challenges(
                guild_id,challenger_id,defender_id,challenger_rank,
                defender_rank,status,created_at
            ) VALUES(?,?,?,?,?,'pending',?)
            """,
            (self.guild_id, 1013, 1012, 13, 12, utc_now()),
        )
        with self.assertRaisesRegex(ValueError, "must be resolved"):
            await self.db.vacate_top25_rank(
                guild_id=self.guild_id,
                user_id=1013,
                actor_id=99,
                reason="Voluntary departure",
            )

    def test_standings_signature_is_stable_and_rank_sensitive(self):
        rows = [
            {"rank_number": 1, "user_id": 101, "display_name": "Alpha"},
            {"rank_number": 2, "user_id": 202, "display_name": "Beta"},
        ]
        original = standings_signature(1, rows)
        self.assertEqual(original, standings_signature(1, list(rows)))

        moved = [
            {"rank_number": 1, "user_id": 202, "display_name": "Beta"},
            {"rank_number": 2, "user_id": 101, "display_name": "Alpha"},
        ]
        self.assertNotEqual(original, standings_signature(1, moved))
        self.assertNotEqual(original, standings_signature(2, rows))

    def test_role_identity_is_blood_red_and_numbered(self):
        self.assertEqual(TOP25_ROLE_NAME, "🔴┃TOP 25")
        self.assertEqual(TOP25_ROLE_COLOR, 0xFF1F3D)
        self.assertEqual(RANK_ROLE_PREFIX, "🏆┃𝗥𝗔𝗡𝗞 #")
        self.assertEqual(rank_role_name(1), "🏆┃𝗥𝗔𝗡𝗞 #𝟬𝟭")
        self.assertEqual(rank_role_name(25), "🏆┃𝗥𝗔𝗡𝗞 #𝟮𝟱")
