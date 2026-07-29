from pathlib import Path
import asyncio
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from competition_operations import CompetitionOperations
from cogs.top25 import Top25Cog


ROOT = Path(__file__).resolve().parents[1]


class FakeDatabase:
    def __init__(self, counts: dict[str, int]):
        self.counts = counts

    async def fetchone(self, sql: str, params: tuple):
        keys = {
            "scoreboard_submissions": "results",
            "stat_scan_batches\n": "stats",
            "stat_scan_rows": "unknown",
            "state='NEEDS_REVIEW'": "evidence",
            "archive_message_id IS NULL": "archive",
            "application_idempotency": "applications",
            "announcement_deliveries": "deliveries",
        }
        key = next((value for marker, value in keys.items() if marker in sql), "")
        return {"total": self.counts.get(key, 0)}


class CompetitionOperationsTests(unittest.TestCase):
    def test_ladder_window_phases_are_deterministic_and_restart_safe(self):
        eastern = ZoneInfo("America/New_York")
        cases = (
            (datetime(2026, 8, 1, 0, 0, tzinfo=eastern), True, "2026-08:week1-open"),
            (datetime(2026, 8, 7, 23, 59, tzinfo=eastern), True, "2026-08:week1-open"),
            (datetime(2026, 8, 8, 0, 0, tzinfo=eastern), False, "2026-08:week1-closed"),
            (datetime(2026, 8, 15, 0, 0, tzinfo=eastern), True, "2026-08:week3-open"),
            (datetime(2026, 8, 21, 23, 59, tzinfo=eastern), True, "2026-08:week3-open"),
            (datetime(2026, 8, 22, 0, 0, tzinfo=eastern), False, "2026-08:week3-closed"),
        )
        for now, expected_open, expected_key in cases:
            with self.subTest(now=now):
                is_open, _ = Top25Cog.window_state(now=now)
                self.assertEqual(is_open, expected_open)
                self.assertEqual(
                    Top25Cog.window_transition_key(now=now),
                    expected_key,
                )

    def test_ladder_window_upgrade_does_not_emit_false_deployment_notice(self):
        top25 = (ROOT / "cogs" / "top25.py").read_text(encoding="utf-8")
        self.assertIn('legacy_state_key = "open" if open_now else "closed"', top25)
        self.assertIn(
            'if settings["last_window_state"] == legacy_state_key:',
            top25,
        )
        legacy_upgrade = top25.index(
            'if settings["last_window_state"] == legacy_state_key:'
        )
        announcement = top25.index("LADDER CHALLENGES ARE NOW OPEN", legacy_upgrade)
        self.assertLess(legacy_upgrade, announcement)

    def test_ladder_monitor_isolates_delivery_failures_and_is_preflighted(self):
        top25 = (ROOT / "cogs" / "top25.py").read_text(encoding="utf-8")
        self.assertIn("await self._process_overdue_challenge(row)", top25)
        self.assertIn("await self._process_window_transition(guild)", top25)
        self.assertIn(
            "continuing with the remaining ladder work",
            top25,
        )
        self.assertIn(
            "retrying next pass",
            top25,
        )
        self.assertIn("self.window_monitor.is_running()", top25)
        self.assertIn(
            "Challenge deadline/window monitor is running",
            top25,
        )

    def test_ladder_rehearsal_uses_real_flow_with_a_persisted_safety_lock(self):
        top25 = (ROOT / "cogs" / "top25.py").read_text(encoding="utf-8")
        self.assertIn('name="rehearsal"', top25)
        self.assertIn('"ladder_rehearsal_mode"', top25)
        self.assertIn('backup(reason="ladder-rehearsal")', top25)
        self.assertIn('"baseline_fingerprint"', top25)
        self.assertIn("challenge_floor", top25)
        self.assertIn("Every rehearsal squad member must be one of the six", top25)
        self.assertIn("The closed calendar window is bypassed only for them", top25)
        self.assertIn("Competitive-state fingerprint mismatch", top25)
        self.assertIn("Normal challenge creation is locked", top25)

    def test_pending_work_is_exception_only(self):
        service = CompetitionOperations(
            FakeDatabase({"results": 2, "deliveries": 1})
        )
        issues = asyncio.run(
            service.pending_work(guild_id=1, tournament_id=9)
        )
        self.assertEqual([issue.code for issue in issues], [
            "RESULT_REVIEW", "DELIVERY_FAILURE",
        ])
        self.assertTrue(issues[0].blocking_at_finalization)
        self.assertFalse(issues[1].blocking_at_finalization)

    def test_finalization_ignores_presentation_failure(self):
        service = CompetitionOperations(
            FakeDatabase({"archive": 3, "deliveries": 2})
        )
        blockers = asyncio.run(
            service.finalization_blockers(guild_id=1, tournament_id=9)
        )
        self.assertEqual(
            blockers,
            ["3 approved evidence items not safely archived."],
        )

    def test_member_surfaces_use_full_eligibility(self):
        hub = (ROOT / "cogs" / "club_hub.py").read_text(encoding="utf-8")
        event_os = (ROOT / "cogs" / "event_os.py").read_text(encoding="utf-8")
        self.assertIn("competition_eligibility(interaction.user)", hub)
        self.assertIn("competition_eligibility(interaction.user)", event_os)
        self.assertIn("target_state=next_state", event_os)

    def test_role_ids_are_authoritative(self):
        players = (ROOT / "cogs" / "players.py").read_text(encoding="utf-8")
        configured = players.index("if role.id in by_id:")
        inferred = players.index("category = category_for(role.name)", configured)
        self.assertLess(configured, inferred)

    def test_automatic_finalization_uses_commissioner_release_gate(self):
        automation = (
            ROOT / "cogs" / "automation.py"
        ).read_text(encoding="utf-8")
        ready_start = automation.index("async def tournament_ready")
        finalize_start = automation.index("async def finalize_event")
        ready_section = automation[ready_start:finalize_start]
        self.assertIn("CompetitionOperations(", ready_section)
        self.assertIn(".finalization_blockers(", ready_section)
        self.assertIn("Release gate blocked:", ready_section)

    def test_publication_is_restart_safe_and_format_safe(self):
        automation = (
            ROOT / "cogs" / "automation.py"
        ).read_text(encoding="utf-8")
        finalize_start = automation.index("async def finalize_event")
        run_once_start = automation.index("async def run_once", finalize_start)
        section = automation[finalize_start:run_once_start]
        for stage in (
            "publication_placement",
            "publication_podium",
            "publication_library",
            "publication_backup",
            "publication_ladder",
            "publication_results_reset",
            "publication_complete",
        ):
            self.assertIn(stage, section)
        self.assertIn("publication_recovery", section)
        self.assertIn("podium[:len(standings)]", automation)

    def test_challenge_center_and_rules_have_one_source_of_truth(self):
        routes = (
            ROOT / "server_architecture.py"
        ).read_text(encoding="utf-8")
        top25 = (ROOT / "cogs" / "top25.py").read_text(encoding="utf-8")
        self.assertIn("1530642908640841861", routes)
        self.assertIn("1530642964773339138", routes)
        center_start = top25.index("def center_embed")
        rules_start = top25.index("async def ensure_center", center_start)
        center = top25[center_start:rules_start]
        self.assertIn("channel_mention('competition_rules')", center)
        self.assertNotIn("3v3 Squad Rules", center)
        self.assertIn('label="Official Rules"', top25)
        self.assertIn("single authoritative competition rules source", top25)
        self.assertIn("[Open Live Top 25]({live_rankings_url})", top25)
        self.assertNotIn("Live rankings: <#{rankings_channel.id", top25)
        rules_command = top25[top25.index("async def post_ruleset"):]
        self.assertIn("canonical_thread_id", rules_command)
        self.assertIn("await rules_message.edit(embed=embed)", rules_command)
        self.assertLess(
            rules_command.index("canonical_thread.fetch_message"),
            rules_command.index("destination.create_thread"),
        )

    def test_ladder_results_use_only_secure_screenshot_intake(self):
        top25 = (ROOT / "cogs" / "top25.py").read_text(encoding="utf-8")
        scanner = (
            ROOT / "cogs" / "stat_scanner.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("class ResultModal", top25)
        self.assertNotIn("async def report_result(", top25)
        self.assertIn("show_ladder_submission_instructions", top25)
        self.assertIn("INSERT INTO ladder_evidence_packages", scanner)
        self.assertIn("content_hash", scanner)
        self.assertIn("POSSIBLE_NEAR_DUPLICATE", scanner)

    def test_challenge_preflight_covers_the_full_runtime_path(self):
        top25 = (ROOT / "cogs" / "top25.py").read_text(encoding="utf-8")
        start = top25.index('name="preflight"')
        end = top25.index('name="review-queue"', start)
        preflight = top25[start:end]
        for required in (
            "PRAGMA quick_check",
            "25 unique positions",
            "ladder_challenge_roster_members",
            "ladder_evidence_packages",
            "Challenge Center forum",
            "Official Rules post",
            "Screenshot intake",
            "Staff evidence review",
            "Rankings Library",
            "Private evidence archive",
            "Persistent Challenge Center panel",
            "required_custom_ids",
            "StatScannerCog",
            "ContentLibraryCog",
            "READY FOR CHALLENGES",
            "No ranks, challenges, or evidence changed",
        ):
            self.assertIn(required, preflight)

    def test_live_center_is_scoreboard_only(self):
        routes = (
            ROOT / "server_architecture.py"
        ).read_text(encoding="utf-8")
        automation = (
            ROOT / "cogs" / "automation.py"
        ).read_text(encoding="utf-8")
        scanner = (
            ROOT / "cogs" / "stat_scanner.py"
        ).read_text(encoding="utf-8")
        self.assertIn('"match_passports": "commissioner_review"', routes)
        self.assertIn("clean_live_center_passports", automation)
        reconcile_start = automation.index("async def reconcile_tournament")
        clean_start = automation.index(
            "async def clean_live_center_passports",
            reconcile_start,
        )
        self.assertNotIn(
            "MatchPassportsCog",
            automation[reconcile_start:clean_start],
        )
        sync_start = scanner.index("async def _post_approval_sync")
        reverse_start = scanner.index("async def reverse_batch_data", sync_start)
        self.assertNotIn(
            "MatchPassportsCog",
            scanner[sync_start:reverse_start],
        )

    def test_live_board_rollover_archives_before_delete(self):
        live = (
            ROOT / "cogs" / "live_center.py"
        ).read_text(encoding="utf-8")
        publish_start = live.index("async def publish_or_refresh")
        refresh_start = live.index("async def _refresh", publish_start)
        section = live[publish_start:refresh_start]
        self.assertIn("_archive_previous_live_boards", section)
        archive_start = live.index("async def _archive_previous_live_boards")
        archive = live[archive_start:refresh_start]
        self.assertLess(
            archive.index("destination.create_thread"),
            archive.index("await source.delete()"),
        )
        self.assertIn("live_board_archive_thread_", archive)
        self.assertIn("live_center.board_archived", archive)


if __name__ == "__main__":
    unittest.main()
