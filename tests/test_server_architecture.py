import unittest

from server_architecture import (
    CHANNELS,
    GLOBO_GUILD_ID,
    channel,
    channel_id,
    channel_mention,
    channel_url,
)


class ServerArchitectureTests(unittest.TestCase):
    def test_channel_ids_are_unique(self):
        ids = [route.channel_id for route in CHANNELS.values()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_route_is_described(self):
        for key, route in CHANNELS.items():
            self.assertEqual(key, route.key)
            self.assertTrue(route.name)
            self.assertTrue(route.audience)
            self.assertTrue(route.purpose.endswith("."))

    def test_helpers_produce_discord_destinations(self):
        route = channel("rankings")
        self.assertEqual(channel_id("rankings"), route.channel_id)
        self.assertEqual(
            channel_mention("rankings"),
            f"<#{route.channel_id}>",
        )
        self.assertEqual(
            channel_url("rankings", message_id=123),
            (
                f"https://discord.com/channels/{GLOBO_GUILD_ID}/"
                f"{route.channel_id}/123"
            ),
        )

    def test_unknown_routes_fail_loudly(self):
        with self.assertRaisesRegex(KeyError, "Unknown canonical"):
            channel("not-a-real-route")


if __name__ == "__main__":
    unittest.main()
