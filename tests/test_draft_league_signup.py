from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from cogs.draft_league import DraftLeagueCog
from database import Database, utc_now


class _FakeResponse:
    def __init__(self) -> None:
        self.messages: list[tuple[str, bool]] = []
        self.done = False

    async def send_message(self, content: str, ephemeral: bool = False, **kwargs) -> None:
        self.messages.append((content, ephemeral))
        self.done = True

    def is_done(self) -> bool:
        return self.done


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[tuple[str, bool]] = []

    async def send(self, content: str, ephemeral: bool = False, **kwargs) -> None:
        self.messages.append((content, ephemeral))


class _FakeInteraction:
    def __init__(self, guild_id: int, user) -> None:
        self.guild_id = guild_id
        self.user = user
        self.response = _FakeResponse()
        self.followup = _FakeFollowup()


class DraftLeagueSignupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "draft-signup.db"))
        await self.db.connect()
        await self.db.create_tables()
        self.bot = SimpleNamespace(db=self.db, get_cog=lambda name: None)
        self.cog = DraftLeagueCog(self.bot)

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self.temp.cleanup()

    async def _seed_event(self) -> int:
        tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
               VALUES(1,'Draft League','5v5','draft',8,3,'registration',1,?)""",
            (utc_now(),),
        )
        await self.db.execute(
            """INSERT INTO draft_event_settings(
               tournament_id,signup_channel_id,draft_channel_id,picks_channel_id,
               timezone,signup_cap,roster_cap,reserve_cap,team_count,roster_size,
               starters_per_team,substitutes_per_team,registration_close_at,
               team_identity_deadline_at,draft_start_at,league_night_one_at,
               league_night_two_at,semifinal_at,final_at,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                tournament_id,
                1,
                1,
                1,
                "America/New_York",
                0,
                40,
                0,
                8,
                5,
                5,
                0,
                utc_now(),
                utc_now(),
                utc_now(),
                utc_now(),
                utc_now(),
                utc_now(),
                utc_now(),
                utc_now(),
                utc_now(),
            ),
        )
        return tournament_id

    async def test_register_player_repairs_missing_pool_row(self) -> None:
        tournament_id = await self._seed_event()
        await self.db.execute(
            """INSERT INTO registrations(
               tournament_id,user_id,display_name,status,registered_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            (tournament_id, 42, "ThePunderdome", "registered", utc_now(), utc_now()),
        )
        interaction = _FakeInteraction(
            guild_id=1,
            user=SimpleNamespace(id=42, display_name="ThePunderdome"),
        )

        async def _allow_identity(*args, **kwargs):
            return True

        async def _no_refresh(*args, **kwargs):
            return None

        self.cog._require_draft_player_identity = _allow_identity
        self.cog._refresh_signup_message = _no_refresh

        await self.cog.register_player(interaction, tournament_id)

        pool_row = await self.db.fetchone(
            """SELECT display_name FROM event_draft_pool
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, 42),
        )
        self.assertIsNotNone(pool_row)
        self.assertEqual(pool_row["display_name"], "ThePunderdome")
        self.assertEqual(
            interaction.response.messages[-1][0],
            "You have been added to the 5v5 snake draft player pool.",
        )

    async def test_linked_player_card_counts_even_without_backfilled_details(self) -> None:
        await self.db.execute(
            """INSERT INTO player_profiles(
               guild_id,user_id,rematch_name,player_card_url,card_message_url,created_at,updated_at)
               VALUES(1,55,'Punder','https://example.com/card.png','',?,?)""",
            (utc_now(), utc_now()),
        )
        member = SimpleNamespace(
            id=55,
            guild=SimpleNamespace(id=1),
        )
        self.assertTrue(await self.cog._has_linked_player_card(member))

    async def test_captain_signup_repairs_pool_and_saves_application(self) -> None:
        tournament_id = await self._seed_event()
        await self.db.execute(
            """INSERT INTO registrations(
               tournament_id,user_id,display_name,status,registered_at,updated_at)
               VALUES(?,?,?,?,?,?)""",
            (tournament_id, 84, "ThePunderdome", "registered", utc_now(), utc_now()),
        )
        interaction = _FakeInteraction(
            guild_id=1,
            user=SimpleNamespace(id=84, display_name="ThePunderdome"),
        )

        async def _allow_identity(*args, **kwargs):
            return True

        async def _no_refresh(*args, **kwargs):
            return None

        self.cog._require_draft_player_identity = _allow_identity
        self.cog._refresh_signup_message = _no_refresh

        await self.cog.submit_captain_application(
            interaction=interaction,
            tournament_id=tournament_id,
            motivation="Captain signup",
            availability="All dates",
            experience="Experience",
            reliability="Reliable",
        )

        pool_row = await self.db.fetchone(
            """SELECT display_name FROM event_draft_pool
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, 84),
        )
        application = await self.db.fetchone(
            """SELECT status FROM draft_captain_applications
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, 84),
        )
        self.assertIsNotNone(pool_row)
        self.assertEqual(pool_row["display_name"], "ThePunderdome")
        self.assertEqual(application["status"], "pending")
        self.assertEqual(
            interaction.response.messages[-1][0],
            "✅ Captain signup saved. Staff will review captain spots before the draft is finalized.",
        )

    async def test_register_player_resolves_stale_tournament_id_to_live_signup(self) -> None:
        tournament_id = await self._seed_event()
        interaction = _FakeInteraction(
            guild_id=1,
            user=SimpleNamespace(id=99, display_name="Silent"),
        )

        async def _allow_identity(*args, **kwargs):
            return True

        async def _fake_position(*args, **kwargs):
            return "Attacker"

        async def _no_refresh(*args, **kwargs):
            return None

        self.cog._require_draft_player_identity = _allow_identity
        self.cog._player_position = _fake_position
        self.cog._refresh_signup_message = _no_refresh

        await self.cog.register_player(interaction, tournament_id + 999)

        pool_row = await self.db.fetchone(
            """SELECT display_name FROM event_draft_pool
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, 99),
        )
        self.assertIsNotNone(pool_row)
        self.assertEqual(pool_row["display_name"], "Silent")
        self.assertEqual(
            interaction.response.messages[-1][0],
            "You have been added to the 5v5 snake draft player pool.",
        )

    async def test_public_tracker_shows_every_current_signup(self) -> None:
        tournament_id = await self._seed_event()
        for number in range(1, 17):
            await self.db.execute(
                """INSERT INTO event_draft_pool(
                   tournament_id,user_id,display_name,approved,drafted_team_id,added_at)
                   VALUES(?,?,?,0,NULL,?)""",
                (tournament_id, number, f"Player {number:02d}", utc_now()),
            )
        await self.db.execute(
            """INSERT INTO draft_captain_applications(
               tournament_id,user_id,display_name,motivation,availability,
               experience,reliability,status,created_at)
               VALUES(?,1,'Player 01','','','','','pending',?)""",
            (tournament_id, utc_now()),
        )

        fields = await self.cog._signup_tracker_fields(tournament_id)
        rendered = "\n".join(value for _, value in fields)

        self.assertIn("Player Pool: **16**", rendered)
        self.assertIn("1. Player 01 [Captain]", rendered)
        self.assertIn("16. Player 16", rendered)
        self.assertNotIn("...and", rendered)


if __name__ == "__main__":
    unittest.main()
