from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from database import Database


class DatabaseTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "transactions.db"))
        await self.db.connect()
        assert self.db.connection
        await self.db.connection.execute(
            """CREATE TABLE tx_events(
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   actor TEXT NOT NULL,
                   phase TEXT NOT NULL
               )"""
        )
        await self.db.connection.commit()

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_transaction_commits_successful_writes(self):
        async with self.db.transaction() as db:
            await db.execute(
                "INSERT INTO tx_events(actor,phase) VALUES(?,?)",
                ("alpha", "committed"),
            )

        rows = await self.db.fetchall("SELECT actor,phase FROM tx_events ORDER BY id")
        self.assertEqual(
            [(row["actor"], row["phase"]) for row in rows],
            [("alpha", "committed")],
        )

    async def test_transaction_rolls_back_on_exception(self):
        with self.assertRaisesRegex(RuntimeError, "force rollback"):
            async with self.db.transaction() as db:
                await db.execute(
                    "INSERT INTO tx_events(actor,phase) VALUES(?,?)",
                    ("beta", "pending"),
                )
                raise RuntimeError("force rollback")

        rows = await self.db.fetchall("SELECT actor,phase FROM tx_events ORDER BY id")
        self.assertEqual(rows, [])

    async def test_transaction_serializes_concurrent_writers(self):
        async def writer(actor: str, pause: float) -> None:
            async with self.db.transaction() as db:
                await db.execute(
                    "INSERT INTO tx_events(actor,phase) VALUES(?,?)",
                    (actor, "start"),
                )
                await asyncio.sleep(pause)
                await db.execute(
                    "INSERT INTO tx_events(actor,phase) VALUES(?,?)",
                    (actor, "end"),
                )

        await asyncio.gather(writer("first", 0.05), writer("second", 0.01))

        rows = await self.db.fetchall("SELECT actor,phase FROM tx_events ORDER BY id")
        self.assertEqual(
            [(row["actor"], row["phase"]) for row in rows],
            [
                ("first", "start"),
                ("first", "end"),
                ("second", "start"),
                ("second", "end"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
