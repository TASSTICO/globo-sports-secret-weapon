import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cogs.challenge_badges import ChallengeBadgeCog
from database import Database, utc_now


class _FakeMessage:
    def __init__(self, message_id, channel, author, embeds):
        self.id = message_id
        self.channel = channel
        self.author = author
        self.embeds = embeds


class _FakeDMChannel:
    def __init__(self):
        self.id = 7001
        self.messages = []

    async def history(self, limit=30):
        for message in list(reversed(self.messages))[:limit]:
            yield message


class _FakeRecipient:
    def __init__(self, user_id, bot_user):
        self.id = user_id
        self.dm_channel = _FakeDMChannel()
        self._bot_user = bot_user

    async def create_dm(self):
        return self.dm_channel

    async def send(self, *args, **kwargs):
        message = _FakeMessage(
            8000 + len(self.dm_channel.messages),
            self.dm_channel,
            self._bot_user,
            [kwargs["embed"]],
        )
        self.dm_channel.messages.append(message)
        return message


class _FakeGuild:
    def __init__(self, guild_id, recipient):
        self.id = guild_id
        self._recipient = recipient

    def get_member(self, user_id):
        return self._recipient if user_id == self._recipient.id else None


class _FakeBot:
    def __init__(self, db, guild, recipient):
        self.db = db
        self.user = SimpleNamespace(id=9999)
        self._guild = guild
        self._recipient = recipient

    def get_guild(self, guild_id):
        return self._guild if guild_id == self._guild.id else None

    def get_user(self, user_id):
        return self._recipient if user_id == self._recipient.id else None

    async def fetch_user(self, user_id):
        return self.get_user(user_id)

    def get_cog(self, name):
        return None


class PrivateBadgeDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "private-badges.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.guild_id = 77
        self.user_id = 1001
        tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,
               created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                self.guild_id,
                "Private badge seed",
                "3v3",
                "ladder",
                25,
                3,
                "live",
                1,
                utc_now(),
            ),
        )
        self.challenge_id = await self.db.execute(
            """INSERT INTO challenges(
               guild_id,challenger_id,defender_id,challenger_rank,
               defender_rank,status,created_at)
               VALUES(?,?,?,?,?,'completed',?)""",
            (self.guild_id, self.user_id, 1002, 15, 12, utc_now()),
        )
        package_id = await self.db.execute(
            """INSERT INTO ladder_evidence_packages(
               guild_id,challenge_id,revision,status,active,
               challenger_score,defender_score,submitted_by,
               source_channel_id,source_message_id,created_at,updated_at)
               VALUES(?,?,1,'approved',0,2,0,?,?,?,?,?)""",
            (
                self.guild_id,
                self.challenge_id,
                self.user_id,
                500,
                600,
                utc_now(),
                utc_now(),
            ),
        )
        item_id = await self.db.execute(
            """INSERT INTO ladder_evidence_items(
               package_id,game_number,source_attachment_id,
               original_filename,source_url,content_hash,
               archive_channel_id,archive_message_id,archive_url,
               archive_hash,archived_at,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                package_id,
                1,
                701,
                "game.png",
                "https://example/game.png",
                "a" * 64,
                800,
                900,
                "https://example/archive.png",
                "a" * 64,
                utc_now(),
                utc_now(),
            ),
        )
        for index, (code, rarity) in enumerate(
            (("first_blood", "common"), ("brace", "uncommon")),
            1,
        ):
            award_id = await self.db.execute(
                """INSERT INTO badge_award_events(
                   guild_id,user_id,badge_code,rarity,challenge_id,
                   evidence_item_id,game_number,event_type,reverses_event_id,
                   operation_key,created_at)
                   VALUES(?,?,?,?,?,?,1,'APPLY',NULL,?,?)""",
                (
                    self.guild_id,
                    self.user_id,
                    code,
                    rarity,
                    self.challenge_id,
                    item_id,
                    f"private-delivery-{index}",
                    utc_now(),
                ),
            )
            await self.db.execute(
                """INSERT INTO badge_private_delivery_receipts(
                   guild_id,challenge_id,user_id,award_event_id,status,
                   created_at,updated_at)
                   VALUES(?,?,?,?,'PENDING',?,?)""",
                (
                    self.guild_id,
                    self.challenge_id,
                    self.user_id,
                    award_id,
                    utc_now(),
                    utc_now(),
                ),
            )
        bot_user = SimpleNamespace(id=9999)
        self.recipient = _FakeRecipient(self.user_id, bot_user)
        self.guild = _FakeGuild(self.guild_id, self.recipient)
        self.bot = _FakeBot(self.db, self.guild, self.recipient)
        self.bot.user = bot_user
        self.cog = ChallengeBadgeCog.__new__(ChallengeBadgeCog)
        self.cog.bot = self.bot

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_one_grouped_dm_is_exactly_once(self):
        await self.cog.dispatch_pending_private_badges(
            self.guild_id,
            self.challenge_id,
        )
        self.assertEqual(len(self.recipient.dm_channel.messages), 1)
        description = self.recipient.dm_channel.messages[0].embeds[0].description
        self.assertIn("First Blood", description)
        self.assertIn("Double Impact", description)
        rows = await self.db.fetchall(
            """SELECT status,message_id
               FROM badge_private_delivery_receipts
               WHERE challenge_id=? AND user_id=?""",
            (self.challenge_id, self.user_id),
        )
        self.assertEqual({row["status"] for row in rows}, {"SENT"})
        self.assertEqual(len({row["message_id"] for row in rows}), 1)

        await self.cog.dispatch_pending_private_badges(
            self.guild_id,
            self.challenge_id,
        )
        self.assertEqual(len(self.recipient.dm_channel.messages), 1)


if __name__ == "__main__":
    unittest.main()
