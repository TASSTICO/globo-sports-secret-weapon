from pathlib import Path
import inspect
import unittest

from cogs.server_layout import (
    ONBOARDING_KEYS,
    VERIFIED_DEFAULT_KEYS,
    ServerLayoutCog,
)


class ServerLayoutTests(unittest.TestCase):
    def test_default_views_do_not_duplicate_routes(self):
        keys = [*VERIFIED_DEFAULT_KEYS, *ONBOARDING_KEYS]
        self.assertEqual(len(keys), len(set(keys)))

    def test_apply_is_advisory_and_never_moves_discord_channels(self):
        source = inspect.getsource(ServerLayoutCog.apply.callback)
        self.assertNotIn("channel.edit", source)
        self.assertNotIn("create_category", source)
        self.assertNotIn(".delete(", source)

    def test_cleanup_deletes_only_empty_known_categories(self):
        source = Path("cogs/server_layout.py").read_text(encoding="utf-8")
        self.assertIn("if category.channels:", source)
        self.assertIn("await category.delete(", source)


if __name__ == "__main__":
    unittest.main()
