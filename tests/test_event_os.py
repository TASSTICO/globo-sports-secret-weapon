from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cogs.brackets import BracketCog
from database import Database, utc_now
from event_presets import EVENT_PRESETS, preset_for, required_game_sheets


class EventPresetTests(unittest.TestCase):
    def test_four_production_presets_are_valid(self):
        self.assertEqual(
            set(EVENT_PRESETS), {"1v1", "3v3_byot", "5v5_draft", "5v5_rush"}
        )
        for preset in EVENT_PRESETS.values():
            self.assertLessEqual(preset.min_entrants, preset.preferred_entrants)
            self.assertLessEqual(preset.preferred_entrants, preset.max_entrants)
            self.assertLessEqual(preset.min_teams, preset.preferred_teams)
            self.assertLessEqual(preset.preferred_teams, preset.max_teams)
            self.assertEqual(preset.final_best_of % 2, 1)

    def test_aliases_and_game_sheet_math(self):
        self.assertEqual(preset_for("draft").key, "5v5_draft")
        self.assertEqual(preset_for("3v3").starters, 3)
        self.assertEqual(required_game_sheets(3), 2)
        self.assertEqual(required_game_sheets(5), 3)
        with self.assertRaises(ValueError):
            required_game_sheets(2)


class EventOSDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "event-os.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.bot = SimpleNamespace(db=self.db)

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_migrations_and_bracket_match_link(self):
        migration = await self.db.fetchone(
            "SELECT name FROM schema_migrations WHERE version=27"
        )
        self.assertEqual(migration["name"], "event_team_building")
        tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
               VALUES(1,'Cup','1v1','single_elimination',8,3,'draft',1,?)""",
            (utc_now(),),
        )
        teams = []
        for name in ("A", "B", "C", "D"):
            teams.append(
                await self.db.execute(
                    """INSERT INTO teams(tournament_id,name,emoji)
                       VALUES(?,?,?)""",
                    (tournament_id, name, "⚽"),
                )
            )
        cog = BracketCog(self.bot)
        round_id = await cog._create_round(tournament_id, teams, 1)
        bracket_count = await self.db.fetchone(
            "SELECT COUNT(*) n FROM bracket_matches WHERE bracket_round_id=?",
            (round_id,),
        )
        canonical = await self.db.fetchall(
            """SELECT bracket_match_id,phase_id,status,evidence_state
               FROM matches WHERE tournament_id=? ORDER BY schedule_order""",
            (tournament_id,),
        )
        self.assertEqual(bracket_count["n"], 2)
        self.assertEqual(len(canonical), 2)
        self.assertTrue(all(row["bracket_match_id"] for row in canonical))
        self.assertTrue(all(row["phase_id"] for row in canonical))
        self.assertTrue(all(row["evidence_state"] == "missing" for row in canonical))


if __name__ == "__main__":
    unittest.main()
