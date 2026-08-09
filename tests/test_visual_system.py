import unittest

from visuals import (
    PUBLIC_STATES,
    discord_channel_link,
    globo_footer,
    globo_title,
    progress_bar,
    public_status,
    public_status_color,
    rank_badge,
    team_style,
)


class VisualSystemTests(unittest.TestCase):
    def test_public_states_have_accessible_written_labels(self):
        expected = {
            "provisional",
            "evidence_complete",
            "official",
            "archived",
        }
        self.assertEqual(set(PUBLIC_STATES), expected)
        for state in expected:
            rendered = public_status(state)
            self.assertIn(PUBLIC_STATES[state]["label"], rendered)
            self.assertIsInstance(public_status_color(state), int)

    def test_unknown_state_falls_back_to_provisional(self):
        self.assertEqual(
            public_status("unknown"),
            public_status("provisional"),
        )

    def test_rank_badges_are_clear_and_zero_padded(self):
        self.assertEqual(rank_badge(None), "⚪ **UNRANKED**")
        self.assertIn("RANK #01", rank_badge(1))
        self.assertIn("RANK #25", rank_badge(25))

    def test_progress_bar_clamps_values(self):
        self.assertTrue(progress_bar(-1, 10).endswith("**0/10**"))
        self.assertTrue(progress_bar(15, 10).endswith("**10/10**"))
        self.assertTrue(progress_bar(0, 0).endswith("**0/0**"))

    def test_channel_links_support_messages(self):
        link = discord_channel_link(
            1,
            2,
            "Open panel",
            message_id=3,
        )
        self.assertEqual(
            link,
            "[Open panel](https://discord.com/channels/1/2/3)",
        )

    def test_titles_footers_and_team_fallback(self):
        self.assertEqual(
            globo_title("  live   center  ", icon="⚽"),
            "⚽ GLOBO SPORTS — LIVE CENTER",
        )
        self.assertIn("Updates automatically", globo_footer(automated=True))
        self.assertEqual(team_style("a")[0], "🟥")
        self.assertEqual(team_style("unknown")[0], "⬜")


if __name__ == "__main__":
    unittest.main()
