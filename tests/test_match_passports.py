from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class MatchPassportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (
            ROOT / "cogs" / "match_passports.py"
        ).read_text(encoding="utf-8")
        cls.database = (ROOT / "database.py").read_text(encoding="utf-8")
        cls.bot = (ROOT / "bot.py").read_text(encoding="utf-8")

    def test_cog_and_migration_are_registered(self):
        self.assertIn('"cogs.match_passports"', self.bot)
        self.assertIn(
            '(32, "canonical_match_passports", _MATCH_PASSPORT_SCHEMA)',
            self.database,
        )
        self.assertIn(
            '(33, "repair_match_passport_foreign_key", '
            '_MATCH_PASSPORT_FK_REPAIR_SCHEMA)',
            self.database,
        )

    def test_series_score_and_player_stats_remain_separate(self):
        self.assertIn("Series score:", self.source)
        self.assertIn("FROM stat_scan_batches WHERE match_id=?", self.source)
        self.assertNotIn("SUM(goals)", self.source)

    def test_public_view_hides_internal_confidence(self):
        self.assertNotIn("extraction_confidence", self.source)
        self.assertNotIn("raw_result", self.source)

    def test_one_passport_per_match(self):
        self.assertIn(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_match_passport_match",
            self.database,
        )
        self.assertIn("ON CONFLICT(passport_key) DO UPDATE", self.source)
        self.assertIn('channel_id("match_passports")', self.source)


if __name__ == "__main__":
    unittest.main()
