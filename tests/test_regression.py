from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import ast
from types import SimpleNamespace

os.environ.setdefault("DISCORD_TOKEN", "offline-test-token")

import discord
from discord.ext import commands

from bot import EXTENSIONS
from database import Database
from cogs.stat_scanner import StatScannerCog


BASELINE_COMMANDS = {
    "admin audit", "admin health", "admin modules", "availability report", "availability set",
    "checkin post", "checkin refresh", "checkin report", "commissioner backup", "commissioner dashboard",
    "draft pick", "draft start", "draft status", "event close", "event create", "event info", "event list",
    "event open", "event timing", "match approve", "match generate-round-robin", "match report",
    "match schedule", "match standings", "permissions configure", "permissions matrix", "permissions status",
    "permissions test-member", "player eligibility", "player lookup", "player register-card", "player search",
    "playercard link", "playercard lookup", "playercard publish", "registration post", "registration report",
    "schedule add-match", "schedule clear", "schedule delete-match", "schedule history", "schedule import",
    "schedule lock", "schedule move", "schedule publish", "schedule top25-preset", "schedule validate",
    "schedule view", "settings set-channel", "settings set-role", "settings show", "setup diagnose-roles",
    "setup map-role", "setup role-report", "setup scan-roles", "stats calculate-placement",
    "stats leaderboard", "stats placement", "stats set", "team add-five", "team add-names", "team captain",
    "team create", "team create-six", "team delete", "team link-five", "team list", "team lock",
    "team publish", "team remove", "team rename", "top25 accept", "top25 challenge",
    "trophy award", "trophy showcase", "vision assign-owner", "vision configure", "vision queue",
    "vision scan-history", "vision status",
}

REQUIRED_NEW_COMMANDS = {
    "event-wizard start", "event-wizard timing", "event-wizard review", "event-wizard commit",
    "replacement join", "replacement list", "replacement offer", "replacement accept",
    "live post", "live start", "live score", "live submit-scoreboard", "live review-scoreboard",
    "career profile", "career record-match", "team my-team", "team create-headquarters",
    "admin preflight", "team add", "team validate", "team sync-headquarters",
    "bracket generate", "bracket report", "bracket view",
    "replacement post-opening", "replacement openings",
    "stat-scan submit", "stat-scan review", "stat-scan assign", "stat-scan approve",
    "stat-scan reject", "stat-key show", "stat-key set",
    "stat-scan queue", "stat-scan validate", "stat-scan event-audit", "stat-scan export",
    "operations dashboard", "operations recover", "operations preflight", "operations rehearse",
    "event-state set", "event-state history", "dispute open", "dispute list", "dispute resolve",
    "match-room create", "match-room close", "match-correction apply", "match-correction history",
    "playercard-form create", "playercard-form template", "playercard-form options",
    "playercard-form post-panel", "playercard-form import-existing",
    "playercard-form sync-access",
    "badge showcase", "badge review-game", "stat-scan reader-test",
}


class TestBot(commands.Bot):
    def __init__(self, database_path: str):
        super().__init__(command_prefix="!", intents=discord.Intents.none())
        self.db = Database(database_path)


class RegressionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "legacy.db")

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def test_migrations_preserve_legacy_rows_and_are_idempotent(self):
        connection = sqlite3.connect(self.db_path)
        connection.execute("CREATE TABLE guild_settings(guild_id INTEGER,setting_key TEXT,setting_value TEXT,PRIMARY KEY(guild_id,setting_key))")
        connection.execute("INSERT INTO guild_settings VALUES(1,'staff_role_id','123')")
        connection.commit(); connection.close()
        db = Database(self.db_path)
        await db.connect(); await db.create_tables(); await db.create_tables()
        row = await db.fetchone("SELECT setting_value FROM guild_settings WHERE guild_id=1 AND setting_key='staff_role_id'")
        self.assertEqual(row["setting_value"], "123")
        versions = await db.fetchall("SELECT version FROM schema_migrations")
        applied_versions = [row["version"] for row in versions]
        self.assertEqual(
            applied_versions,
            list(range(1, max(applied_versions) + 1)),
        )
        workflow_tables = {
            row["name"]
            for row in await db.fetchall(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name IN (
                       'match_workflow','match_workflow_transitions',
                       'event_participants'
                   )"""
            )
        }
        self.assertEqual(
            workflow_tables,
            {
                "match_workflow",
                "match_workflow_transitions",
                "event_participants",
            },
        )
        await db.execute(
            "INSERT INTO tournaments(guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at) "
            "VALUES(1,'Position migration','5v5','round_robin',6,3,'draft',1,'now')"
        )
        tournament = await db.fetchone("SELECT id FROM tournaments WHERE name='Position migration'")
        await db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,'Test Team','⚽')",
            (tournament["id"],),
        )
        team = await db.fetchone("SELECT id FROM teams WHERE name='Test Team'")
        await db.execute(
            "INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub) "
            "VALUES(?,?,?,?,?,0)",
            (tournament["id"], team["id"], 10, "Legacy Forward", "Forward"),
        )
        await db.execute("DELETE FROM schema_migrations WHERE version=8")
        await db._apply_versioned_migrations()
        migrated = await db.fetchone("SELECT position FROM roster_members WHERE user_id=10")
        self.assertEqual(migrated["position"], "Attacker")
        self.assertEqual((await db.fetchone("PRAGMA integrity_check"))[0], "ok")
        self.assertEqual(len(list((Path(self.temp.name) / "backups").glob("*.db"))), 1)
        await db.close()

    async def test_online_backup_is_restorable(self):
        db = Database(self.db_path)
        await db.connect(); await db.create_tables()
        await db.set_setting(7, "example", "preserved")
        backup = await db.backup(reason="test")
        restored = sqlite3.connect(backup)
        value = restored.execute("SELECT setting_value FROM guild_settings WHERE guild_id=7 AND setting_key='example'").fetchone()[0]
        restored.close()
        self.assertEqual(value, "preserved")
        backup_root = Path(self.temp.name) / "backups"
        self.assertEqual(len(list((backup_root / "daily").glob("*.db"))), 1)
        self.assertEqual(len(list((backup_root / "weekly").glob("*.db"))), 1)
        await db.close()

    async def test_top25_queries_use_real_placement_ranking_keys(self):
        source = (Path(__file__).parents[1] / "cogs" / "top25.py").read_text(encoding="utf-8")
        self.assertNotIn("generated_at DESC,id", source)
        self.assertNotIn("UPDATE placement_rankings SET rank_number=? WHERE id=?", source)

    async def test_stat_image_render_quarantine_rules(self):
        valid_pc = SimpleNamespace(
            filename="pc.png", content_type="image/png", size=2_000_000,
            width=1920, height=1080,
        )
        valid_phone = SimpleNamespace(
            filename="phone.jpg", content_type="image/jpeg", size=4_000_000,
            width=3024, height=4032,
        )
        corrupt = SimpleNamespace(
            filename="broken.png", content_type="image/png", size=1200,
            width=None, height=None,
        )
        unsupported = SimpleNamespace(
            filename="phone.heic", content_type="image/heic", size=3_000_000,
            width=3024, height=4032,
        )
        tiny = SimpleNamespace(
            filename="thumbnail.jpg", content_type="image/jpeg", size=5000,
            width=120, height=90,
        )
        self.assertIsNone(StatScannerCog.attachment_problem(valid_pc))
        self.assertIsNone(StatScannerCog.attachment_problem(valid_phone))
        self.assertIn("not rendered", StatScannerCog.attachment_problem(corrupt))
        self.assertIn("unsupported", StatScannerCog.attachment_problem(unsupported))
        self.assertIn("too small", StatScannerCog.attachment_problem(tiny))

    async def test_every_cog_loads_and_commands_register(self):
        bot = TestBot(self.db_path)
        await bot.db.connect(); await bot.db.create_tables()

        async def ready_immediately():
            return None
        async def no_network_channel_lookup(_channel_id):
            return None
        bot.wait_until_ready = ready_immediately
        bot.fetch_channel = no_network_channel_lookup
        loaded: list[str] = []
        try:
            for extension in EXTENSIONS:
                await bot.load_extension(extension)
                loaded.append(extension)
            names = {command.qualified_name for command in bot.tree.walk_commands()
                     if not isinstance(command, discord.app_commands.Group)}
            self.assertTrue(BASELINE_COMMANDS <= names, sorted(BASELINE_COMMANDS - names))
            self.assertTrue(REQUIRED_NEW_COMMANDS <= names, sorted(REQUIRED_NEW_COMMANDS - names))
            self.assertEqual(len(names), len(set(names)))
        finally:
            for extension in reversed(loaded):
                await bot.unload_extension(extension)
            await bot.db.close()
            await bot.close()

    async def test_every_python_file_compiles_and_source_has_no_tokens(self):
        root = Path(__file__).parents[1]
        files = [path for path in root.rglob("*.py") if ".deps" not in path.parts and ".venv" not in path.parts]
        self.assertGreaterEqual(len(files), 27)
        forbidden = ("Bot " + "Token", "discord.com/api/" + "webhooks/")
        for path in files:
            source = path.read_text(encoding="utf-8-sig")
            ast.parse(source, filename=str(path))
            for marker in forbidden:
                self.assertNotIn(marker, source, str(path))

    async def test_public_runtime_source_has_no_mojibake(self):
        root = Path(__file__).parents[1]
        runtime_files = [root / "bot.py", *(root / "cogs").glob("*.py")]
        broken_fragments = ("\u00c3", "\u00c2", "\u00e2\u20ac", "\u00f0\u0178")
        for path in runtime_files:
            source = path.read_text(encoding="utf-8-sig")
            for marker in broken_fragments:
                self.assertNotIn(marker, source, str(path))


if __name__ == "__main__":
    unittest.main()
