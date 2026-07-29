from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parent.parent
ONBOARDING = ROOT / "cogs" / "playercard_onboarding.py"
REGISTRATION = ROOT / "cogs" / "registration.py"


class PlayerCardDesignRouteTests(unittest.TestCase):
    def test_all_ego_templates_are_registered(self) -> None:
        source = ONBOARDING.read_text(encoding="utf-8-sig")
        for filename in (
            "playercard_template_gold.png",
            "playercard_template_free.png",
            "playercard_template_self.png",
            "playercard_template_restrictive.png",
        ):
            self.assertIn(filename, source)
            self.assertTrue((ROOT / "assets" / filename).is_file())

    def test_creation_buttons_use_the_canonical_pipeline(self) -> None:
        source = ONBOARDING.read_text(encoding="utf-8-sig")
        self.assertIn("await self.cog.open_form(interaction)", source)
        self.assertIn(
            "await self.cog.open_form(interaction, allow_update=True)",
            source,
        )
        self.assertIn("await self.cog.migrate_card_design(interaction)", source)
        self.assertIn("await self.save_card(", source)
        self.assertEqual(source.count("def render_card("), 1)

    def test_event_registration_uses_playercard_onboarding(self) -> None:
        source = REGISTRATION.read_text(encoding="utf-8-sig")
        self.assertIn("await onboarding.open_form(interaction", source)

    def test_legacy_upgrade_recovers_current_identity_roles(self) -> None:
        source = ONBOARDING.read_text(encoding="utf-8-sig")
        self.assertIn("playercard.legacy_details_recovered", source)
        self.assertIn("await player_cog.role_summary(interaction.user)", source)
        self.assertIn("INSERT INTO player_card_details(", source)

    def test_visionary_is_a_supported_playstyle(self) -> None:
        source = ONBOARDING.read_text(encoding="utf-8-sig")
        self.assertIn(
            '"Visionary": "Sees creative opportunities early',
            source,
        )
        self.assertIn('"Visionary": "👁️"', source)
        self.assertIn('name="👁️ PLAYSTYLE • Visionary"', source)
        self.assertIn("Disambiguate Globo Player Card Playstyle", source)

    def test_replacement_deletion_supports_partial_messages(self) -> None:
        source = ONBOARDING.read_text(encoding="utf-8-sig")
        self.assertNotIn(
            'old_message.delete(reason="Replaced by updated permanent player card")',
            source,
        )
        self.assertIn("playercard.orphaned_design_posts_removed", source)
        self.assertIn("playercard.superseded_posts_cleaned", source)


if __name__ == "__main__":
    unittest.main()
