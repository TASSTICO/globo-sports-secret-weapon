from __future__ import annotations

import unittest

from cogs.event_poll import CLOSES_AT, OPENS_AT, OPTIONS, EventPollView


class EventPollTests(unittest.TestCase):
    def test_schedule_is_eastern_and_seventy_two_hours(self):
        self.assertEqual(OPENS_AT.tzinfo.key, "America/New_York")
        self.assertEqual(OPENS_AT.strftime("%Y-%m-%d %H:%M"), "2026-07-30 17:00")
        self.assertEqual((CLOSES_AT - OPENS_AT).total_seconds(), 72 * 3600)

    def test_exactly_four_unique_persistent_vote_buttons(self):
        view = EventPollView(object())
        self.assertEqual(len(view.children), 4)
        custom_ids = [item.custom_id for item in view.children]
        self.assertEqual(len(custom_ids), len(set(custom_ids)))
        self.assertEqual(len(OPTIONS), 4)
        self.assertTrue(all(item.timeout is None for item in [view]))


if __name__ == "__main__":
    unittest.main()
