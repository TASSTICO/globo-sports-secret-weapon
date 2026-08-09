from __future__ import annotations

import ast
from pathlib import Path
import tempfile
import unittest

from database import Database, utc_now


ROOT = Path(__file__).resolve().parents[1]
GUILD_ID = 1513600555690234030
STAFF_ID = 10


def load_rebuild_method():
    module = ast.parse(
        (ROOT / "cogs" / "stat_scanner.py").read_text(encoding="utf-8")
    )
    for node in module.body:
        if isinstance(node, ast.ClassDef) and node.name == "StatScannerCog":
            for item in node.body:
                if (
                    isinstance(item, ast.AsyncFunctionDef)
                    and item.name == "_rebuild_event_totals_in_transaction"
                ):
                    isolated = ast.Module(body=[item], type_ignores=[])
                    ast.fix_missing_locations(isolated)
                    namespace = {"utc_now": utc_now}
                    exec(compile(isolated, "<stat-projection>", "exec"), namespace)
                    return namespace[item.name]
    raise AssertionError("Atomic event projection method was not found.")


class StatProjectionSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "projection.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.rebuild = load_rebuild_method()
        self.tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
                   guild_id,name,mode,format,max_teams,best_of,status,
                   created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                GUILD_ID,
                "Projection Safety",
                "5v5",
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
            (self.tournament_id, "Home", "H"),
        )
        self.team2 = await self.db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
            (self.tournament_id, "Away", "A"),
        )
        self.match1 = await self.db.execute(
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
                1,
            ),
        )
        self.match2 = await self.db.execute(
            """INSERT INTO matches(
                   tournament_id,round_number,team1_id,team2_id,best_of,
                   team1_score,team2_score,status)
               VALUES(?,?,?,?,?,?,?,'completed')""",
            (
                self.tournament_id,
                2,
                self.team1,
                self.team2,
                3,
                0,
                2,
            ),
        )

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_fill_in_and_multi_team_stats_are_combined(self):
        rostered_user = 1001
        fill_in_user = 1002
        await self.db.execute(
            """INSERT INTO roster_members(
                   tournament_id,team_id,user_id,display_name)
               VALUES(?,?,?,?)""",
            (self.tournament_id, self.team1, rostered_user, "Rostered"),
        )
        await self.db.execute(
            """INSERT INTO player_profiles(
                   guild_id,user_id,rematch_name,created_at,updated_at)
               VALUES(?,?,?,?,?)""",
            (GUILD_ID, fill_in_user, "FillIn", utc_now(), utc_now()),
        )
        for match_id, user_id, team_id, goals in (
            (self.match1, rostered_user, self.team1, 1),
            (self.match2, rostered_user, self.team2, 2),
            (self.match2, fill_in_user, self.team2, 3),
        ):
            await self.db.execute(
                """INSERT INTO career_match_stats(
                       match_id,guild_id,user_id,team_id,goals,approved_at)
                   VALUES(?,?,?,?,?,?)""",
                (match_id, GUILD_ID, user_id, team_id, goals, utc_now()),
            )
        weights = {
            "goals_weight": 3,
            "assists_weight": 2,
            "interceptions_weight": 1,
            "saves_weight": 1,
            "wins_weight": 2,
            "mvps_weight": 2,
        }
        async with self.db._write_lock:
            await self.db.connection.execute("BEGIN IMMEDIATE")
            await self.rebuild(
                None,
                self.db.connection,
                GUILD_ID,
                self.tournament_id,
                STAFF_ID,
                weights,
            )
            await self.db.connection.commit()
        rows = await self.db.fetchall(
            """SELECT * FROM player_event_stats
               WHERE tournament_id=? ORDER BY user_id""",
            (self.tournament_id,),
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["goals"], 3)
        self.assertEqual(rows[0]["team_id"], self.team1)
        self.assertEqual(rows[1]["display_name"], "FillIn")
        self.assertEqual(rows[1]["goals"], 3)
        self.assertEqual(rows[1]["team_id"], self.team2)

    async def test_projection_rebuild_rolls_back_as_one_unit(self):
        await self.db.execute(
            """INSERT INTO player_event_stats(
                   tournament_id,team_id,user_id,display_name,goals,
                   updated_by,updated_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                self.tournament_id,
                self.team1,
                999,
                "Sentinel",
                9,
                STAFF_ID,
                utc_now(),
            ),
        )
        weights = {
            "goals_weight": 3,
            "assists_weight": 2,
            "interceptions_weight": 1,
            "saves_weight": 1,
            "wins_weight": 2,
            "mvps_weight": 2,
        }
        async with self.db._write_lock:
            await self.db.connection.execute("BEGIN IMMEDIATE")
            await self.rebuild(
                None,
                self.db.connection,
                GUILD_ID,
                self.tournament_id,
                STAFF_ID,
                weights,
            )
            await self.db.connection.rollback()
        row = await self.db.fetchone(
            """SELECT goals FROM player_event_stats
               WHERE tournament_id=? AND display_name='Sentinel'""",
            (self.tournament_id,),
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["goals"], 9)


if __name__ == "__main__":
    unittest.main()
