import unittest
from types import SimpleNamespace

from cogs.top25 import DEFAULT_CLUBHOUSE_CHANNEL_ID, Top25Cog


class _RecapMessage:
    def __init__(self, message_id, author, embed):
        self.id = message_id
        self.author = author
        self.embeds = [embed]
        self.edit_count = 0

    async def edit(self, *, embed):
        self.embeds = [embed]
        self.edit_count += 1


class _RecapChannel:
    def __init__(self, bot_user):
        self.id = DEFAULT_CLUBHOUSE_CHANNEL_ID
        self._bot_user = bot_user
        self.messages = []

    async def send(self, *, embed):
        message = _RecapMessage(
            9100 + len(self.messages),
            self._bot_user,
            embed,
        )
        self.messages.append(message)
        return message

    async def history(self, limit=75):
        for message in list(reversed(self.messages))[:limit]:
            yield message


class _RecapDB:
    async def get_setting(self, guild_id, key):
        if key == "announcements_channel_id":
            return "9001"
        return None

    async def fetchone(self, sql, params=()):
        if "FROM ladder_challenge_details" in sql:
            return {
                "challenger_score": 2,
                "defender_score": 1,
                "evidence_url": (
                    "https://example/game-1.png\n"
                    "https://example/game-2.png\n"
                    "https://example/game-3.png"
                ),
            }
        if "FROM placement_rankings" in sql:
            return {"rank_number": 10 if int(params[1]) == 1001 else 11}
        if "FROM challenge_player_stats" in sql:
            if int(params[1]) == 1001:
                return {
                    "matches": 1,
                    "wins": 1,
                    "losses": 0,
                    "games_won": 2,
                    "games_lost": 1,
                    "current_streak": 1,
                    "best_streak": 1,
                    "ranks_climbed": 2,
                    "goals": 4,
                    "assists": 2,
                    "interceptions": 9,
                    "saves": 0,
                    "mvps": 1,
                }
            return {
                "matches": 1,
                "wins": 0,
                "losses": 1,
                "games_won": 1,
                "games_lost": 2,
                "current_streak": 0,
                "best_streak": 0,
                "ranks_climbed": 0,
                "goals": 3,
                "assists": 1,
                "interceptions": 8,
                "saves": 1,
                "mvps": 0,
            }
        raise AssertionError(f"Unexpected query: {sql}")


class _RecapBot:
    def __init__(self):
        self.user = SimpleNamespace(id=9999)
        self.db = _RecapDB()
        self.channel = _RecapChannel(self.user)

    def get_channel(self, channel_id):
        return self.channel if channel_id == self.channel.id else None


class LadderRecapTests(unittest.IsolatedAsyncioTestCase):
    async def test_recap_contains_only_ladder_profiles_and_edits_on_retry(self):
        bot = _RecapBot()
        cog = Top25Cog.__new__(Top25Cog)
        cog.bot = bot
        row = {
            "id": 7,
            "guild_id": 77,
            "challenger_id": 1001,
            "defender_id": 1002,
        }
        delivered = await cog.post_challenge_recap(
            row,
            "Challenger won; rankings shifted.",
            "<@1001> moves to **#10**.",
        )
        self.assertTrue(delivered)
        self.assertEqual(len(bot.channel.messages), 1)
        embed = bot.channel.messages[0].embeds[0]
        rendered = "\n".join(
            [embed.title or "", embed.description or ""]
            + [field.name + "\n" + field.value for field in embed.fields]
        )
        self.assertIn("WINNER: <@1001>", rendered)
        self.assertIn("Challenger", rendered)
        self.assertIn("Defender", rendered)
        self.assertIn("Challenge Record", rendered)
        self.assertIn("Game Record", rendered)
        self.assertIn("Ranks Climbed", rendered)
        self.assertNotIn("Tournament", rendered)
        self.assertNotIn("Lifetime Event", rendered)

        delivered_again = await cog.post_challenge_recap(
            row,
            "Challenger won; rankings shifted.",
            "<@1001> moves to **#10**.",
        )
        self.assertTrue(delivered_again)
        self.assertEqual(len(bot.channel.messages), 1)
        self.assertEqual(bot.channel.messages[0].edit_count, 1)


if __name__ == "__main__":
    unittest.main()
