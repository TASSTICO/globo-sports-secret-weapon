from __future__ import annotations

import json
import unittest
from copy import deepcopy
from pathlib import Path

from cogs.stat_scanner import validate_reader_rehearsal


REFERENCE = (
    Path(__file__).parent
    / "fixtures"
    / "rematch_5v5_reference_2026-07-29.json"
)
TRACKED_FIELDS = ("goals", "assists", "interceptions", "saves")


class ScreenshotReferenceTruthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.reference = json.loads(REFERENCE.read_text(encoding="utf-8"))

    def test_reference_contains_exactly_two_complete_5v5_teams(self):
        teams = self.reference["teams"]
        self.assertEqual(set(teams), {"home", "away"})
        self.assertTrue(all(len(team["players"]) == 5 for team in teams.values()))
        self.assertEqual(
            len(
                {
                    player["name"].casefold()
                    for team in teams.values()
                    for player in team["players"]
                }
            ),
            10,
        )

    def test_player_values_reconcile_to_visible_team_totals(self):
        for side, team in self.reference["teams"].items():
            with self.subTest(side=side):
                for field in TRACKED_FIELDS:
                    self.assertEqual(
                        sum(int(player[field]) for player in team["players"]),
                        int(team["totals"][field]),
                    )

    def test_only_visible_mvp_is_recorded(self):
        mvps = [
            player["name"]
            for team in self.reference["teams"].values()
            for player in team["players"]
            if int(player["mvps"]) == 1
        ]
        self.assertEqual(mvps, ["Tasstico"])

    def test_untracked_columns_cannot_enter_player_stat_rows(self):
        ignored = set(self.reference["ignored_columns"])
        self.assertEqual(ignored, {"pass", "score", "jersey_number"})
        for team in self.reference["teams"].values():
            for player in team["players"]:
                self.assertTrue(ignored.isdisjoint(player))

    def test_visible_score_matches_goal_totals(self):
        result = self.reference["result"]
        self.assertEqual(
            result["home_goals"],
            self.reference["teams"]["home"]["totals"]["goals"],
        )
        self.assertEqual(
            result["away_goals"],
            self.reference["teams"]["away"]["totals"]["goals"],
        )

    def reader_payload(self) -> dict:
        result = self.reference["result"]
        payload = {}
        for side in ("home", "away"):
            payload[side] = {
                "score": result[f"{side}_goals"],
                "players": [
                    {**player, "confidence": 0.99}
                    for player in self.reference["teams"][side]["players"]
                ],
            }
        return payload

    def test_reader_rehearsal_accepts_the_exact_reference_truth(self):
        teams, problems = validate_reader_rehearsal(self.reader_payload())
        self.assertEqual(problems, [])
        self.assertEqual(len(teams["home"]), 5)
        self.assertEqual(len(teams["away"]), 5)

    def test_reader_rehearsal_rejects_partial_low_confidence_output(self):
        payload = self.reader_payload()
        payload["home"]["players"].pop()
        payload["away"]["players"][0]["confidence"] = 0.89
        _, problems = validate_reader_rehearsal(payload)
        self.assertTrue(any("4/5" in problem for problem in problems))
        self.assertTrue(any("90% is required" in problem for problem in problems))

    def test_reader_rehearsal_rejects_duplicate_and_wrong_score(self):
        payload = deepcopy(self.reader_payload())
        payload["away"]["players"][0]["name"] = payload["home"]["players"][0]["name"]
        payload["home"]["score"] = 3
        _, problems = validate_reader_rehearsal(payload)
        self.assertTrue(any("Duplicate player row" in problem for problem in problems))
        self.assertTrue(any("does not reconcile" in problem for problem in problems))


if __name__ == "__main__":
    unittest.main()
