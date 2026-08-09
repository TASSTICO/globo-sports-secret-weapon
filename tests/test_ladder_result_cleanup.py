import unittest
from types import SimpleNamespace

from cogs.top25 import Top25Cog


class _CleanupMessage:
    def __init__(self):
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _CleanupChannel:
    def __init__(self, message):
        self.message = message

    async def fetch_message(self, message_id):
        if message_id != 600:
            raise AssertionError(f"Unexpected message id {message_id}")
        return self.message


class _CleanupDB:
    def __init__(self, *, status="approved", archived=3):
        self.status = status
        self.archived = archived
        self.executions = []

    async def fetchone(self, sql, params=()):
        if "FROM ladder_evidence_packages" in sql:
            return {
                "id": 1,
                "guild_id": 77,
                "challenge_id": 9,
                "status": self.status,
                "reviewed_by": 42,
                "source_channel_id": 500,
                "source_message_id": 600,
            }
        if "FROM ladder_evidence_items" in sql:
            return {"total": 3, "archived": self.archived}
        raise AssertionError(f"Unexpected query: {sql}")

    async def execute(self, sql, params=()):
        self.executions.append((sql, params))


class _CleanupBot:
    def __init__(self, db):
        self.db = db
        self.user = SimpleNamespace(id=999)
        self.message = _CleanupMessage()
        self.channel = _CleanupChannel(self.message)

    def get_channel(self, channel_id):
        return self.channel if channel_id == 500 else None

    async def fetch_channel(self, channel_id):
        return self.get_channel(channel_id)


class LadderResultCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_approved_fully_archived_submission_is_removed_once(self):
        db = _CleanupDB()
        bot = _CleanupBot(db)
        cog = Top25Cog.__new__(Top25Cog)
        cog.bot = bot

        removed = await cog._remove_archived_ladder_source_submission(1)

        self.assertTrue(removed)
        self.assertTrue(bot.message.deleted)
        self.assertEqual(len(db.executions), 1)
        self.assertIn("source_removed", db.executions[0][0])
        self.assertIn("ladder-source-removed:1", db.executions[0][1])

    async def test_unarchived_submission_is_never_removed(self):
        db = _CleanupDB(archived=2)
        bot = _CleanupBot(db)
        cog = Top25Cog.__new__(Top25Cog)
        cog.bot = bot

        removed = await cog._remove_archived_ladder_source_submission(1)

        self.assertFalse(removed)
        self.assertFalse(bot.message.deleted)
        self.assertEqual(db.executions, [])

    async def test_pending_submission_is_never_removed(self):
        db = _CleanupDB(status="pending")
        bot = _CleanupBot(db)
        cog = Top25Cog.__new__(Top25Cog)
        cog.bot = bot

        removed = await cog._remove_archived_ladder_source_submission(1)

        self.assertFalse(removed)
        self.assertFalse(bot.message.deleted)
        self.assertEqual(db.executions, [])


if __name__ == "__main__":
    unittest.main()
