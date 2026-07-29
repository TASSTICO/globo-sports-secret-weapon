from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class StatLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database = (ROOT / "database.py").read_text(encoding="utf-8")
        cls.scanner = (
            ROOT / "cogs" / "stat_scanner.py"
        ).read_text(encoding="utf-8")

    def test_ledger_and_guards_are_registered(self):
        self.assertIn(
            '(34, "immutable_stat_ledger", _STAT_LEDGER_SCHEMA)',
            self.database,
        )
        self.assertIn(
            '(35, "immutable_stat_ledger_guards", '
            '_STAT_LEDGER_GUARDS_SCHEMA)',
            self.database,
        )
        self.assertIn("stat_ledger_entries_no_update", self.database)
        self.assertIn("stat_ledger_entries_no_delete", self.database)

    def test_approval_writes_ledger_before_rebuilding_projection(self):
        ledger_insert = self.scanner.index(
            "INSERT INTO stat_ledger_entries("
        )
        projection_rebuild = self.scanner.index(
            "await self._rebuild_match_from_ledger("
        )
        self.assertLess(ledger_insert, projection_rebuild)

    def test_reversal_is_append_only(self):
        self.assertIn("'REVERSE',id", self.scanner)
        self.assertIn("-participation_delta", self.scanner)
        self.assertNotIn(
            "DELETE FROM stat_ledger_entries",
            self.scanner,
        )

    def test_reapproval_uses_a_new_revision(self):
        self.assertIn(
            "COUNT(DISTINCT operation_key) AS revisions",
            self.scanner,
        )
        self.assertIn(
            'f"stat_batch:{batch_id}:apply:v{revision}"',
            self.scanner,
        )
        self.assertIn(
            "status IN ('pending','reversed')",
            self.scanner,
        )

    def test_projections_remove_stale_rows_before_rebuild(self):
        self.assertIn(
            "DELETE FROM career_match_stats WHERE guild_id=? AND match_id=?",
            self.scanner,
        )
        self.assertIn(
            "DELETE FROM player_event_stats WHERE tournament_id=?",
            self.scanner,
        )

    def test_undo_requires_reason_and_explicit_confirmation(self):
        self.assertIn("len(reason.strip()) < 10", self.scanner)
        self.assertIn(
            'confirmation.strip().upper() != f"UNDO BATCH {batch_id}"',
            self.scanner,
        )


if __name__ == "__main__":
    unittest.main()
