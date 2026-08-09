from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class VoiceAndDepartureSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.voice = (ROOT / "cogs" / "voice_access.py").read_text(encoding="utf-8")
        cls.cards = (
            ROOT / "cogs" / "playercard_onboarding.py"
        ).read_text(encoding="utf-8")
        cls.bot = (ROOT / "bot.py").read_text(encoding="utf-8")

    def test_voice_cog_is_loaded(self) -> None:
        self.assertIn('"cogs.voice_access"', self.bot)

    def test_voice_role_requires_both_identity_roles(self) -> None:
        self.assertIn("verified in member.roles", self.voice)
        self.assertIn("cardholder in member.roles", self.voice)

    def test_private_match_and_team_rooms_are_excluded(self) -> None:
        self.assertIn("FROM team_headquarters", self.voice)
        self.assertIn("FROM match_rooms", self.voice)
        self.assertIn("channel.id not in private_ids", self.voice)

    def test_voice_changes_are_reversible(self) -> None:
        self.assertIn("voice_access_snapshot_latest", self.voice)
        self.assertIn('name="rollback"', self.voice)

    def test_departure_removes_public_card_but_preserves_history(self) -> None:
        self.assertIn("async def on_member_remove", self.cards)
        self.assertIn("await message.delete()", self.cards)
        self.assertIn("profile_history_preserved=true", self.cards)
        self.assertNotIn(
            "DELETE FROM player_profiles",
            self.cards[
                self.cards.index("async def on_member_remove"):
                self.cards.index("async def _cleanup_superseded_card_posts")
            ],
        )


if __name__ == "__main__":
    unittest.main()
