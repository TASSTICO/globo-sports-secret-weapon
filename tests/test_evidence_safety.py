from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest

pil_stub = ModuleType("PIL")
pil_stub.Image = object()
sys.modules.setdefault("PIL", pil_stub)

from cogs.stat_scanner import individual_game_number

from database import Database
from evidence_safety import EvidenceSafety


class EvidenceSafetyTests(unittest.IsolatedAsyncioTestCase):
    def test_individual_game_caption_is_not_a_series_result(self):
        self.assertEqual(
            individual_game_number(
                "Match 11 — Individual Game 3 — Team B 2-1 Team D"
            ),
            3,
        )
        self.assertEqual(
            individual_game_number("Match 11 — missing game 3 evidence"),
            3,
        )
        self.assertIsNone(
            individual_game_number("Match 11 — Series Team D 2-1 Team B")
        )
        self.assertIsNone(
            individual_game_number("Match 11 — Games 2 and 3")
        )
        self.assertIsNone(
            individual_game_number("Game 2 screenshot and Game 3 screenshot")
        )

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "evidence.db")
        self.db = Database(self.path)
        await self.db.connect()
        await self.db.create_tables()
        self.safety = EvidenceSafety(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def register(
        self, attachment_id: int, content_hash: str, message_id: int = 100
    ):
        return await self.safety.register(
            guild_id=1,
            channel_id=2,
            message_id=message_id,
            attachment_id=attachment_id,
            submitted_by=3,
            filename="scoreboard.webp",
            attachment_url=f"https://cdn.example/{attachment_id}",
            content_hash=content_hash,
            perceptual_hash="a" * 144,
        )

    async def test_attachment_retry_returns_original_record(self):
        first = await self.register(10, "hash-a")
        second = await self.register(10, "hash-a")
        self.assertEqual(first.state, "RECEIVED")
        self.assertEqual(second.state, "DUPLICATE")
        self.assertEqual(second.duplicate_of_id, first.evidence_id)
        count = await self.db.fetchone(
            "SELECT COUNT(*) total FROM competition_evidence"
        )
        self.assertEqual(count["total"], 1)

    async def test_same_file_with_new_name_is_exact_duplicate(self):
        first = await self.register(10, "hash-a")
        second = await self.register(11, "hash-a", message_id=101)
        self.assertEqual(second.state, "DUPLICATE")
        self.assertEqual(second.duplicate_of_id, first.evidence_id)

    async def test_concurrent_duplicate_intake_creates_one_record(self):
        results = await asyncio.gather(
            self.register(20, "hash-b", message_id=200),
            self.register(21, "hash-b", message_id=201),
        )
        self.assertEqual(
            sorted(result.state for result in results),
            ["DUPLICATE", "RECEIVED"],
        )
        count = await self.db.fetchone(
            "SELECT COUNT(*) total FROM competition_evidence "
            "WHERE content_hash='hash-b'"
        )
        self.assertEqual(count["total"], 1)

    async def test_application_result_is_reused(self):
        claimed, _ = await self.safety.claim_operation(
            operation_key="stats:42",
            guild_id=1,
            operation_type="PLAYER_STATS_APPROVAL",
            entity_type="stat_batch",
            entity_id=42,
            actor_id=3,
        )
        self.assertTrue(claimed)
        await self.safety.complete_operation("stats:42", {"rows": 10})
        claimed_again, payload = await self.safety.claim_operation(
            operation_key="stats:42",
            guild_id=1,
            operation_type="PLAYER_STATS_APPROVAL",
            entity_type="stat_batch",
            entity_id=42,
            actor_id=3,
        )
        self.assertFalse(claimed_again)
        self.assertEqual(payload, {"rows": 10})

    async def test_quarantine_requires_known_reason_code(self):
        with self.assertRaises(ValueError):
            await self.safety.register(
                guild_id=1,
                channel_id=2,
                message_id=300,
                attachment_id=30,
                submitted_by=3,
                filename="bad.webp",
                attachment_url="https://cdn.example/30",
                content_hash="hash-c",
                perceptual_hash=None,
                state="NEEDS_REVIEW",
                reasons=("UNKNOWN_REASON",),
            )
