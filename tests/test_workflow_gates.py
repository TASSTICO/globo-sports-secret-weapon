import unittest

from cogs.automation import evaluate_workflow_gates


class WorkflowGateTests(unittest.TestCase):
    def evaluate(self, **overrides):
        values = {
            "result_approved": False,
            "stats_approved": False,
            "pending_stats": 0,
            "received_evidence": 3,
            "required_evidence": 3,
            "unresolved_players": 0,
            "event_finalized": False,
        }
        values.update(overrides)
        return evaluate_workflow_gates(**values)

    def test_missing_evidence_always_blocks_publication(self):
        state, public, reason = self.evaluate(
            result_approved=True,
            stats_approved=True,
            received_evidence=2,
        )
        self.assertEqual((state, public), ("missing_evidence", "provisional"))
        self.assertIn("blocked", reason)

    def test_unknown_identity_blocks_approved_data(self):
        state, public, _ = self.evaluate(
            result_approved=True,
            stats_approved=True,
            unresolved_players=1,
        )
        self.assertEqual((state, public), ("identity_review", "provisional"))

    def test_result_and_stats_are_independent_gates(self):
        state, public, _ = self.evaluate(result_approved=True)
        self.assertEqual((state, public), ("ready_for_approval", "provisional"))
        state, public, _ = self.evaluate(stats_approved=True)
        self.assertEqual((state, public), ("ready_for_approval", "provisional"))

    def test_complete_approval_waits_for_event_finalization(self):
        state, public, _ = self.evaluate(
            result_approved=True,
            stats_approved=True,
        )
        self.assertEqual((state, public), ("approved", "evidence_complete"))

    def test_only_finalized_complete_workflow_is_official(self):
        state, public, _ = self.evaluate(
            result_approved=True,
            stats_approved=True,
            event_finalized=True,
        )
        self.assertEqual((state, public), ("published", "official"))


if __name__ == "__main__":
    unittest.main()
