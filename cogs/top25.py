from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_staff, serialized
from database import utc_now
from server_architecture import channel_id, channel_mention, channel_url
from visuals import rank_badge


LEGACY_LADDER_FORUM_ID = 1528486279040340099
# The public Challenge Center route points at its forum post/thread. Setup and
# recovery operations must target the parent forum instead.
DEFAULT_CHALLENGE_CHANNEL_ID = LEGACY_LADDER_FORUM_ID
DEFAULT_RULES_CHANNEL_ID = LEGACY_LADDER_FORUM_ID
DEFAULT_STAFF_TICKET_CHANNEL_ID = channel_id("staff_feed")
DEFAULT_RANKINGS_CHANNEL_ID = channel_id("rankings")
FALLBACK_EVIDENCE_ARCHIVE_CHANNEL_ID = channel_id("commissioner_review")
FORUM_COVER_DIR = Path(__file__).resolve().parent.parent / "assets" / "forum-covers"
CHALLENGE_CENTER_COVER = FORUM_COVER_DIR / "ladder-challenge-center.png"
LADDER_RULESET_COVER = FORUM_COVER_DIR / "top25-ladder-ruleset.png"
ACTIVE_STATUSES = (
    "pending",
    "accepted",
    "scheduled",
    "live",
    "awaiting_review",
    "overdue",
)


class LadderEvidenceReasonModal(discord.ui.Modal):
    reason = discord.ui.TextInput(
        label="Reason",
        placeholder="Explain what must be corrected",
        min_length=3,
        max_length=500,
        style=discord.TextStyle.paragraph,
    )

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        action: str,
    ):
        super().__init__(
            title=(
                "Reject Ladder Evidence"
                if action == "reject"
                else "Void Ladder Challenge"
            )
        )
        self.cog = cog
        self.challenge_id = challenge_id
        self.action = action

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.review_ladder_evidence(
            interaction,
            self.challenge_id,
            self.action,
            reason=str(self.reason),
        )


class LadderScoreCorrectionModal(discord.ui.Modal, title="Correct Ladder Score"):
    score = discord.ui.TextInput(
        label="Challenger–Defender score",
        placeholder="2-0, 0-2, 2-1, or 1-2",
        max_length=5,
    )
    reason = discord.ui.TextInput(
        label="Correction note",
        placeholder="Explain the correction",
        min_length=3,
        max_length=300,
    )

    def __init__(self, cog: "Top25Cog", challenge_id: int):
        super().__init__()
        self.cog = cog
        self.challenge_id = challenge_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        values = [int(value) for value in re.findall(r"\d+", str(self.score))]
        if len(values) != 2:
            await interaction.response.send_message(
                "Use `2-0`, `0-2`, `2-1`, or `1-2`.", ephemeral=True
            )
            return
        await self.cog.review_ladder_evidence(
            interaction,
            self.challenge_id,
            "correct",
            scores=(values[0], values[1]),
            reason=str(self.reason),
        )


class LadderEvidenceReviewView(discord.ui.View):
    def __init__(self, cog: "Top25Cog", challenge_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.challenge_id = challenge_id
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id:
                item.custom_id = f"{item.custom_id}:{challenge_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await require_staff(interaction)

    @discord.ui.button(
        label="Approve",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:evidence:approve",
    )
    async def approve_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ):
        await self.cog.review_ladder_evidence(
            interaction, self.challenge_id, "approve"
        )

    @discord.ui.button(
        label="Reject & Resubmit",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:evidence:reject",
    )
    async def reject_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ):
        await interaction.response.send_modal(
            LadderEvidenceReasonModal(self.cog, self.challenge_id, "reject")
        )

    @discord.ui.button(
        label="Correct Score",
        emoji="✏️",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:evidence:correct",
    )
    async def correct_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ):
        await interaction.response.send_modal(
            LadderScoreCorrectionModal(self.cog, self.challenge_id)
        )

    @discord.ui.button(
        label="Void",
        emoji="🚫",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:evidence:void",
    )
    async def void_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ):
        await interaction.response.send_modal(
            LadderEvidenceReasonModal(self.cog, self.challenge_id, "void")
        )


def parse_user_id(value: str) -> int | None:
    match = re.search(r"\d{15,22}", value)
    return int(match.group()) if match else None


class EligibleOpponentSelect(discord.ui.Select):
    def __init__(self, cog: "Top25Cog", options: list[discord.SelectOption]):
        self.cog = cog
        super().__init__(
            placeholder="Choose an eligible player…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("Use this inside the Globo server.", ephemeral=True)
            return
        user_id = int(self.values[0])
        member = interaction.guild.get_member(user_id)
        if member is None:
            try:
                member = await interaction.guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                await interaction.response.send_message("That player is no longer available.", ephemeral=True)
                return
        await self.cog.create_challenge(interaction, member)


class EligibleOpponentView(discord.ui.View):
    def __init__(self, cog: "Top25Cog", options: list[discord.SelectOption]):
        super().__init__(timeout=180)
        self.add_item(EligibleOpponentSelect(cog, options))


class ChallengeActionSelect(discord.ui.Select):
    def __init__(self, cog: "Top25Cog", action: str, options: list[discord.SelectOption]):
        self.cog = cog
        self.action = action
        super().__init__(
            placeholder=f"Choose a challenge to {action}…",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        challenge_id = int(self.values[0])
        if self.action == "accept":
            await self.cog.accept_challenge(interaction, challenge_id)
        elif self.action == "check in":
            await self.cog.check_in(interaction, challenge_id)
        elif self.action == "report":
            await self.cog.show_ladder_submission_instructions(
                interaction, challenge_id
            )


class ChallengeActionView(discord.ui.View):
    def __init__(self, cog: "Top25Cog", action: str, options: list[discord.SelectOption]):
        super().__init__(timeout=180)
        self.add_item(ChallengeActionSelect(cog, action, options))


class SquadStarterSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(
            placeholder="Choose exactly 2 starting teammates",
            min_values=2,
            max_values=2,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()


class SquadSubstituteSelect(discord.ui.UserSelect):
    def __init__(self):
        super().__init__(
            placeholder="Optional: choose 1 substitute",
            min_values=0,
            max_values=1,
            row=1,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()


class SquadBuilderView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        owner_id: int,
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.challenge_id = challenge_id
        self.owner_id = owner_id
        self.starters = SquadStarterSelect()
        self.substitute = SquadSubstituteSelect()
        self.add_item(self.starters)
        self.add_item(self.substitute)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Only the squad captain can use this setup.",
            ephemeral=True,
        )
        return False

    @discord.ui.button(
        label="Confirm 3v3 Squad",
        emoji="✅",
        style=discord.ButtonStyle.success,
        row=2,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        if len(self.starters.values) != 2:
            await interaction.response.send_message(
                "Choose exactly **2 starting teammates** first.",
                ephemeral=True,
            )
            return
        substitute = self.substitute.values[0] if self.substitute.values else None
        await self.cog.save_squad(
            interaction,
            self.challenge_id,
            tuple(self.starters.values),
            substitute,
        )


class SquadChallengeSelect(discord.ui.Select):
    def __init__(
        self,
        cog: "Top25Cog",
        options: list[discord.SelectOption],
    ):
        self.cog = cog
        super().__init__(
            placeholder="Choose the accepted challenge",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.open_squad_builder(interaction, int(self.values[0]))


class SquadChallengeView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        options: list[discord.SelectOption],
    ):
        super().__init__(timeout=180)
        self.add_item(SquadChallengeSelect(cog, options))


class TimeOfferModal(discord.ui.Modal, title="🕒 Offer 3 Match Times"):
    date_1 = discord.ui.TextInput(
        label="First date",
        placeholder="Example: July 28",
        max_length=50,
    )
    times_date_1 = discord.ui.TextInput(
        label="Two times on the first date",
        placeholder="Example: 7:00 PM ET and 9:00 PM ET",
        max_length=100,
    )
    date_2 = discord.ui.TextInput(
        label="Second date",
        placeholder="Example: July 29",
        max_length=50,
    )
    time_date_2 = discord.ui.TextInput(
        label="One time on the second date",
        placeholder="Example: 8:30 PM ET",
        max_length=100,
    )
    server_region = discord.ui.TextInput(
        label="Server region",
        placeholder="Central (default), East, or West",
        default="Central",
        max_length=30,
    )

    def __init__(self, cog: "Top25Cog", challenge_id: int):
        super().__init__()
        self.cog = cog
        self.challenge_id = challenge_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.save_time_options(
            interaction,
            self.challenge_id,
            str(self.date_1),
            str(self.times_date_1),
            str(self.date_2),
            str(self.time_date_2),
            str(self.server_region),
        )


class ScheduleTimeSelect(discord.ui.Select):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        options: list[discord.SelectOption],
    ):
        self.cog = cog
        self.challenge_id = challenge_id
        super().__init__(
            placeholder="Choose the match time your squad can play",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.confirm_selected_time(
            interaction,
            self.challenge_id,
            int(self.values[0]),
        )


class ScheduleTimeView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(timeout=300)
        self.add_item(ScheduleTimeSelect(cog, challenge_id, options))


class AvailabilitySelect(discord.ui.Select):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        options: list[discord.SelectOption],
    ):
        self.cog = cog
        self.challenge_id = challenge_id
        super().__init__(
            placeholder="Select every time you can attend",
            min_values=1,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.save_availability(
            interaction,
            self.challenge_id,
            {int(value) for value in self.values},
        )


class AvailabilityView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(timeout=300)
        self.add_item(AvailabilitySelect(cog, challenge_id, options))


class ChallengeCenterView(discord.ui.View):
    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(
            discord.ui.Button(
                label="View Official Top 25",
                emoji="🏆",
                style=discord.ButtonStyle.link,
                url=channel_url("rankings_library"),
                row=3,
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Official Rules",
                emoji="📘",
                style=discord.ButtonStyle.link,
                url=channel_url("competition_rules"),
                row=3,
            )
        )

    @discord.ui.button(
        label="Challenge a Player",
        emoji="⚔️",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:challenge",
        row=0,
    )
    async def challenge_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_eligible_opponents(interaction)

    @discord.ui.button(
        label="My Challenges",
        emoji="🪪",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:mine",
        row=0,
    )
    async def mine_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_my_challenges(interaction)

    @discord.ui.button(
        label="Accept Challenge",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:accept",
        row=0,
    )
    async def accept_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.choose_player_challenge(interaction, "accept")

    @discord.ui.button(
        label="Match Check-In",
        emoji="🏟️",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:checkin",
        row=2,
    )
    async def checkin_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.choose_player_challenge(interaction, "check in")

    @discord.ui.button(
        label="Report Result",
        emoji="📨",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:result",
        row=2,
    )
    async def result_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.choose_player_challenge(interaction, "report")

    @discord.ui.button(
        label="My Ladder Card",
        emoji="📊",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:stats",
        row=3,
    )
    async def stats_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_player_stats(interaction, interaction.user, ephemeral=True)

    @discord.ui.button(
        label="Register 3v3 Squad",
        emoji="👥",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:squad",
        row=1,
    )
    async def squad_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.choose_squad_challenge(interaction)

    @discord.ui.button(
        label="Offer / Choose Times",
        emoji="🕒",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:times",
        row=1,
    )
    async def times_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.schedule_button_action(interaction)

    @discord.ui.button(
        label="Mark Availability",
        emoji="📅",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:availability",
        row=1,
    )
    async def availability_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.availability_button_action(interaction)

    @discord.ui.button(
        label="View Overlap",
        emoji="🌡️",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:overlap",
        row=1,
    )
    async def overlap_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.overlap_button_action(interaction)


class Top25Cog(commands.Cog):
    top25 = app_commands.Group(name="top25", description="Official Top 25 ladder challenge center.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._result_lock = asyncio.Lock()
        self._availability_lock = asyncio.Lock()
        self._center_boot_refreshed = False

    async def cog_load(self) -> None:
        self.bot.add_view(ChallengeCenterView(self))
        pending = await self.bot.db.fetchall(
            "SELECT id FROM challenges WHERE status='awaiting_review'"
        )
        for row in pending:
            self.bot.add_view(
                LadderEvidenceReviewView(self, int(row["id"]))
            )
        self.window_monitor.start()

    async def cog_unload(self) -> None:
        self.window_monitor.cancel()

    @staticmethod
    def window_state(
        timezone_name: str = "America/New_York",
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        now = now or datetime.now(ZoneInfo(timezone_name))
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo(timezone_name))
        else:
            now = now.astimezone(ZoneInfo(timezone_name))
        if 1 <= now.day <= 7:
            return True, "🔥 Week 1 • Days 1–7"
        if 15 <= now.day <= 21:
            return True, "⚔️ Week 3 • Days 15–21"
        return False, "🔒 Challenges Closed"

    @staticmethod
    def window_transition_key(
        timezone_name: str = "America/New_York",
        now: datetime | None = None,
    ) -> str:
        """Return a durable key for one monthly ladder-window phase."""
        now = now or datetime.now(ZoneInfo(timezone_name))
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo(timezone_name))
        else:
            now = now.astimezone(ZoneInfo(timezone_name))
        if 1 <= now.day <= 7:
            phase = "week1-open"
        elif 8 <= now.day <= 14:
            phase = "week1-closed"
        elif 15 <= now.day <= 21:
            phase = "week3-open"
        else:
            phase = "week3-closed"
        return f"{now:%Y-%m}:{phase}"

    async def _competitive_fingerprint(self, guild_id: int) -> str:
        latest = await self.bot.db.fetchone(
            """SELECT tournament_id FROM placement_rankings
               ORDER BY generated_at DESC,tournament_id DESC LIMIT 1"""
        )
        tournament_id = int(latest["tournament_id"]) if latest else 0
        ranks = await self.bot.db.fetchall(
            """SELECT tournament_id,user_id,rank_number,performance_points
               FROM placement_rankings
               WHERE tournament_id=?
               ORDER BY user_id""",
            (tournament_id,),
        )
        stats = await self.bot.db.fetchall(
            """SELECT * FROM challenge_player_stats
               WHERE guild_id=? ORDER BY user_id""",
            (guild_id,),
        )
        payload = {
            "tournament_id": tournament_id,
            "ranks": [dict(row) for row in ranks],
            "stats": [dict(row) for row in stats],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    async def _rehearsal_state(self, guild_id: int) -> dict | None:
        raw = await self.bot.db.get_setting(guild_id, "ladder_rehearsal_mode")
        if not raw:
            return None
        try:
            state = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if state.get("status") == "active":
            try:
                expires = datetime.fromisoformat(state["expires_at"])
            except (KeyError, TypeError, ValueError):
                expires = datetime.now(timezone.utc)
            if expires <= datetime.now(timezone.utc):
                state["status"] = "expired_locked"
                await self.bot.db.set_setting(
                    guild_id,
                    "ladder_rehearsal_mode",
                    json.dumps(state, sort_keys=True),
                )
        return state

    async def _rehearsal_access(
        self,
        guild_id: int,
        *user_ids: int,
    ) -> tuple[bool, bool, dict | None]:
        state = await self._rehearsal_state(guild_id)
        if not state or state.get("status") == "inactive":
            return False, True, state
        if state.get("status") != "active":
            return True, False, state
        selected = {int(value) for value in state.get("player_ids", [])}
        return True, all(int(user_id) in selected for user_id in user_ids), state

    async def latest_rank(self, user_id: int):
        return await self.bot.db.fetchone(
            """SELECT * FROM placement_rankings WHERE user_id=?
               ORDER BY generated_at DESC,tournament_id DESC LIMIT 1""",
            (user_id,),
        )

    async def choose_player_challenge(
        self,
        interaction: discord.Interaction,
        action: str,
    ) -> None:
        if action == "check in":
            rows = await self.bot.db.fetchall(
                """SELECT c.id,c.challenger_id,c.defender_id,
                          c.challenger_rank,c.defender_rank,c.status
                   FROM challenges c
                   JOIN ladder_challenge_roster_members r
                     ON r.challenge_id=c.id
                   WHERE c.guild_id=? AND c.status='scheduled'
                     AND r.user_id=? AND r.active=1
                   ORDER BY c.id""",
                (interaction.guild_id, interaction.user.id),
            )
        elif action == "accept":
            where = "c.defender_id=? AND c.status='pending'"
            params = (interaction.user.id,)
        else:
            where = (
                "(c.challenger_id=? OR c.defender_id=?) "
                "AND c.status IN ('scheduled','live','overdue')"
            )
            params = (interaction.user.id, interaction.user.id)
        if action != "check in":
            rows = await self.bot.db.fetchall(
                f"""SELECT c.id,c.challenger_id,c.defender_id,
                           c.challenger_rank,c.defender_rank,c.status
                    FROM challenges c
                    WHERE c.guild_id=? AND {where} ORDER BY c.id""",
                (interaction.guild_id, *params),
            )
        if not rows:
            messages = {
                "accept": "You do not have a challenge waiting for acceptance.",
                "check in": "You do not have an accepted match waiting for check-in.",
                "report": "You do not have a match ready for result reporting.",
            }
            await interaction.response.send_message(messages[action], ephemeral=True)
            return
        if len(rows) == 1:
            challenge_id = rows[0]["id"]
            if action == "accept":
                await self.accept_challenge(interaction, challenge_id)
            elif action == "check in":
                await self.check_in(interaction, challenge_id)
            else:
                await self.show_ladder_submission_instructions(
                    interaction, challenge_id
                )
            return
        options = []
        for row in rows[:25]:
            opponent_id = (
                row["defender_id"]
                if interaction.user.id == row["challenger_id"]
                else row["challenger_id"]
            )
            member = interaction.guild.get_member(opponent_id) if interaction.guild else None
            opponent = member.display_name if member else f"Player {opponent_id}"
            options.append(
                discord.SelectOption(
                    label=f"Challenge #{row['id']} • {opponent}"[:100],
                    value=str(row["id"]),
                    description=f"{row['status'].replace('_', ' ').title()} • Rank #{row['defender_rank']}"[:100],
                    emoji="⚔️",
                )
            )
        await interaction.response.send_message(
            f"Choose which challenge you want to **{action}**:",
            view=ChallengeActionView(self, action, options),
            ephemeral=True,
        )

    async def choose_squad_challenge(
        self,
        interaction: discord.Interaction,
    ) -> None:
        rows = await self.bot.db.fetchall(
            """SELECT id,challenger_id,defender_id,defender_rank
               FROM challenges
               WHERE guild_id=? AND status='accepted'
                 AND (challenger_id=? OR defender_id=?)
               ORDER BY id""",
            (
                interaction.guild_id,
                interaction.user.id,
                interaction.user.id,
            ),
        )
        if not rows:
            await interaction.response.send_message(
                "You need an **accepted** challenge before registering a "
                "squad. Issue or accept a challenge first.",
                ephemeral=True,
            )
            return
        if len(rows) == 1:
            await self.open_squad_builder(interaction, rows[0]["id"])
            return
        options = []
        for row in rows[:25]:
            opponent_id = (
                row["defender_id"]
                if interaction.user.id == row["challenger_id"]
                else row["challenger_id"]
            )
            opponent = (
                interaction.guild.get_member(opponent_id)
                if interaction.guild
                else None
            )
            options.append(
                discord.SelectOption(
                    label=(
                        f"Challenge #{row['id']} • "
                        f"{opponent.display_name if opponent else opponent_id}"
                    )[:100],
                    value=str(row["id"]),
                    description=f"Rank #{row['defender_rank']} at stake",
                    emoji="👥",
                )
            )
        await interaction.response.send_message(
            "Choose the challenge whose squad you want to register:",
            view=SquadChallengeView(self, options),
            ephemeral=True,
        )

    async def open_squad_builder(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        row = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, interaction.guild_id),
        )
        if (
            not row
            or row["status"] != "accepted"
            or interaction.user.id
            not in (row["challenger_id"], row["defender_id"])
        ):
            await interaction.response.send_message(
                "That challenge is not ready for squad registration.",
                ephemeral=True,
            )
            return
        side = (
            "Challenger"
            if interaction.user.id == row["challenger_id"]
            else "Defender"
        )
        embed = discord.Embed(
            title=f"👥 Challenge #{challenge_id} — Register {side} Squad",
            description=(
                f"**Captain:** {interaction.user.mention}\n"
                "Choose exactly **2 starters** and up to **1 substitute**.\n\n"
                "Every player must have a Player Card plus the Verified Player "
                "and Cardholder roles. Squads lock when the match time is "
                "confirmed."
            ),
            color=discord.Color.from_rgb(122, 90, 248),
        )
        await interaction.response.send_message(
            embed=embed,
            view=SquadBuilderView(self, challenge_id, interaction.user.id),
            ephemeral=True,
        )

    @staticmethod
    def _member_has_ladder_roles(member: discord.Member) -> bool:
        names = {
            " ".join(re.sub(r"[^a-z0-9]+", " ", role.name.casefold()).split())
            for role in member.roles
        }
        return "verified player" in names and (
            "cardholder" in names or "player cardholder" in names
        )

    async def validate_ladder_squad_security(
        self, guild: discord.Guild, challenge_id: int
    ) -> str | None:
        """Revalidate locked participants and rank limits at every critical gate."""
        challenge = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, guild.id),
        )
        if not challenge:
            return "Challenge record not found."
        roster = await self.bot.db.fetchall(
            """SELECT side,squad_role,user_id FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1
               ORDER BY side,squad_role,user_id""",
            (challenge_id,),
        )
        starters = [
            row for row in roster
            if row["squad_role"] in ("captain", "starter")
        ]
        for side, captain_id in (
            ("challenger", challenge["challenger_id"]),
            ("defender", challenge["defender_id"]),
        ):
            side_starters = [row for row in starters if row["side"] == side]
            if len(side_starters) != 3:
                return f"The {side} squad must contain exactly one captain and two starters."
            captains = [
                row for row in side_starters
                if row["squad_role"] == "captain" and row["user_id"] == captain_id
            ]
            if len(captains) != 1:
                return f"The registered {side} captain is invalid."

        ids = [row["user_id"] for row in roster]
        if len(ids) != len(set(ids)):
            return "A player appears on both squads or in multiple positions."

        for row in roster:
            member = guild.get_member(row["user_id"])
            if member is None:
                try:
                    member = await guild.fetch_member(row["user_id"])
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    return f"Player `{row['user_id']}` is no longer available in the server."
            if member.bot or not self._member_has_ladder_roles(member):
                return f"{member.display_name} is no longer an eligible verified Cardholder."
            profile = await self.bot.db.fetchone(
                """SELECT 1 FROM player_profiles
                   WHERE guild_id=? AND user_id=? AND card_message_url IS NOT NULL""",
                (guild.id, member.id),
            )
            if not profile:
                return f"{member.display_name} no longer has a published Player Card."

        captain_rank = await self.latest_rank(challenge["challenger_id"])
        captain_number = (
            captain_rank["rank_number"]
            if captain_rank and captain_rank["rank_number"] is not None
            else 26
        )
        for row in roster:
            if row["side"] != "challenger" or row["squad_role"] == "captain":
                continue
            support_rank = await self.latest_rank(row["user_id"])
            support_number = (
                support_rank["rank_number"]
                if support_rank and support_rank["rank_number"] is not None
                else 26
            )
            if support_number < captain_number:
                captain_label = f"#{captain_number}" if captain_number <= 25 else "Unranked"
                return (
                    f"<@{row['user_id']}> is ranked #{support_number}, above the "
                    f"Challenger ({captain_label})."
                )
        return None

    async def save_squad(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        starters: tuple[discord.Member, discord.Member],
        substitute: discord.Member | None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, interaction.guild_id),
        )
        if not row or row["status"] != "accepted":
            await interaction.followup.send(
                "This challenge is no longer accepting squad changes.",
                ephemeral=True,
            )
            return
        if interaction.user.id == row["challenger_id"]:
            side, captain_id = "challenger", row["challenger_id"]
        elif interaction.user.id == row["defender_id"]:
            side, captain_id = "defender", row["defender_id"]
        else:
            await interaction.followup.send(
                "Only the Challenger or Defender can register a squad.",
                ephemeral=True,
            )
            return

        selected = [interaction.user, *starters]
        if substitute:
            selected.append(substitute)
        if any(not isinstance(member, discord.Member) for member in selected):
            await interaction.followup.send(
                "Every selection must be a current Globo Sports member.",
                ephemeral=True,
            )
            return
        if any(member.bot for member in selected):
            await interaction.followup.send(
                "Bots cannot join a challenge squad.",
                ephemeral=True,
            )
            return
        if len({member.id for member in selected}) != len(selected):
            await interaction.followup.send(
                "Choose different players for every squad position.",
                ephemeral=True,
            )
            return
        rehearsal_active, rehearsal_allowed, _ = await self._rehearsal_access(
            interaction.guild_id,
            *(member.id for member in selected),
        )
        if rehearsal_active and not rehearsal_allowed:
            await interaction.followup.send(
                "🧪 Every rehearsal squad member must be one of the six "
                "staff-selected test players.",
                ephemeral=True,
            )
            return

        for member in selected:
            if not self._member_has_ladder_roles(member):
                await interaction.followup.send(
                    f"{member.mention} needs both **Verified Player** and "
                    "**Cardholder** before joining this squad.",
                    ephemeral=True,
                )
                return
            profile = await self.bot.db.fetchone(
                """SELECT 1 FROM player_profiles
                   WHERE guild_id=? AND user_id=?
                     AND card_message_url IS NOT NULL""",
                (interaction.guild_id, member.id),
            )
            if not profile:
                await interaction.followup.send(
                    f"{member.mention} must finish and publish a Player Card "
                    "before joining this squad.",
                    ephemeral=True,
                )
                return

        if side == "challenger":
            captain_rank = await self.latest_rank(captain_id)
            captain_number = (
                captain_rank["rank_number"]
                if captain_rank and captain_rank["rank_number"] is not None
                else 26
            )
            for member in selected[1:]:
                support_rank = await self.latest_rank(member.id)
                support_number = (
                    support_rank["rank_number"]
                    if support_rank
                    and support_rank["rank_number"] is not None
                    else 26
                )
                if support_number < captain_number:
                    captain_label = (
                        f"#{captain_number}"
                        if captain_number <= 25
                        else "Unranked"
                    )
                    await interaction.followup.send(
                        f"❌ {member.mention} is ranked **#{support_number}**, "
                        f"above the Challenger ({captain_label}). Choose a "
                        "player at the Challenger’s rank, below it, or "
                        "Unranked.",
                        ephemeral=True,
                    )
                    return

        try:
            await self.bot.db.replace_ladder_squad(
                challenge_id=challenge_id,
                side=side,
                captain_id=captain_id,
                starter_ids=(starters[0].id, starters[1].id),
                substitute_id=substitute.id if substitute else None,
                actor_id=interaction.user.id,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"❌ {exc}",
                ephemeral=True,
            )
            return

        squads = await self.bot.db.fetchall(
            """SELECT side,COUNT(*) member_count
               FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1
               GROUP BY side""",
            (challenge_id,),
        )
        ready_sides = {item["side"] for item in squads if item["member_count"] >= 3}
        mentions = "\n".join(
            [
                f"👑 **Captain:** {interaction.user.mention}",
                f"⚽ **Starter:** {starters[0].mention}",
                f"⚽ **Starter:** {starters[1].mention}",
                (
                    f"🔄 **Substitute:** {substitute.mention}"
                    if substitute
                    else "🔄 **Substitute:** None"
                ),
            ]
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.squad_registered",
            f"challenge={challenge_id};side={side}",
        )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            f"👥 {side.title()} 3v3 Squad Registered",
            (
                f"{mentions}\n\n"
                f"**Squad status:** {'✅ Both squads ready' if len(ready_sides) == 2 else '⏳ Opposing squad pending'}"
            ),
            discord.Color.green(),
        )
        await interaction.followup.send(
            embed=discord.Embed(
                title="✅ 3v3 Squad Saved",
                description=(
                    f"{mentions}\n\n"
                    + (
                        "Both squads are ready. The Defender should now offer "
                        "**3 reasonable times across at least 2 dates**."
                        if len(ready_sides) == 2
                        else "Waiting for the opposing captain to register."
                    )
                ),
                color=discord.Color.green(),
            ),
            ephemeral=True,
        )

    async def schedule_button_action(
        self,
        interaction: discord.Interaction,
    ) -> None:
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times,d.deadline_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=? AND c.status='accepted'
                 AND (c.challenger_id=? OR c.defender_id=?)
               ORDER BY c.id DESC LIMIT 1""",
            (
                interaction.guild_id,
                interaction.user.id,
                interaction.user.id,
            ),
        )
        if not row:
            await interaction.response.send_message(
                "You do not have an accepted challenge waiting for match times.",
                ephemeral=True,
            )
            return
        if interaction.user.id == row["defender_id"]:
            counts = await self.bot.db.fetchall(
                """SELECT side,COUNT(*) member_count
                   FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND active=1 GROUP BY side""",
                (row["id"],),
            )
            ready = {item["side"] for item in counts if item["member_count"] >= 3}
            if ready != {"challenger", "defender"}:
                await interaction.response.send_message(
                    "Both captains must register complete 3v3 squads before "
                    "the Defender offers match times.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_modal(TimeOfferModal(self, row["id"]))
            return
        await self.show_time_options(interaction, row)

    async def _availability_challenge(
        self,
        interaction: discord.Interaction,
    ):
        return await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times,d.deadline_at,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
               WHERE c.guild_id=? AND c.status='accepted'
                 AND r.squad_role IN ('captain','starter')
               ORDER BY c.id DESC LIMIT 1""",
            (interaction.user.id, interaction.guild_id),
        )

    @staticmethod
    def _availability_payload(row):
        try:
            payload = json.loads(row["proposed_times"] or "")
            values = payload["options"]
            if (
                len(values) != 3
                or any(
                    not isinstance(value, dict)
                    or "scheduled_at" not in value
                    or "label" not in value
                    for value in values
                )
            ):
                raise ValueError
            for value in values:
                datetime.fromisoformat(value["scheduled_at"])
            return payload
        except (
            TypeError,
            ValueError,
            KeyError,
            json.JSONDecodeError,
        ):
            return None

    async def availability_button_action(
        self,
        interaction: discord.Interaction,
    ) -> None:
        row = await self._availability_challenge(interaction)
        if not row:
            await interaction.response.send_message(
                "You must be one of the six registered starters in an accepted "
                "challenge to submit availability.",
                ephemeral=True,
            )
            return
        payload = self._availability_payload(row)
        if payload is None:
            await interaction.response.send_message(
                "The Defender must offer the three match-time choices first.",
                ephemeral=True,
            )
            return
        options = []
        for index, value in enumerate(payload["options"]):
            scheduled = datetime.fromisoformat(value["scheduled_at"])
            options.append(
                discord.SelectOption(
                    label=f"Option {index + 1}: {scheduled:%a %b %d, %I:%M %p}"[:100],
                    value=str(index),
                    description="Displayed in your local time in the summary.",
                    emoji="🕒",
                )
            )
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"📅 Challenge #{row['id']} — Mark Availability",
                description=(
                    "Select **every** option you can genuinely attend. You may "
                    "submit again to replace your choices.\n\n"
                    + "\n".join(
                        f"**{index + 1}.** "
                        f"<t:{int(datetime.fromisoformat(value['scheduled_at']).timestamp())}:F>"
                        for index, value in enumerate(payload["options"])
                    )
                ),
                color=discord.Color.blurple(),
            ),
            view=AvailabilityView(self, row["id"], options),
            ephemeral=True,
        )

    async def save_availability(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        option_indexes: set[int],
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not option_indexes or not option_indexes.issubset({0, 1, 2}):
            await interaction.followup.send(
                "Choose at least one valid time.",
                ephemeral=True,
            )
            return
        async with self._availability_lock:
            row = await self.bot.db.fetchone(
                """SELECT c.status,d.proposed_times,d.deadline_at
                   FROM challenges c
                   JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   JOIN ladder_challenge_roster_members r
                     ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
                   WHERE c.id=? AND c.guild_id=?
                     AND r.squad_role IN ('captain','starter')""",
                (interaction.user.id, challenge_id, interaction.guild_id),
            )
            if not row or row["status"] != "accepted":
                await interaction.followup.send(
                    "This availability request is no longer active.",
                    ephemeral=True,
                )
                return
            payload = self._availability_payload(row)
            if payload is None:
                await interaction.followup.send(
                    "The time choices changed or are invalid. Reopen the "
                    "Challenge Center and try again.",
                    ephemeral=True,
                )
                return
            now = datetime.now(timezone.utc)
            deadline = datetime.fromisoformat(row["deadline_at"])
            if now > deadline.astimezone(timezone.utc):
                await interaction.followup.send(
                    "The challenge deadline has passed. Staff must review it.",
                    ephemeral=True,
                )
                return
            await self.bot.db.execute(
                """DELETE FROM ladder_challenge_availability
                   WHERE challenge_id=? AND user_id=?""",
                (challenge_id, interaction.user.id),
            )
            for option_index in sorted(option_indexes):
                await self.bot.db.execute(
                    """INSERT INTO ladder_challenge_availability(
                           challenge_id,user_id,option_index,available,updated_at
                       ) VALUES(?,?,?,?,?)""",
                    (
                        challenge_id,
                        interaction.user.id,
                        option_index,
                        1,
                        utc_now(),
                    ),
                )
            await self.bot.db.audit(
                interaction.guild_id,
                interaction.user.id,
                "top25.availability_saved",
                (
                    f"challenge={challenge_id};"
                    f"options={','.join(map(str, sorted(option_indexes)))}"
                ),
            )
        await interaction.followup.send(
            "✅ Availability saved. Reopen **Mark Availability** whenever you "
            "need to replace your choices.",
            ephemeral=True,
        )

    async def availability_summary(self, challenge_id: int):
        starters = await self.bot.db.fetchall(
            """SELECT user_id FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1
                 AND squad_role IN ('captain','starter')""",
            (challenge_id,),
        )
        starter_ids = {int(row["user_id"]) for row in starters}
        counts = {0: 0, 1: 0, 2: 0}
        responded: set[int] = set()
        if starter_ids:
            rows = await self.bot.db.fetchall(
                """SELECT user_id,option_index FROM ladder_challenge_availability
                   WHERE challenge_id=? AND available=1""",
                (challenge_id,),
            )
            for row in rows:
                user_id = int(row["user_id"])
                option_index = int(row["option_index"])
                if user_id in starter_ids and option_index in counts:
                    counts[option_index] += 1
                    responded.add(user_id)
        return counts, len(responded), len(starter_ids)

    async def overlap_button_action(
        self,
        interaction: discord.Interaction,
    ) -> None:
        row = await self._availability_challenge(interaction)
        if not row:
            await interaction.response.send_message(
                "You are not a starter in an accepted challenge.",
                ephemeral=True,
            )
            return
        payload = self._availability_payload(row)
        if payload is None:
            await interaction.response.send_message(
                "The Defender has not offered valid match times yet.",
                ephemeral=True,
            )
            return
        counts, responded, expected = await self.availability_summary(row["id"])

        def heat(count: int) -> str:
            if count >= 6:
                return "🟩"
            if count == 5:
                return "🟪"
            if count >= 3:
                return "🟦"
            return "⬜"

        lines = []
        for index, value in enumerate(payload["options"]):
            timestamp = int(
                datetime.fromisoformat(value["scheduled_at"]).timestamp()
            )
            lines.append(
                f"{heat(counts[index])} **{counts[index]}/6** • "
                f"<t:{timestamp}:F>"
            )
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🌡️ Challenge #{row['id']} — Availability Overlap",
                description=(
                    "\n".join(lines)
                    + f"\n\n**Responses:** {responded}/{expected} starters\n"
                    "⬜ 0–2 • 🟦 3–4 • 🟪 5 • 🟩 all 6"
                ),
                color=(
                    discord.Color.green()
                    if 6 in counts.values()
                    else discord.Color.blurple()
                ),
            ),
            ephemeral=True,
        )

    @staticmethod
    def _parse_offer_date(value: str) -> datetime | None:
        cleaned = " ".join(value.strip().replace(",", "").split())
        now = datetime.now(ZoneInfo("America/New_York"))
        for pattern in ("%Y-%m-%d", "%B %d", "%b %d", "%m/%d"):
            try:
                parsed = datetime.strptime(cleaned, pattern)
                if pattern != "%Y-%m-%d":
                    parsed = parsed.replace(year=now.year)
                return parsed.replace(tzinfo=now.tzinfo)
            except ValueError:
                continue
        return None

    @staticmethod
    def _parse_offer_clock(
        date_value: datetime,
        value: str,
    ) -> datetime | None:
        cleaned = re.sub(
            r"\b(?:ET|EST|EDT)\b",
            "",
            value,
            flags=re.IGNORECASE,
        ).strip()
        for pattern in ("%I:%M %p", "%I %p", "%H:%M"):
            try:
                clock = datetime.strptime(cleaned.upper(), pattern)
                return date_value.replace(
                    hour=clock.hour,
                    minute=clock.minute,
                    second=0,
                    microsecond=0,
                )
            except ValueError:
                continue
        return None

    async def save_time_options(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        date_1: str,
        times_date_1: str,
        date_2: str,
        time_date_2: str,
        server_region: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.deadline_at FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (challenge_id, interaction.guild_id),
        )
        if (
            not row
            or row["status"] != "accepted"
            or interaction.user.id != row["defender_id"]
        ):
            await interaction.followup.send(
                "Only the Defender may offer times for an accepted challenge.",
                ephemeral=True,
            )
            return
        first_date = self._parse_offer_date(date_1)
        second_date = self._parse_offer_date(date_2)
        if not first_date or not second_date:
            await interaction.followup.send(
                "Use simple dates such as **July 28**, **Jul 28**, "
                "**07/28**, or **2026-07-28**.",
                ephemeral=True,
            )
            return
        if first_date.date() == second_date.date():
            await interaction.followup.send(
                "The three choices must cover at least **2 different dates**.",
                ephemeral=True,
            )
            return
        deadline = datetime.fromisoformat(row["deadline_at"])
        if any(
            offered.date() > deadline.astimezone(offered.tzinfo).date()
            for offered in (first_date, second_date)
        ):
            await interaction.followup.send(
                f"Every choice must fall before the seven-day deadline "
                f"<t:{int(deadline.timestamp())}:F>.",
                ephemeral=True,
            )
            return
        first_times = [
            item.strip()
            for item in re.split(
                r"\s+(?:and|or)\s+|[,;]",
                times_date_1,
                flags=re.IGNORECASE,
            )
            if item.strip()
        ]
        if len(first_times) != 2:
            await interaction.followup.send(
                "Enter exactly two first-date times, for example "
                "**7:00 PM ET and 9:00 PM ET**.",
                ephemeral=True,
            )
            return
        region = " ".join(server_region.strip().split()) or "Central"
        offered_values = (
            (first_date, first_times[0], date_1),
            (first_date, first_times[1], date_1),
            (second_date, time_date_2.strip(), date_2),
        )
        parsed_options = [
            self._parse_offer_clock(date_value, time_value)
            for date_value, time_value, _ in offered_values
        ]
        if any(value is None for value in parsed_options):
            await interaction.followup.send(
                "Use times such as **7:00 PM ET**, **9 PM ET**, or **19:00**.",
                ephemeral=True,
            )
            return
        now = datetime.now(ZoneInfo("America/New_York"))
        if any(value <= now for value in parsed_options):
            await interaction.followup.send(
                "Every offered time must be in the future.",
                ephemeral=True,
            )
            return
        if any(value > deadline.astimezone(value.tzinfo) for value in parsed_options):
            await interaction.followup.send(
                "Every offered time must fall inside the seven-day deadline.",
                ephemeral=True,
            )
            return
        options = [
            {
                "label": f"{date_label.strip()} • {time_value}",
                "scheduled_at": parsed.isoformat(),
            }
            for (date_value, time_value, date_label), parsed in zip(
                offered_values,
                parsed_options,
            )
        ]
        payload = json.dumps(
            {"options": options, "server_region": region},
            separators=(",", ":"),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details SET proposed_times=?
               WHERE challenge_id=?""",
            (payload, challenge_id),
        )
        # Replacing the offered times invalidates every prior availability
        # response. This prevents stale votes from confirming a new time.
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_availability WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads SET server_region=?,
               updated_by=?,updated_at=? WHERE challenge_id=?""",
            (region, interaction.user.id, utc_now(), challenge_id),
        )
        choices = "\n".join(
            f"**{index}.** <t:{int(datetime.fromisoformat(value['scheduled_at']).timestamp())}:F>"
            for index, value in enumerate(options, 1)
        )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "🕒 Three Match Times Offered",
            (
                f"{choices}\n"
                f"🌎 **Server:** {region}\n\n"
                "All six starters should press **Mark Availability**. "
                "The Challenger may confirm an option after it reaches **6/6**."
            ),
            discord.Color.blue(),
        )
        await interaction.followup.send(
            f"✅ Times saved for challenge **#{challenge_id}**:\n"
            f"{choices}\n🌎 **Server:** {region}\n\n"
            "Every starter can now press **Mark Availability**.",
            ephemeral=True,
        )

    async def show_time_options(self, interaction, row) -> None:
        try:
            payload = json.loads(row["proposed_times"] or "")
            values = payload["options"]
            region = payload.get("server_region", "Central")
            if (
                len(values) != 3
                or any(
                    not isinstance(value, dict)
                    or "label" not in value
                    or "scheduled_at" not in value
                    for value in values
                )
            ):
                raise ValueError
        except (TypeError, ValueError, KeyError, json.JSONDecodeError):
            await interaction.response.send_message(
                "The Defender has not submitted the required three guided "
                "time choices yet.",
                ephemeral=True,
            )
            return
        counts, responded, expected = await self.availability_summary(row["id"])
        full_overlap = {
            index for index, count in counts.items() if count >= 6
        }
        if not full_overlap:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title=f"🌡️ Challenge #{row['id']} — Waiting for Overlap",
                    description=(
                        "\n".join(
                            f"**Option {index + 1}:** {counts[index]}/6 available"
                            for index in range(3)
                        )
                        + f"\n\n**Responses:** {responded}/{expected} starters\n"
                        "All six starters must mark availability before the "
                        "Challenger confirms kickoff."
                    ),
                    color=discord.Color.orange(),
                ),
                ephemeral=True,
            )
            return
        options = [
            discord.SelectOption(
                label=f"Option {index}: {value['label']}"[:100],
                value=str(index - 1),
                description=f"Server: {region}"[:100],
                emoji="🕒",
            )
            for index, value in enumerate(values, 1)
            if (index - 1) in full_overlap
        ]
        await interaction.response.send_message(
            f"Choose the official time for challenge **#{row['id']}**.\n"
            f"🌎 **Server:** {region}",
            view=ScheduleTimeView(self, row["id"], options),
            ephemeral=True,
        )

    async def confirm_selected_time(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        option_index: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (challenge_id, interaction.guild_id),
        )
        if (
            not row
            or row["status"] != "accepted"
            or interaction.user.id != row["challenger_id"]
        ):
            await interaction.followup.send(
                "Only the Challenger may choose a time for an accepted challenge.",
                ephemeral=True,
            )
            return
        try:
            payload = json.loads(row["proposed_times"])
            selected = payload["options"][option_index]
            region = payload.get("server_region", "Central")
        except (TypeError, ValueError, KeyError, IndexError, json.JSONDecodeError):
            await interaction.followup.send(
                "Those time options are no longer valid. Ask the Defender to "
                "submit them again.",
                ephemeral=True,
            )
            return
        counts, _, expected = await self.availability_summary(challenge_id)
        if expected != 6 or counts.get(option_index, 0) != 6:
            await interaction.followup.send(
                "That time no longer has confirmed **6/6 starter overlap**. "
                "Ask every starter to update availability and try again.",
                ephemeral=True,
            )
            return
        security_error = await self.validate_ladder_squad_security(
            interaction.guild, challenge_id
        )
        if security_error:
            await interaction.followup.send(
                f"Security check blocked roster lock: {security_error}",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "UPDATE challenges SET status='scheduled' WHERE id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details SET scheduled_at=?
               WHERE challenge_id=?""",
            (selected["scheduled_at"], challenge_id),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads SET locked_at=COALESCE(locked_at,?),
               updated_by=?,updated_at=? WHERE challenge_id=?""",
            (utc_now(), interaction.user.id, utc_now(), challenge_id),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.time_confirmed_rosters_locked",
            (
                f"challenge={challenge_id};"
                f"time={selected['scheduled_at']};server={region}"
            ),
        )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "🔒 Match Scheduled — Squads Locked",
            (
                f"🕒 **Time:** <t:{int(datetime.fromisoformat(selected['scheduled_at']).timestamp())}:F>\n"
                f"🌎 **Server:** {region}\n"
                "👥 Both 3v3 squads are now locked.\n"
                "✅ Check-in opens 30 minutes before the match."
            ),
            discord.Color.green(),
        )
        await interaction.followup.send(
            f"✅ Challenge **#{challenge_id}** scheduled.\n"
            f"🕒 <t:{int(datetime.fromisoformat(selected['scheduled_at']).timestamp())}:F>\n"
            f"🌎 **{region} server**\n"
            "🔒 Both squads are locked.",
            ephemeral=True,
        )

    async def show_eligible_opponents(self, interaction: discord.Interaction) -> None:
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return
        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?", (interaction.guild_id,)
        )
        rehearsal_active, rehearsal_allowed, rehearsal = (
            await self._rehearsal_access(
                interaction.guild_id,
                interaction.user.id,
            )
        )
        if rehearsal_active and not rehearsal_allowed:
            await interaction.response.send_message(
                "🧪 The Ladder is temporarily locked to a six-player staff "
                "rehearsal. Normal challenges remain protected.",
                ephemeral=True,
            )
            return
        open_now, state = self.window_state(
            settings["timezone"] if settings else "America/New_York"
        )
        if not open_now and not rehearsal_active:
            await interaction.response.send_message(
                f"🔒 Challenges are closed right now.\n**{state}**\n"
                "They open automatically on days 1–7 and 15–21.",
                ephemeral=True,
            )
            return
        latest = await self.bot.db.fetchone(
            "SELECT tournament_id FROM placement_rankings "
            "ORDER BY generated_at DESC,tournament_id DESC LIMIT 1"
        )
        if not latest:
            await interaction.response.send_message(
                "The official Top 25 has not been generated yet.", ephemeral=True
            )
            return
        challenger = await self.bot.db.fetchone(
            "SELECT * FROM placement_rankings WHERE tournament_id=? AND user_id=? LIMIT 1",
            (latest["tournament_id"], interaction.user.id),
        )
        if challenger and challenger["rank_number"] is not None:
            low_rank = max(1, challenger["rank_number"] - 3)
            high_rank = challenger["rank_number"] - 1
            eligibility = f"You are **#{challenger['rank_number']}**. Choose ranks **#{low_rank}–#{high_rank}**."
        else:
            low_rank, high_rank = 21, 25
            eligibility = "You are **Unranked**. Choose a player ranked **#21–#25**."
        rows = await self.bot.db.fetchall(
            """SELECT rank_number,user_id,display_name FROM placement_rankings
               WHERE tournament_id=? AND rank_number BETWEEN ? AND ?
               AND user_id IS NOT NULL ORDER BY rank_number""",
            (latest["tournament_id"], low_rank, high_rank),
        )
        options = []
        for row in rows:
            if row["user_id"] == interaction.user.id:
                continue
            if (
                rehearsal_active
                and int(row["user_id"])
                not in {int(value) for value in rehearsal.get("player_ids", [])}
            ):
                continue
            member = interaction.guild.get_member(row["user_id"]) if interaction.guild else None
            display_name = member.display_name if member else row["display_name"]
            options.append(
                discord.SelectOption(
                    label=f"#{row['rank_number']} • {display_name}"[:100],
                    value=str(row["user_id"]),
                    description=f"Challenge {display_name} for rank #{row['rank_number']}"[:100],
                    emoji="⚔️",
                )
            )
        if not options:
            await interaction.response.send_message(
                f"{eligibility}\n\nNo eligible opponents are currently available.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=discord.Embed(
                title="⚔️ Choose Your Opponent",
                description=(
                    f"{eligibility}\n\n"
                    "The menu contains only players you are allowed to challenge. "
                    "Select one name to continue."
                ),
                color=discord.Color.from_rgb(186, 56, 255),
            ),
            view=EligibleOpponentView(self, options),
            ephemeral=True,
        )

    async def post_case_update(
        self,
        guild_id: int,
        challenge_id: int,
        title: str,
        description: str,
        color: discord.Color,
        evidence_url: str | None = None,
        view: discord.ui.View | None = None,
    ) -> None:
        """Mirror every lifecycle event into the visual staff case feed."""
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (guild_id,)
        )
        channel_id = (
            settings["staff_channel_id"]
            if settings and settings["staff_channel_id"]
            else DEFAULT_STAFF_TICKET_CHANNEL_ID
        )
        details = await self.bot.db.fetchone(
            "SELECT announcement_thread_id FROM ladder_challenge_details WHERE challenge_id=?",
            (challenge_id,),
        )
        destination = None
        if details and details["announcement_thread_id"]:
            destination = guild.get_channel(details["announcement_thread_id"])
            if destination is None:
                try:
                    destination = await guild.fetch_channel(details["announcement_thread_id"])
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    destination = None
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        embed = discord.Embed(
            title=title,
            description=description,
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Case", value=f"Challenge `#{challenge_id}`")
        if evidence_url:
            embed.add_field(
                name="Evidence",
                value=self.evidence_links(evidence_url),
                inline=False,
            )
        embed.set_footer(text="Globo Sports • Ladder Operations • Permanent case timeline")
        try:
            if destination and hasattr(destination, "send"):
                message = await destination.send(embed=embed, view=view)
            elif isinstance(channel, discord.ForumChannel):
                created = await channel.create_thread(
                    name=f"⚔️ Challenge #{challenge_id} • Staff Case",
                    embed=embed,
                    view=view,
                    reason="Globo Sports ladder case timeline",
                )
                destination = created.thread
                message = created.message
                await self.bot.db.execute(
                    """UPDATE ladder_challenge_details SET announcement_thread_id=?,
                       announcement_message_id=? WHERE challenge_id=?""",
                    (destination.id, message.id, challenge_id),
                )
            elif hasattr(channel, "send"):
                message = await channel.send(embed=embed, view=view)
                await self.bot.db.execute(
                    "UPDATE ladder_challenge_details SET announcement_message_id=? WHERE challenge_id=?",
                    (message.id, challenge_id),
                )
        except (discord.Forbidden, discord.HTTPException):
            return

    def ladder_review_view(self, challenge_id: int) -> LadderEvidenceReviewView:
        view = LadderEvidenceReviewView(self, challenge_id)
        self.bot.add_view(view)
        return view

    @staticmethod
    def evidence_links(value: str) -> str:
        urls = [item.strip() for item in value.splitlines() if item.strip()][:3]
        return " • ".join(
            f"[Open image {index}]({url})" for index, url in enumerate(urls, 1)
        ) or "No evidence link"

    async def post_challenge_recap(
        self,
        row,
        outcome: str,
        rank_movement: str,
    ) -> bool:
        """Publish the final visual recap to the configured announcements channel."""
        channel_id = await self.bot.db.get_setting(row["guild_id"], "announcements_channel_id")
        if not channel_id:
            await self.post_case_update(
                row["guild_id"], row["id"], "⚠️ Public Recap Not Delivered",
                "Configure an announcements channel with `/setup channel` to publish public recaps.",
                discord.Color.orange(),
            )
            return False
        channel = self.bot.get_channel(int(channel_id))
        if not channel or not hasattr(channel, "send"):
            return False
        details = await self.bot.db.fetchone(
            "SELECT * FROM ladder_challenge_details WHERE challenge_id=?", (row["id"],)
        )
        challenger_profile = await self.bot.db.fetchone(
            "SELECT card_message_url,player_card_url FROM player_profiles WHERE guild_id=? AND user_id=?",
            (row["guild_id"], row["challenger_id"]),
        )
        defender_profile = await self.bot.db.fetchone(
            "SELECT card_message_url,player_card_url FROM player_profiles WHERE guild_id=? AND user_id=?",
            (row["guild_id"], row["defender_id"]),
        )
        embed = discord.Embed(
            title="🏆 LADDER CHALLENGE — FINAL RECAP",
            description=(
                f"## <@{row['challenger_id']}> "
                f"**{details['challenger_score']}–{details['defender_score']}** "
                f"<@{row['defender_id']}>\n\n{outcome}"
            ),
            color=discord.Color.gold(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="📈 Official Rank Movement",
            value=rank_movement,
            inline=False,
        )
        embed.add_field(
            name="🏟️ Match Timeline",
            value=(
                f"**Scheduled:** {details['scheduled_at'] or 'Time arranged privately'}\n"
                f"**Challenger check-in:** {'✅ Confirmed' if details['challenger_checked_in_at'] else '➖ Not recorded'}\n"
                f"**Defender check-in:** {'✅ Confirmed' if details['defender_checked_in_at'] else '➖ Not recorded'}\n"
                f"**Completed:** <t:{int(datetime.now(timezone.utc).timestamp())}:F>"
            ),
            inline=False,
        )
        card_links = []
        if challenger_profile and (challenger_profile["card_message_url"] or challenger_profile["player_card_url"]):
            card_links.append(
                f"[Challenger Player Card]({challenger_profile['card_message_url'] or challenger_profile['player_card_url']})"
            )
        if defender_profile and (defender_profile["card_message_url"] or defender_profile["player_card_url"]):
            card_links.append(
                f"[Defender Player Card]({defender_profile['card_message_url'] or defender_profile['player_card_url']})"
            )
        if card_links:
            embed.add_field(name="🪪 Players", value=" • ".join(card_links), inline=False)
        if details["evidence_url"]:
            embed.add_field(
                name="📸 Approved Evidence",
                value=self.evidence_links(details["evidence_url"]),
                inline=False,
            )
        embed.set_footer(text=f"Globo Sports • Official Challenge #{row['id']} • Ladder updated")
        try:
            await channel.send(embed=embed)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    async def _active_for(self, guild_id: int, *user_ids: int):
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        player_placeholders = ",".join("?" for _ in user_ids)
        active = await self.bot.db.fetchone(
            f"""SELECT * FROM challenges WHERE guild_id=? AND status IN ({placeholders})
                AND (challenger_id IN ({player_placeholders}) OR defender_id IN ({player_placeholders}))
                LIMIT 1""",
            (guild_id, *ACTIVE_STATUSES, *user_ids, *user_ids),
        )
        if active:
            return active
        return await self.bot.db.fetchone(
            f"""SELECT c.* FROM challenges c
                JOIN ladder_challenge_roster_members r ON r.challenge_id=c.id
                WHERE c.guild_id=? AND c.status IN ({placeholders})
                  AND r.active=1 AND r.user_id IN ({player_placeholders})
                LIMIT 1""",
            (guild_id, *ACTIVE_STATUSES, *user_ids),
        )

    async def create_challenge(self, interaction: discord.Interaction, defender: discord.Member) -> None:
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return
        if onboarding:
            defender_status = await onboarding.competition_eligibility(defender)
            if not defender_status["eligible"]:
                await interaction.response.send_message(
                    "That player is temporarily unavailable for challenges "
                    "because their five-step Player Card eligibility is incomplete.",
                    ephemeral=True,
                )
                return
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (interaction.guild_id,)
        )
        rehearsal_active, rehearsal_allowed, _ = await self._rehearsal_access(
            interaction.guild_id,
            interaction.user.id,
            defender.id,
        )
        if rehearsal_active and not rehearsal_allowed:
            await interaction.response.send_message(
                "🧪 The Ladder is temporarily locked to the six selected "
                "rehearsal players. No unrelated challenge was created.",
                ephemeral=True,
            )
            return
        timezone_name = settings["timezone"] if settings else "America/New_York"
        is_open, window = self.window_state(timezone_name)
        if not is_open and not rehearsal_active:
            await interaction.response.send_message(
                f"🔒 Challenge requests are closed.\nCurrent status: **{window}**\n"
                "Windows open automatically on the 1st–7th and 15th–21st.",
                ephemeral=True,
            )
            return
        if defender.id == interaction.user.id:
            await interaction.response.send_message("You cannot challenge yourself.", ephemeral=True)
            return
        challenger = await self.latest_rank(interaction.user.id)
        target = await self.latest_rank(defender.id)
        if not target or target["rank_number"] is None:
            await interaction.response.send_message(
                "That player is not currently ranked in the Top 25.", ephemeral=True
            )
            return
        if challenger and challenger["rank_number"] is not None:
            gap = challenger["rank_number"] - target["rank_number"]
            eligible = 1 <= gap <= 3
            explanation = "Ranked players may challenge only 1–3 places above."
            challenger_rank = challenger["rank_number"]
        else:
            eligible = 21 <= target["rank_number"] <= 25
            explanation = "Unranked players may challenge only ranks #21–#25."
            challenger_rank = 0
        if not eligible:
            await interaction.response.send_message(f"❌ {explanation}", ephemeral=True)
            return
        if await self._active_for(interaction.guild_id, interaction.user.id, defender.id):
            await interaction.response.send_message(
                "One of you already has an active challenge. Finish it before starting another.",
                ephemeral=True,
            )
            return
        deadline = datetime.now(timezone.utc) + timedelta(days=7)
        challenge_id = await self.bot.db.execute(
            """INSERT INTO challenges(guild_id,challenger_id,defender_id,challenger_rank,
               defender_rank,status,created_at) VALUES(?,?,?,?,?,'pending',?)""",
            (
                interaction.guild_id, interaction.user.id, defender.id,
                challenger_rank, target["rank_number"], utc_now(),
            ),
        )
        await self.bot.db.execute(
            "INSERT INTO ladder_challenge_details(challenge_id,deadline_at) VALUES(?,?)",
            (challenge_id, deadline.isoformat()),
        )
        await self.bot.db.audit(
            interaction.guild_id, interaction.user.id, "top25.challenge",
            f"challenge={challenge_id};defender={defender.id}",
        )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "⚔️ New Ladder Challenge",
            (
                f"**Challenger:** {interaction.user.mention}\n"
                f"**Defender:** {defender.mention} (`#{target['rank_number']}`)\n"
                f"**Deadline:** <t:{int(deadline.timestamp())}:F>\n"
                f"**Window:** {window}"
            ),
            discord.Color.from_rgb(186, 56, 255),
        )
        embed = discord.Embed(
            title="⚔️ Challenge Issued",
            description=(
                f"{interaction.user.mention} challenged {defender.mention} for **#{target['rank_number']}**.\n\n"
                f"⏳ Complete by <t:{int(deadline.timestamp())}:F>\n"
                "👑 Defender: accept the challenge.\n"
                "👥 Both captains: register a 3v3 squad.\n"
                "🕒 Defender offers 3 times; Challenger chooses 1.\n"
                "🏟️ All 6 starters check in before playing.\n"
                "📸 Upload every individual-game scoreboard."
            ),
            color=discord.Color.from_rgb(186, 56, 255),
        )
        await interaction.response.send_message(embed=embed)
        try:
            await defender.send(
                f"⚔️ You received Globo Sports challenge **#{challenge_id}** from "
                f"{interaction.user.display_name}. Open the Challenge Center and press **Accept Challenge**."
            )
        except discord.HTTPException:
            pass

    @top25.command(name="challenge", description="Challenge an eligible ladder opponent.")
    async def challenge(self, interaction: discord.Interaction, defender: discord.Member):
        await self.create_challenge(interaction, defender)

    async def accept_challenge(self, interaction: discord.Interaction, challenge_id: int) -> None:
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return
        row = await self.bot.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        if not row or row["defender_id"] != interaction.user.id or row["status"] != "pending":
            await interaction.response.send_message("That pending challenge is not available to you.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE challenges SET status='accepted' WHERE id=?", (challenge_id,))
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "top25.accept", str(challenge_id))
        await self.post_case_update(
            interaction.guild_id, challenge_id, "✅ Challenge Accepted",
            f"<@{row['defender_id']}> accepted the challenge from <@{row['challenger_id']}>.",
            discord.Color.green(),
        )
        await interaction.response.send_message(
            f"✅ Challenge **#{challenge_id}** accepted.\n"
            "Next: both captains press **👥 Register 3v3 Squad** in the "
            "Challenge Center.",
            ephemeral=True,
        )

    @top25.command(name="accept", description="Accept a pending challenge.")
    async def accept(self, interaction: discord.Interaction, challenge_id: int):
        await self.accept_challenge(interaction, challenge_id)

    async def propose_time(self, interaction: discord.Interaction, challenge_id: int, when: str):
        await interaction.response.send_message(
            "Use the Challenge Center’s **🕒 Offer / Choose Times** button. "
            "It collects the required three choices across two dates and "
            "prevents incomplete scheduling.",
            ephemeral=True,
        )

    async def confirm_time(self, interaction: discord.Interaction, challenge_id: int):
        await interaction.response.send_message(
            "Use the Challenge Center’s **🕒 Offer / Choose Times** button "
            "and select one of the Defender’s three options.",
            ephemeral=True,
        )

    @top25.command(name="check-in", description="Check in for your active ladder match.")
    async def check_in(self, interaction: discord.Interaction, challenge_id: int):
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.scheduled_at FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (challenge_id,),
        )
        member = await self.bot.db.fetchone(
            """SELECT side,squad_role FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (challenge_id, interaction.user.id),
        )
        if not row or not member:
            await interaction.response.send_message(
                "You are not on the locked roster for that challenge.",
                ephemeral=True,
            )
            return
        security_error = await self.validate_ladder_squad_security(
            interaction.guild, challenge_id
        )
        if security_error:
            await interaction.response.send_message(
                f"Check-in blocked by squad security: {security_error}",
                ephemeral=True,
            )
            return
        if row["status"] not in ("scheduled", "live"):
            await interaction.response.send_message(
                "Check-in is available only after the match time is confirmed.",
                ephemeral=True,
            )
            return
        try:
            scheduled = datetime.fromisoformat(row["scheduled_at"])
        except (TypeError, ValueError):
            await interaction.response.send_message(
                "The scheduled time is invalid. Ask staff to reopen scheduling.",
                ephemeral=True,
            )
            return
        now = datetime.now(timezone.utc)
        opens = scheduled.astimezone(timezone.utc) - timedelta(minutes=30)
        grace_ends = scheduled.astimezone(timezone.utc) + timedelta(minutes=10)
        if now < opens:
            await interaction.response.send_message(
                f"Check-in opens <t:{int(opens.timestamp())}:R> at "
                f"<t:{int(opens.timestamp())}:F>.",
                ephemeral=True,
            )
            return
        if now > grace_ends:
            await interaction.response.send_message(
                "The 10-minute grace period has ended. Staff must review the "
                "attendance state.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """INSERT INTO ladder_challenge_checkins(
                   challenge_id,user_id,checked_in_at)
               VALUES(?,?,?)
               ON CONFLICT(challenge_id,user_id) DO UPDATE SET
                   checked_in_at=excluded.checked_in_at""",
            (challenge_id, interaction.user.id, utc_now()),
        )
        if interaction.user.id in (row["challenger_id"], row["defender_id"]):
            column = (
                "challenger_checked_in_at"
                if interaction.user.id == row["challenger_id"]
                else "defender_checked_in_at"
            )
            await self.bot.db.execute(
                f"""UPDATE ladder_challenge_details SET {column}=?
                    WHERE challenge_id=?""",
                (utc_now(), challenge_id),
            )
        readiness_rows = await self.bot.db.fetchall(
            """SELECT r.side,COUNT(ci.user_id) ready
               FROM ladder_challenge_roster_members r
               LEFT JOIN ladder_challenge_checkins ci
                 ON ci.challenge_id=r.challenge_id AND ci.user_id=r.user_id
               WHERE r.challenge_id=? AND r.active=1
                 AND r.squad_role IN ('captain','starter')
               GROUP BY r.side""",
            (challenge_id,),
        )
        ready = {item["side"]: item["ready"] for item in readiness_rows}
        both = ready.get("challenger", 0) == 3 and ready.get("defender", 0) == 3
        if both and row["status"] == "scheduled":
            await self.bot.db.execute(
                "UPDATE challenges SET status='live' WHERE id=?",
                (challenge_id,),
            )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "🏟️ 3v3 Player Checked In",
            (
                f"**Player:** {interaction.user.mention}\n"
                f"**Challenger squad:** {ready.get('challenger', 0)}/3\n"
                f"**Defender squad:** {ready.get('defender', 0)}/3"
            ),
            discord.Color.green() if both else discord.Color.orange(),
        )
        await interaction.response.send_message(
            "✅ You are checked in. "
            + (
                "All six starters are ready—the Best-of-3 is live!"
                if both
                else (
                    f"Challenger {ready.get('challenger', 0)}/3 • "
                    f"Defender {ready.get('defender', 0)}/3"
                )
            ),
            ephemeral=True,
        )

    async def show_ladder_submission_instructions(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        await interaction.response.send_message(
            "📸 **Submit the ladder screenshots in "
            f"{channel_mention('submit_results')}**\n\n"
            "Start the message with this exact format:\n"
            f"`Challenge #{challenge_id} — 2-1`\n\n"
            "The score is always **Challenger–Defender**. Attach two images for "
            "a 2–0/0–2, or three images for a 2–1/1–2. The bot routes it to the "
            "ladder review queue and will never create tournament stats from it.",
            ephemeral=True,
        )

    async def _archive_ladder_package(
        self, guild_id: int, challenge_id: int, reviewer_id: int
    ) -> int:
        package = await self.bot.db.fetchone(
            """SELECT * FROM ladder_evidence_packages
               WHERE challenge_id=? AND active=1 AND status='pending'""",
            (challenge_id,),
        )
        if not package:
            raise ValueError("No active evidence package is awaiting review.")
        items = await self.bot.db.fetchall(
            "SELECT * FROM ladder_evidence_items WHERE package_id=? ORDER BY game_number",
            (package["id"],),
        )
        if len(items) != package["challenger_score"] + package["defender_score"]:
            raise ValueError("The evidence package is incomplete.")
        if all(
            item["archive_hash"] == item["content_hash"] and item["archive_url"]
            for item in items
        ):
            return int(package["id"])
        configured = await self.bot.db.get_setting(guild_id, "match_log_channel_id")
        archive_id = int(configured) if configured else FALLBACK_EVIDENCE_ARCHIVE_CHANNEL_ID
        archive = self.bot.get_channel(archive_id)
        if archive is None:
            try:
                archive = await self.bot.fetch_channel(archive_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                archive = None
        if not isinstance(archive, discord.abc.Messageable):
            raise ValueError("The private Evidence Archive is unavailable.")
        timeout = aiohttp.ClientTimeout(total=30)
        payloads: list[bytes] = []
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for item in items:
                try:
                    async with session.get(item["source_url"]) as response:
                        payload = await response.read() if response.status == 200 else b""
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    payload = b""
                if hashlib.sha256(payload).hexdigest() != item["content_hash"]:
                    raise ValueError(
                        f"Game {item['game_number']} could not be verified."
                    )
                payloads.append(payload)
        embed = discord.Embed(
            title=f"⚔️ Challenge #{challenge_id} — Evidence Archive",
            description=(
                f"Score: **{package['challenger_score']}–"
                f"{package['defender_score']}** · Revision **{package['revision']}**\n"
                f"Submitted by <@{package['submitted_by']}> · "
                f"Approved by <@{reviewer_id}>"
            ),
            color=discord.Color.gold(),
        )
        archived = await archive.send(
            embed=embed,
            files=[
                discord.File(
                    io.BytesIO(payload),
                    filename=f"challenge-{challenge_id}-game-{item['game_number']}.png",
                )
                for payload, item in zip(payloads, items)
            ],
        )
        if len(archived.attachments) != len(items):
            raise ValueError("The archive upload could not be verified.")
        hashes: list[str] = []
        for expected, attachment in zip(items, archived.attachments):
            copied = await attachment.read(use_cached=True)
            digest = hashlib.sha256(copied).hexdigest()
            if digest != expected["content_hash"]:
                raise ValueError("An archived file does not match its source.")
            hashes.append(digest)
        now = utc_now()
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                for item, attachment, digest in zip(
                    items, archived.attachments, hashes
                ):
                    await db.execute(
                        """UPDATE ladder_evidence_items SET archive_channel_id=?,
                           archive_message_id=?,archive_url=?,archive_hash=?,
                           archived_at=? WHERE id=?""",
                        (archive.id, archived.id, attachment.url, digest, now, item["id"]),
                    )
                    await db.execute(
                        """UPDATE competition_evidence SET state='ARCHIVED',
                           archive_channel_id=?,archive_message_id=?,archived_at=?,
                           updated_at=?,attachment_url=?,quarantine_reasons='[]'
                           WHERE id=?""",
                        (
                            archive.id, archived.id, now, now, attachment.url,
                            item["competition_evidence_id"],
                        ),
                    )
                await db.execute(
                    """INSERT OR IGNORE INTO ladder_evidence_events(
                       guild_id,challenge_id,package_id,event_type,actor_id,
                       details,request_key,created_at)
                       VALUES(?,?,?,'archived',?,'{}',?,?)""",
                    (
                        guild_id, challenge_id, package["id"], reviewer_id,
                        f"ladder-archive:{package['id']}", now,
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        return int(package["id"])

    async def review_ladder_evidence(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        action: str,
        *,
        reason: str = "",
        scores: tuple[int, int] | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        package = await self.bot.db.fetchone(
            """SELECT * FROM ladder_evidence_packages
               WHERE challenge_id=? AND active=1 AND status='pending'""",
            (challenge_id,),
        )
        if not package:
            await interaction.followup.send(
                "❌ No active evidence package is awaiting review.", ephemeral=True
            )
            return
        if action == "correct":
            if (
                not scores or scores[0] == scores[1] or max(scores) != 2
                or min(scores) not in (0, 1)
            ):
                await interaction.followup.send("❌ Invalid Best-of-3 score.", ephemeral=True)
                return
            count = await self.bot.db.fetchone(
                "SELECT COUNT(*) total FROM ladder_evidence_items WHERE package_id=?",
                (package["id"],),
            )
            if count["total"] != sum(scores):
                await interaction.followup.send(
                    "❌ Screenshot count does not match that score. Use Reject & "
                    "Resubmit instead.", ephemeral=True
                )
                return
            now = utc_now()
            await self.bot.db.execute(
                """UPDATE ladder_evidence_packages SET challenger_score=?,
                   defender_score=?,updated_at=? WHERE id=?""",
                (scores[0], scores[1], now, package["id"]),
            )
            await self.bot.db.execute(
                """UPDATE ladder_challenge_details SET challenger_score=?,
                   defender_score=?,review_note=? WHERE challenge_id=?""",
                (scores[0], scores[1], reason[:500], challenge_id),
            )
            await self.bot.db.execute(
                """INSERT INTO ladder_evidence_events(
                   guild_id,challenge_id,package_id,event_type,actor_id,
                   details,request_key,created_at)
                   VALUES(?,?,?,'score_corrected',?,?,?,?)""",
                (
                    interaction.guild_id, challenge_id, package["id"],
                    interaction.user.id,
                    json.dumps({"score": f"{scores[0]}-{scores[1]}", "reason": reason}),
                    f"ladder-correct:{package['id']}:{now}", now,
                ),
            )
            await interaction.followup.send(
                f"✅ Corrected to **{scores[0]}–{scores[1]}**.", ephemeral=True
            )
            return
        if action == "approve":
            try:
                package_id = await self._archive_ladder_package(
                    interaction.guild_id, challenge_id, interaction.user.id
                )
                row, movement, climbed = await self.bot.db.apply_ladder_result(
                    challenge_id=challenge_id,
                    reviewer_id=interaction.user.id,
                    review_note=reason,
                )
            except (ValueError, discord.HTTPException) as exc:
                await interaction.followup.send(
                    f"❌ Approval blocked: {exc}", ephemeral=True
                )
                return
            outcome = (
                "Challenger won; rankings shifted."
                if row["challenger_score"] > row["defender_score"]
                else "Defender won; rankings remain unchanged."
            )
            await self.record_challenge_outcome(
                row, row["challenger_score"], row["defender_score"], climbed
            )
            await self.refresh_ladder_board(interaction.guild_id)
            await self.post_case_update(
                interaction.guild_id,
                challenge_id,
                "🏆 Result Approved — Ladder Updated",
                (
                    f"**Approved by:** {interaction.user.mention}\n"
                    f"**Evidence package:** P{package_id}\n"
                    f"**Final score:** {row['challenger_score']}–"
                    f"{row['defender_score']}\n"
                    f"**Outcome:** {outcome}"
                ),
                discord.Color.gold(),
            )
            await self.post_challenge_recap(row, outcome, movement)
            source = self.bot.get_channel(int(package["source_channel_id"]))
            if source and hasattr(source, "fetch_message"):
                try:
                    original = await source.fetch_message(
                        int(package["source_message_id"])
                    )
                    await original.delete()
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    pass
            await self.bot.db.audit(
                interaction.guild_id,
                interaction.user.id,
                "top25.evidence_approved",
                f"challenge={challenge_id};package={package_id}",
            )
            await interaction.followup.send(
                f"✅ Challenge **#{challenge_id}** approved from package "
                f"**P{package_id}**.", ephemeral=True
            )
            return
        now = utc_now()
        rejected = action == "reject"
        package_status = "rejected" if rejected else "void"
        evidence_state = "REJECTED" if rejected else "VOID"
        challenge_status = "live" if rejected else "void"
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """UPDATE ladder_evidence_packages SET status=?,active=0,
                       rejection_reason=?,reviewed_by=?,reviewed_at=?,updated_at=?
                       WHERE id=?""",
                    (
                        package_status, reason[:500], interaction.user.id,
                        now, now, package["id"],
                    ),
                )
                await db.execute(
                    """UPDATE competition_evidence SET state=?,updated_at=?
                       WHERE id IN (SELECT competition_evidence_id
                       FROM ladder_evidence_items WHERE package_id=?)""",
                    (evidence_state, now, package["id"]),
                )
                await db.execute(
                    "UPDATE challenges SET status=?,completed_at=? WHERE id=?",
                    (challenge_status, None if rejected else now, challenge_id),
                )
                await db.execute(
                    """UPDATE ladder_challenge_details SET challenger_score=NULL,
                       defender_score=NULL,result_reported_by=NULL,evidence_url=NULL,
                       review_note=?,reviewed_by=?,reviewed_at=? WHERE challenge_id=?""",
                    (reason[:500], interaction.user.id, now, challenge_id),
                )
                await db.execute(
                    """INSERT INTO ladder_evidence_events(
                       guild_id,challenge_id,package_id,event_type,actor_id,
                       details,request_key,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        interaction.guild_id, challenge_id, package["id"],
                        package_status, interaction.user.id,
                        json.dumps({"reason": reason}),
                        f"ladder-{package_status}:{package['id']}:{now}", now,
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "❌ Evidence Rejected — Resubmission Open"
            if rejected else "🚫 Challenge Voided",
            f"**Staff:** {interaction.user.mention}\n**Reason:** {reason}",
            discord.Color.red(),
        )
        await interaction.followup.send(
            f"✅ Challenge **#{challenge_id}** "
            + ("reopened for corrected evidence." if rejected else "voided."),
            ephemeral=True,
        )

    @top25.command(name="report", description="Submit a best-of-3 result for staff approval.")
    async def report(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ):
        await self.show_ladder_submission_instructions(
            interaction, challenge_id
        )

    async def record_challenge_outcome(
        self,
        row,
        challenger_score: int,
        defender_score: int,
        ranks_climbed: int,
    ) -> None:
        already = await self.bot.db.fetchone(
            "SELECT challenge_id FROM challenge_stats_applied WHERE challenge_id=?",
            (row["id"],),
        )
        if already:
            return
        challenger_won = challenger_score > defender_score
        updates = (
            (
                row["challenger_id"], int(challenger_won), int(not challenger_won),
                challenger_score, defender_score, 1, 0, int(challenger_won), 0,
                ranks_climbed if challenger_won else 0,
            ),
            (
                row["defender_id"], int(not challenger_won), int(challenger_won),
                defender_score, challenger_score, 0, 1, 0, int(not challenger_won), 0,
            ),
        )
        for (
            user_id, wins, losses, games_won, games_lost, issued, defenses,
            successful_challenges, successful_defenses, climbed,
        ) in updates:
            await self.bot.db.execute(
                """INSERT INTO challenge_player_stats(
                   guild_id,user_id,matches,wins,losses,games_won,games_lost,
                   challenges_issued,defenses,successful_challenges,successful_defenses,
                   current_streak,best_streak,ranks_climbed,updated_at)
                   VALUES(?,?,1,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(guild_id,user_id) DO UPDATE SET
                   matches=matches+1,wins=wins+excluded.wins,losses=losses+excluded.losses,
                   games_won=games_won+excluded.games_won,games_lost=games_lost+excluded.games_lost,
                   challenges_issued=challenges_issued+excluded.challenges_issued,
                   defenses=defenses+excluded.defenses,
                   successful_challenges=successful_challenges+excluded.successful_challenges,
                   successful_defenses=successful_defenses+excluded.successful_defenses,
                   current_streak=CASE WHEN excluded.wins=1 THEN current_streak+1 ELSE 0 END,
                   best_streak=MAX(best_streak,CASE WHEN excluded.wins=1 THEN current_streak+1 ELSE best_streak END),
                   ranks_climbed=ranks_climbed+excluded.ranks_climbed,
                   updated_at=excluded.updated_at""",
                (
                    row["guild_id"], user_id, wins, losses, games_won, games_lost,
                    issued, defenses, successful_challenges, successful_defenses,
                    wins, wins, climbed, utc_now(),
                ),
            )
        await self.bot.db.execute(
            "INSERT INTO challenge_stats_applied(challenge_id,applied_at) VALUES(?,?)",
            (row["id"], utc_now()),
        )

    async def refresh_ladder_board(self, guild_id: int) -> None:
        guild = self.bot.get_guild(guild_id)
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (guild_id,)
        )
        if not guild or not settings:
            return
        content_library = self.bot.get_cog("ContentLibraryCog")
        if content_library:
            actor_id = self.bot.user.id if self.bot.user else guild.owner_id
            thread = await content_library.refresh_rankings_forum(
                guild,
                actor_id,
            )
            if thread:
                setting = (
                    f"content_library_v2_{channel_id('rankings_library')}"
                    "_live_top25_message"
                )
                stored_message_id = await self.bot.db.get_setting(
                    guild.id,
                    setting,
                )
                await self.bot.db.execute(
                    """UPDATE ladder_settings
                       SET leaderboard_channel_id=?,leaderboard_message_id=?,
                           updated_at=?
                       WHERE guild_id=?""",
                    (
                        thread.id,
                        (
                            int(stored_message_id)
                            if stored_message_id
                            and str(stored_message_id).isdigit()
                            else None
                        ),
                        utc_now(),
                        guild.id,
                    ),
                )
            return
        latest = await self.bot.db.fetchone(
            "SELECT tournament_id FROM placement_rankings "
            "ORDER BY generated_at DESC,tournament_id DESC LIMIT 1"
        )
        if not latest:
            return
        rows = await self.bot.db.fetchall(
            """SELECT p.rank_number,p.user_id,p.display_name,
               COALESCE(s.matches,0) matches,COALESCE(s.wins,0) wins,
               COALESCE(s.losses,0) losses,COALESCE(s.current_streak,0) streak,
               COALESCE(s.ranks_climbed,0) climbed
               FROM placement_rankings p LEFT JOIN challenge_player_stats s
               ON s.guild_id=? AND s.user_id=p.user_id
               WHERE p.tournament_id=? AND p.rank_number IS NOT NULL
               ORDER BY p.rank_number""",
            (guild_id, latest["tournament_id"]),
        )
        lines = []
        for row in rows:
            player = f"<@{row['user_id']}>" if row["user_id"] else row["display_name"]
            rate = round((row["wins"] / row["matches"]) * 100) if row["matches"] else 0
            rank_number = int(row["rank_number"])
            medal = {
                1: "🥇",
                2: "🥈",
                3: "🥉",
            }.get(rank_number, "🏅")
            lines.append(
                f"{medal} **#{rank_number:02d} — {player}**\n"
                f"> ⚔️ Record **{row['wins']}–{row['losses']}**  ·  "
                f"📊 Win rate **{rate}%**  ·  "
                f"🔥 Streak **{row['streak']}**  ·  "
                f"📈 Climbed **{row['climbed']}**"
            )
        embed = discord.Embed(
            title="🏆 GLOBO SPORTS — LIVE TOP 25",
            description=(
                "**Official ranks with Challenge Ladder performance**\n"
                "Placement Tournament statistics are tracked separately."
            ),
            color=discord.Color.gold(),
            timestamp=datetime.now(timezone.utc),
        )
        if lines:
            for start in range(0, len(lines), 5):
                end = min(start + 5, len(lines))
                embed.add_field(
                    name=f"🏆 RANKS #{start + 1:02d}–#{end:02d}",
                    value="\n\n".join(lines[start:end]),
                    inline=False,
                )
        else:
            embed.add_field(
                name="Rankings",
                value="Rankings have not been published.",
                inline=False,
            )
        embed.add_field(
            name="📖 How to read this board",
            value=(
                "⚔️ **Record** — approved ladder challenges won and lost\n"
                "📊 **Win rate** — challenge win percentage\n"
                "🔥 **Streak** — consecutive challenge wins\n"
                "📈 **Climbed** — total ladder positions gained\n\n"
                "*A 0–0 record is normal until that player completes a ladder challenge.*"
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Automatically updates after staff approval"
        )
        destination_id = settings["leaderboard_channel_id"] or DEFAULT_RANKINGS_CHANNEL_ID
        destination = guild.get_channel(destination_id)
        if destination is None:
            try:
                destination = await guild.fetch_channel(destination_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        if not hasattr(destination, "send") or not hasattr(destination, "fetch_message"):
            return
        message = None
        if settings["leaderboard_message_id"]:
            try:
                message = await destination.fetch_message(settings["leaderboard_message_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        if message:
            await message.edit(embed=embed)
        else:
            message = await destination.send(embed=embed)
            await self.bot.db.execute(
                """UPDATE ladder_settings SET leaderboard_channel_id=?,
                   leaderboard_message_id=?,updated_at=? WHERE guild_id=?""",
                (destination_id, message.id, utc_now(), guild_id),
            )

    async def _apply_challenger_win(self, row) -> tuple[str, int]:
        challenger = await self.latest_rank(row["challenger_id"])
        defender = await self.latest_rank(row["defender_id"])
        if not defender:
            raise RuntimeError("Defender ranking is missing.")
        tournament_id = defender["tournament_id"]
        target_rank = row["defender_rank"]
        current_rank = challenger["rank_number"] if challenger and challenger["rank_number"] else 26
        await self.bot.db.execute(
            """UPDATE placement_rankings SET rank_number=rank_number+1
               WHERE tournament_id=? AND rank_number>=? AND rank_number<?""",
            (tournament_id, target_rank, current_rank),
        )
        if challenger:
            await self.bot.db.execute(
                """UPDATE placement_rankings SET rank_number=?
                   WHERE tournament_id=? AND user_id=?""",
                (target_rank, challenger["tournament_id"], row["challenger_id"]),
            )
        else:
            raise RuntimeError("Challenger placement record is missing.")
        await self.bot.db.execute(
            "UPDATE placement_rankings SET rank_number=NULL "
            "WHERE tournament_id=? AND rank_number>25",
            (tournament_id,),
        )
        previous = "Unranked" if current_rank == 26 else f"#{current_rank}"
        summary = (
            f"<@{row['challenger_id']}> moved from **{previous}** to **#{target_rank}**.\n"
            f"Players previously ranked **#{target_rank}–#{current_rank - 1}** shifted down one place."
        )
        return summary, current_rank - target_rank

    @top25.command(name="approve", description="Approve a submitted result and update the ladder.")
    @serialized("_result_lock")
    async def approve(self, interaction: discord.Interaction, challenge_id: int, note: str = ""):
        if not await require_staff(interaction):
            return
        security_error = await self.validate_ladder_squad_security(
            interaction.guild, challenge_id
        )
        if security_error:
            await interaction.response.send_message(
                f"Approval blocked by squad security: {security_error}",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self._archive_ladder_package(
                interaction.guild_id, challenge_id, interaction.user.id
            )
            row, rank_movement, climbed = await self.bot.db.apply_ladder_result(
                challenge_id=challenge_id,
                reviewer_id=interaction.user.id,
                review_note=note,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"Approval blocked: {exc}", ephemeral=True
            )
            return
        if row["challenger_score"] > row["defender_score"]:
            outcome = "Challenger won; rankings shifted."
        else:
            outcome = "Defender won; rankings remain unchanged."
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "top25.approve", str(challenge_id))
        await self.record_challenge_outcome(
            row, row["challenger_score"], row["defender_score"], climbed
        )
        await self.refresh_ladder_board(interaction.guild_id)
        await self.post_case_update(
            interaction.guild_id, challenge_id, "🏆 Result Approved — Ladder Updated",
            (
                f"**Approved by:** {interaction.user.mention}\n"
                f"**Final score:** {row['challenger_score']}-{row['defender_score']}\n"
                f"**Outcome:** {outcome}\n"
                f"**Staff note:** {note or 'No additional note'}"
            ),
            discord.Color.gold(),
            row["evidence_url"],
        )
        await self.post_challenge_recap(row, outcome, rank_movement)
        await interaction.followup.send(
            f"🏆 Challenge **#{challenge_id}** approved. {outcome}",
            ephemeral=True,
        )

    @top25.command(name="void", description="Void a challenge without changing ranks.")
    async def void_challenge(self, interaction: discord.Interaction, challenge_id: int, reason: str):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone(
            "SELECT status FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, interaction.guild_id),
        )
        if not row:
            await interaction.response.send_message(
                "That challenge was not found in this server.",
                ephemeral=True,
            )
            return
        if row["status"] == "completed":
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                await self.bot.db.reverse_ladder_result(
                    challenge_id=challenge_id,
                    reviewer_id=interaction.user.id,
                    reason=reason,
                )
            except ValueError as exc:
                await interaction.followup.send(
                    f"Reversal blocked: {exc}",
                    ephemeral=True,
                )
                return
            await self.refresh_ladder_board(interaction.guild_id)
            await self.post_case_update(
                interaction.guild_id,
                challenge_id,
                "↩️ Approved Ladder Result Reversed",
                (
                    f"**Staff:** {interaction.user.mention}\n"
                    f"**Reason:** {reason}\n"
                    "Official ranks and challenge statistics were restored from "
                    "the verified pre-approval snapshot. Evidence and audit history "
                    "were preserved."
                ),
                discord.Color.orange(),
            )
            await interaction.followup.send(
                f"↩️ Challenge **#{challenge_id}** was safely reversed and voided.",
                ephemeral=True,
            )
            return
        if row["status"] not in ACTIVE_STATUSES:
            await interaction.response.send_message(
                f"That challenge is already **{row['status']}**.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "UPDATE challenges SET status='void',completed_at=? WHERE id=?",
            (utc_now(), challenge_id),
        )
        await self.bot.db.execute(
            "UPDATE ladder_challenge_details SET review_note=?,reviewed_by=?,reviewed_at=? WHERE challenge_id=?",
            (reason[:500], interaction.user.id, utc_now(), challenge_id),
        )
        await self.post_case_update(
            interaction.guild_id, challenge_id, "🚫 Challenge Voided",
            f"**Staff:** {interaction.user.mention}\n**Reason:** {reason}",
            discord.Color.red(),
        )
        await interaction.response.send_message(f"🚫 Challenge **#{challenge_id}** voided.", ephemeral=True)

    @top25.command(name="forfeit", description="Record a ranked-player no-show and award the challenger.")
    async def forfeit(self, interaction: discord.Interaction, challenge_id: int, reason: str):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        if not row or row["status"] not in ACTIVE_STATUSES:
            await interaction.response.send_message("That challenge is not active.", ephemeral=True)
            return
        rank_movement, climbed = await self._apply_challenger_win(row)
        await self.bot.db.execute(
            "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
            (utc_now(), challenge_id),
        )
        await self.bot.db.execute(
            "UPDATE ladder_challenge_details SET review_note=?,reviewed_by=?,reviewed_at=? WHERE challenge_id=?",
            (f"Defender forfeit: {reason}"[:500], interaction.user.id, utc_now(), challenge_id),
        )
        await self.post_case_update(
            interaction.guild_id, challenge_id, "📉 Defender No-Show — Rank Awarded",
            (
                f"**Challenger:** <@{row['challenger_id']}>\n"
                f"**Defender:** <@{row['defender_id']}>\n"
                f"**Staff:** {interaction.user.mention}\n**Reason:** {reason}"
            ),
            discord.Color.red(),
        )
        recap_row = dict(row)
        recap_row["guild_id"] = interaction.guild_id
        details = await self.bot.db.fetchone(
            "SELECT * FROM ladder_challenge_details WHERE challenge_id=?", (challenge_id,)
        )
        if details["challenger_score"] is None:
            await self.bot.db.execute(
                "UPDATE ladder_challenge_details SET challenger_score=2,defender_score=0 WHERE challenge_id=?",
                (challenge_id,),
            )
        await self.record_challenge_outcome(row, 2, 0, climbed)
        await self.refresh_ladder_board(interaction.guild_id)
        await self.post_challenge_recap(
            recap_row,
            "The defender failed to appear. The challenger was awarded the match by staff ruling.",
            rank_movement,
        )
        await interaction.response.send_message(
            f"📉 Defender forfeit recorded. Challenge **#{challenge_id}** awarded to the challenger."
        )

    async def complete(self, interaction: discord.Interaction, challenge_id: int, winner: discord.Member):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        if not row or row["status"] not in ACTIVE_STATUSES:
            await interaction.response.send_message("Challenge not active.", ephemeral=True)
            return
        if winner.id == row["challenger_id"]:
            _, climbed = await self._apply_challenger_win(row)
            challenger_score, defender_score = 2, 0
        else:
            climbed = 0
            challenger_score, defender_score = 0, 2
        await self.bot.db.execute(
            "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
            (utc_now(), challenge_id),
        )
        await self.record_challenge_outcome(
            row, challenger_score, defender_score, climbed
        )
        await self.refresh_ladder_board(interaction.guild_id)
        await interaction.response.send_message("🏆 Challenge completed.", ephemeral=True)

    @top25.command(name="record-player-stats", description="Record approved challenge-only player performance.")
    async def record_player_stats(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        member: discord.Member,
        goals: app_commands.Range[int, 0, 99] = 0,
        assists: app_commands.Range[int, 0, 99] = 0,
        interceptions: app_commands.Range[int, 0, 999] = 0,
        saves: app_commands.Range[int, 0, 999] = 0,
        mvps: app_commands.Range[int, 0, 9] = 0,
    ):
        if not await require_staff(interaction):
            return
        challenge = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=? AND guild_id=? AND status='completed'",
            (challenge_id, interaction.guild_id),
        )
        participant = await self.bot.db.fetchone(
            """SELECT 1 FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (challenge_id, member.id),
        )
        if not challenge or not participant:
            await interaction.response.send_message(
                "Completed challenge or participating player not found.", ephemeral=True
            )
            return
        previous = await self.bot.db.fetchone(
            "SELECT * FROM challenge_player_performance WHERE challenge_id=? AND user_id=?",
            (challenge_id, member.id),
        )
        old = {
            key: previous[key] if previous else 0
            for key in ("goals", "assists", "interceptions", "saves", "mvps")
        }
        values = {
            "goals": goals,
            "assists": assists,
            "interceptions": interceptions,
            "saves": saves,
            "mvps": mvps,
        }
        await self.bot.db.execute(
            """INSERT INTO challenge_player_performance(
               challenge_id,guild_id,user_id,goals,assists,interceptions,saves,mvps,
               approved_by,approved_at) VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(challenge_id,user_id) DO UPDATE SET
               goals=excluded.goals,assists=excluded.assists,
               interceptions=excluded.interceptions,saves=excluded.saves,
               mvps=excluded.mvps,approved_by=excluded.approved_by,
               approved_at=excluded.approved_at""",
            (
                challenge_id, interaction.guild_id, member.id, goals, assists,
                interceptions, saves, mvps, interaction.user.id, utc_now(),
            ),
        )
        await self.bot.db.execute(
            """UPDATE challenge_player_stats SET goals=goals+?,assists=assists+?,
               interceptions=interceptions+?,saves=saves+?,mvps=mvps+?,updated_at=?
               WHERE guild_id=? AND user_id=?""",
            (
                values["goals"] - old["goals"], values["assists"] - old["assists"],
                values["interceptions"] - old["interceptions"],
                values["saves"] - old["saves"], values["mvps"] - old["mvps"],
                utc_now(), interaction.guild_id, member.id,
            ),
        )
        await self.refresh_ladder_board(interaction.guild_id)
        await self.post_case_update(
            interaction.guild_id, challenge_id, "📊 Challenge Player Stats Approved",
            (
                f"**Player:** {member.mention}\n⚽ Goals: **{goals}** • 🎯 Assists: **{assists}**\n"
                f"🛡️ Interceptions: **{interceptions}** • 🧤 Saves: **{saves}** • ⭐ MVPs: **{mvps}**"
            ),
            discord.Color.blurple(),
        )
        await interaction.response.send_message(
            "✅ Challenge-only player statistics updated.", ephemeral=True
        )

    @top25.command(name="player-stats", description="Show a player's challenge-only ladder statistics.")
    async def player_stats(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ):
        member = member or interaction.user
        await self.show_player_stats(interaction, member, ephemeral=False)

    async def show_player_stats(
        self,
        interaction: discord.Interaction,
        member: discord.Member | discord.User,
        *,
        ephemeral: bool,
    ) -> None:
        stats = await self.bot.db.fetchone(
            "SELECT * FROM challenge_player_stats WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, member.id),
        )
        profile = await self.bot.db.fetchone(
            """SELECT player_card_url,card_message_url FROM player_profiles
               WHERE guild_id=? AND user_id=?""",
            (interaction.guild_id, member.id),
        )
        rank = await self.latest_rank(member.id)
        value = lambda key: stats[key] if stats else 0
        rate = (
            round((value("wins") / value("matches")) * 100)
            if value("matches")
            else 0
        )
        embed = discord.Embed(
            title=f"⚔️ {member.display_name} — Challenge Ladder Stats",
            description=(
                "Your live competitive ladder identity. Statistics update "
                "only after staff approves a challenge result."
            ),
            color=discord.Color.gold(),
        )
        card_image = profile["player_card_url"] if profile else None
        embed.set_thumbnail(url=card_image or member.display_avatar.url)
        embed.add_field(
            name="🏆 Rank",
            value=rank_badge(rank["rank_number"] if rank else None),
        )
        embed.add_field(
            name="📊 Record",
            value=f"{value('wins')}-{value('losses')} ({rate}%)",
        )
        embed.add_field(
            name="🔥 Streak",
            value=f"{value('current_streak')} • Best {value('best_streak')}",
        )
        embed.add_field(
            name="🎮 Games",
            value=f"{value('games_won')} won • {value('games_lost')} lost",
        )
        embed.add_field(name="📈 Ranks Climbed", value=str(value("ranks_climbed")))
        embed.add_field(
            name="⚔️ Challenge Results",
            value=(
                f"{value('successful_challenges')}/{value('challenges_issued')} challenges won\n"
                f"{value('successful_defenses')}/{value('defenses')} defenses won"
            ),
        )
        embed.add_field(
            name="📋 Approved Performance",
            value=(
                f"⚽ {value('goals')} goals • 🎯 {value('assists')} assists\n"
                f"🛡️ {value('interceptions')} interceptions • "
                f"🧤 {value('saves')} saves • ⭐ {value('mvps')} MVPs"
            ),
            inline=False,
        )
        if not stats:
            embed.add_field(
                name="🌱 Ladder Debut",
                value="No approved ladder match yet—your card is ready for your first challenge.",
                inline=False,
            )
        if profile and profile["card_message_url"]:
            embed.add_field(
                name="🔗 Official Player Card",
                value=f"[Open published card]({profile['card_message_url']})",
                inline=False,
            )
        embed.set_footer(
            text="Challenge Ladder only • Placement Tournament stats are separate"
        )
        await interaction.response.send_message(
            embed=embed,
            ephemeral=ephemeral,
            delete_after=None if ephemeral else 120,
        )

    async def show_my_challenges(self, interaction: discord.Interaction) -> None:
        rows = await self.bot.db.fetchall(
            """SELECT c.*,d.deadline_at,d.proposed_times,d.scheduled_at,
               d.challenger_checked_in_at,d.defender_checked_in_at,
               r.side roster_side,r.squad_role
               FROM challenges c
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               LEFT JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
               WHERE c.guild_id=? AND (
                   c.challenger_id=? OR c.defender_id=? OR r.user_id=?
               )
               ORDER BY c.id DESC LIMIT 10""",
            (
                interaction.user.id,
                interaction.guild_id,
                interaction.user.id,
                interaction.user.id,
                interaction.user.id,
            ),
        )
        if not rows:
            await interaction.response.send_message("You have no ladder challenges yet.", ephemeral=True)
            return
        lines = []
        for row in rows:
            if interaction.user.id == row["challenger_id"]:
                opponent = row["defender_id"]
            elif interaction.user.id == row["defender_id"]:
                opponent = row["challenger_id"]
            else:
                opponent = (
                    row["defender_id"]
                    if row["roster_side"] == "challenger"
                    else row["challenger_id"]
                )
            if interaction.user.id == row["challenger_id"]:
                role = "Challenger Captain"
            elif interaction.user.id == row["defender_id"]:
                role = "Defender Captain"
            else:
                role = (row["squad_role"] or "player").replace("_", " ").title()
            deadline = ""
            if row["deadline_at"]:
                deadline_dt = datetime.fromisoformat(row["deadline_at"])
                deadline = f" • due <t:{int(deadline_dt.timestamp())}:R>"
            lines.append(
                f"**#{row['id']}** • {row['status'].replace('_', ' ').title()} "
                f"• **{role}** • <@{opponent}>{deadline}"
            )
        await interaction.response.send_message(
            embed=discord.Embed(
                title="🪪 My Ladder Challenges",
                description="\n".join(lines),
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    def center_embed(self, open_now: bool, state: str) -> discord.Embed:
        color = discord.Color.green() if open_now else discord.Color.dark_grey()
        embed = discord.Embed(
            title="⚔️ GLOBO SPORTS — OFFICIAL LADDER CHALLENGE CENTER",
            description=(
                f"## {'🟢 CHALLENGES OPEN' if open_now else '🔒 CHALLENGES CLOSED'}\n"
                f"**{state}**\n\n"
                "Everything needed to run a challenge is available through the "
                "buttons below.\n\n"
                f"📘 **Rules:** {channel_mention('competition_rules')}\n"
                "Read the official rules before issuing or accepting a challenge."
            ),
            color=color,
        )
        embed.add_field(
            name="🎮 Player Controls",
            value=(
                "⚔️ **Challenge a Player** — eligible opponents only\n"
                "🪪 **My Challenges** — current challenge status\n"
                "✅ **Accept Challenge** — defender response\n"
                "👥 **Register 3v3 Squad** — captain, starters, substitute"
            ),
            inline=False,
        )
        embed.add_field(
            name="🗓️ Match Operations",
            value=(
                "🕒 **Offer / Choose Times** — propose and confirm kickoff\n"
                "📅 **Mark Availability** — private player availability\n"
                "🌡️ **View Overlap** — find the best 6/6 time\n"
                "🏟️ **Match Check-In** — opens before kickoff\n"
                "📨 **Report Result** — screenshot instructions"
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Your Ladder",
            value=(
                "Press **📊 My Ladder Card** below for your private visual "
                "profile, or **🏆 View Official Top 25** for the live rankings."
            ),
            inline=False,
        )
        if CHALLENGE_CENTER_COVER.is_file():
            embed.set_image(url="attachment://ladder-challenge-center.png")
        embed.set_footer(
            text="Globo Sports • Action Center • Staff-approved rank movement"
        )
        return embed

    async def ensure_center(self, guild: discord.Guild, force_new: bool = False):
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (guild.id,)
        )
        channel_id = settings["channel_id"] if settings else DEFAULT_CHALLENGE_CHANNEL_ID
        channel = guild.get_channel(channel_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(channel_id)
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                return None
        if isinstance(channel, discord.ForumChannel):
            await self.ensure_gallery_layout(channel)
        open_now, state = self.window_state(settings["timezone"] if settings else "America/New_York")
        embed = self.center_embed(open_now, state)
        if settings and settings["panel_message_id"] and not force_new:
            try:
                message_channel = channel
                if settings["panel_thread_id"]:
                    message_channel = guild.get_channel(settings["panel_thread_id"])
                    if message_channel is None:
                        message_channel = await guild.fetch_channel(settings["panel_thread_id"])
                message = await message_channel.fetch_message(settings["panel_message_id"])
                await message.edit(embed=embed, view=ChallengeCenterView(self))
                return message
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, AttributeError):
                pass
        if isinstance(channel, discord.ForumChannel):
            create_options = {
                "name": "⚔️ Official Ladder Challenge Center",
                "embed": embed,
                "reason": "Globo Sports ladder challenge center",
            }
            if CHALLENGE_CENTER_COVER.is_file():
                embed.set_image(url="attachment://ladder-challenge-center.png")
                create_options["file"] = discord.File(
                    CHALLENGE_CENTER_COVER,
                    filename="ladder-challenge-center.png",
                    description="Globo Sports Official Ladder Challenge Center, 3v3 Best of 3.",
                )
            created = await channel.create_thread(**create_options)
            thread = created.thread
            message = created.message
            # Add components only after Discord has registered the starter
            # attachment. This preserves the attachment as the Gallery cover.
            await message.edit(view=ChallengeCenterView(self))
            if force_new and settings and settings["panel_thread_id"]:
                old_thread = guild.get_channel(settings["panel_thread_id"])
                if old_thread is None:
                    try:
                        old_thread = await guild.fetch_channel(
                            settings["panel_thread_id"]
                        )
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        old_thread = None
                if isinstance(old_thread, discord.Thread) and old_thread.id != thread.id:
                    try:
                        await old_thread.edit(
                            archived=True,
                            locked=True,
                            reason="Replaced by covered Globo Sports Challenge Center",
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
            if force_new:
                for previous in channel.threads:
                    if (
                        previous.id != thread.id
                        and previous.owner_id == self.bot.user.id
                        and "LADDER CHALLENGE CENTER" in previous.name.upper()
                    ):
                        try:
                            await previous.edit(
                                archived=True,
                                locked=True,
                                reason="Replaced by covered Globo Sports Challenge Center",
                            )
                        except (discord.Forbidden, discord.HTTPException):
                            pass
            try:
                await thread.edit(pinned=True)
            except (discord.Forbidden, discord.HTTPException):
                pass
        elif isinstance(channel, discord.TextChannel):
            message = await channel.send(embed=embed, view=ChallengeCenterView(self))
            thread = None
            try:
                await message.pin(reason="Official ladder challenge center")
            except (discord.Forbidden, discord.HTTPException):
                pass
        else:
            return None
        await self.bot.db.execute(
            """INSERT INTO ladder_settings(guild_id,channel_id,panel_thread_id,panel_message_id,
               timezone,last_window_state,updated_at) VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,
               panel_thread_id=excluded.panel_thread_id,panel_message_id=excluded.panel_message_id,
               updated_at=excluded.updated_at""",
            (
                guild.id, channel.id, thread.id if thread else None, message.id,
                "America/New_York", "open" if open_now else "closed", utc_now(),
            ),
        )
        return message

    @staticmethod
    async def ensure_gallery_layout(channel: discord.ForumChannel) -> bool:
        """Keep the public challenge forum in Discord's image-cover Gallery View."""
        if channel.default_layout is discord.ForumLayoutType.gallery_view:
            return True
        try:
            await channel.edit(
                default_layout=discord.ForumLayoutType.gallery_view,
                reason="Globo Sports challenge covers use Gallery View",
            )
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    @top25.command(name="setup-center", description="Create or refresh the official challenge center.")
    async def setup_center(
        self, interaction: discord.Interaction,
        channel: discord.ForumChannel | discord.TextChannel | None = None,
        staff_channel: discord.ForumChannel | discord.TextChannel | None = None,
        rankings_channel: discord.TextChannel | None = None,
        force_new: bool = False,
    ):
        if not await require_staff(interaction):
            return
        previous_settings = await self.bot.db.fetchone(
            """SELECT channel_id,panel_thread_id,leaderboard_channel_id
               FROM ladder_settings WHERE guild_id=?""",
            (interaction.guild_id,),
        )
        saved_channel_id = (
            int(previous_settings["channel_id"])
            if previous_settings and previous_settings["channel_id"]
            else DEFAULT_CHALLENGE_CHANNEL_ID
        )
        selected = channel or interaction.guild.get_channel(saved_channel_id)
        if selected is None:
            try:
                selected = await interaction.guild.fetch_channel(saved_channel_id)
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                selected = None
        if not isinstance(
            selected,
            (discord.ForumChannel, discord.TextChannel),
        ):
            await interaction.response.send_message(
                (
                    "I could not access the Challenge Center parent forum. "
                    f"Select the forum in the **channel** option, or confirm "
                    f"the bot can view <#{saved_channel_id}>."
                ),
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """INSERT INTO ladder_settings(
               guild_id,channel_id,staff_channel_id,leaderboard_channel_id,timezone,updated_at)
               VALUES(?,?,?,?,'America/New_York',?)
               ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,
               staff_channel_id=excluded.staff_channel_id,
               leaderboard_channel_id=excluded.leaderboard_channel_id,
               panel_message_id=CASE WHEN ? THEN NULL ELSE panel_message_id END,
               panel_thread_id=CASE WHEN ? THEN NULL ELSE panel_thread_id END,
               updated_at=excluded.updated_at""",
            (
                interaction.guild_id,
                selected.id,
                (staff_channel.id if staff_channel else DEFAULT_STAFF_TICKET_CHANNEL_ID),
                (
                    rankings_channel.id
                    if rankings_channel
                    else (
                        int(previous_settings["leaderboard_channel_id"])
                        if previous_settings
                        and previous_settings["leaderboard_channel_id"]
                        else DEFAULT_RANKINGS_CHANNEL_ID
                    )
                ),
                utc_now(),
                int(force_new),
                int(force_new),
            ),
        )
        await interaction.response.defer(ephemeral=True, thinking=True)
        message = await self.ensure_center(interaction.guild, force_new=force_new)
        if (
            message
            and previous_settings
            and previous_settings["panel_thread_id"]
            and int(previous_settings["channel_id"]) != selected.id
        ):
            old_thread = interaction.guild.get_channel(
                int(previous_settings["panel_thread_id"])
            )
            if old_thread is None:
                try:
                    old_thread = await interaction.guild.fetch_channel(
                        int(previous_settings["panel_thread_id"])
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    old_thread = None
            if isinstance(old_thread, discord.Thread):
                try:
                    await old_thread.edit(
                        archived=True,
                        locked=True,
                        reason="Moved to the canonical Challenge Center",
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass
        await self.refresh_ladder_board(interaction.guild_id)
        refreshed_settings = await self.bot.db.fetchone(
            """SELECT leaderboard_channel_id FROM ladder_settings
               WHERE guild_id=?""",
            (interaction.guild_id,),
        )
        live_rankings_id = (
            int(refreshed_settings["leaderboard_channel_id"])
            if refreshed_settings
            and refreshed_settings["leaderboard_channel_id"]
            else DEFAULT_RANKINGS_CHANNEL_ID
        )
        live_rankings_target_id = (
            live_rankings_id
            if live_rankings_id != DEFAULT_RANKINGS_CHANNEL_ID
            else channel_id("rankings_library")
        )
        live_rankings_url = (
            f"https://discord.com/channels/{interaction.guild_id}/"
            f"{live_rankings_target_id}"
        )
        await interaction.followup.send(
            (
                f"✅ Challenge Center ready: {message.jump_url}\n"
                f"📋 Visual staff updates: <#{staff_channel.id if staff_channel else DEFAULT_STAFF_TICKET_CHANNEL_ID}>\n"
                f"🏆 Live rankings: [Open Live Top 25]({live_rankings_url})"
                if message else "I could not post in that channel."
            ),
            ephemeral=True,
        )

    @top25.command(
        name="post-ruleset",
        description="Post the official Top 25 rules with its Gallery View cover.",
    )
    async def post_ruleset(
        self,
        interaction: discord.Interaction,
        channel: discord.ForumChannel | None = None,
    ):
        if not await require_staff(interaction):
            return
        destination = channel or interaction.guild.get_channel(
            DEFAULT_RULES_CHANNEL_ID
        )
        if destination is None:
            try:
                destination = await interaction.guild.fetch_channel(
                    DEFAULT_RULES_CHANNEL_ID
                )
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                destination = None
        if not isinstance(destination, discord.ForumChannel):
            await interaction.response.send_message(
                "Choose the official Competition Rules forum channel.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.ensure_gallery_layout(destination)
        embed = discord.Embed(
            title="📘 GLOBO SPORTS — OFFICIAL TOP 25 & LADDER RULESET",
            description=(
                "**This is the single authoritative competition rules source.**\n"
                "The Challenge Center contains controls—not a second ruleset."
            ),
            color=discord.Color.from_rgb(122, 90, 248),
        )
        embed.add_field(
            name="🎯 Eligibility & Challenge Windows",
            value=(
                "• **Unranked:** may challenge ranks **#21–#25**\n"
                "• **Ranked:** may challenge up to **3 positions above**\n"
                "• One active challenge per player\n"
                "• Requests open during **days 1–7 and 15–21** each month\n"
                "• An accepted challenge must be completed within **7 days**"
            ),
            inline=False,
        )
        embed.add_field(
            name="👥 Official 3v3 Squad Rules",
            value=(
                "Each side registers its captain plus **2 starters** and may "
                "add **1 substitute**. Captains must play every game.\n"
                "• Challenger support cannot be ranked above the Challenger\n"
                "• Defender may recruit any eligible Verified Cardholder\n"
                "• A player cannot join both squads or another active challenge\n"
                "• Squads lock when the match time is confirmed"
            ),
            inline=False,
        )
        embed.add_field(
            name="🕒 Scheduling, Server & Check-In",
            value=(
                "The Defender offers **3 reasonable times across at least 2 "
                "dates**. All six starters privately mark availability. The "
                "Challenger confirms a **6/6** time.\n"
                "• **Central** is the default East/West server unless both "
                "captains agree otherwise\n"
                "• Check-in opens **30 minutes before kickoff**\n"
                "• All six starters check in; a **10-minute grace period** applies"
            ),
            inline=False,
        )
        embed.add_field(
            name="🥇 Best of 3 & Rank Movement",
            value=(
                "The first squad to **2 individual-game wins** wins the series.\n"
                "• Challenger wins: claims the target rank; affected ranks shift\n"
                "• Defender wins: no rank movement\n"
                "• Supporting players earn approved challenge statistics but "
                "do not receive the captain’s rank movement"
            ),
            inline=False,
        )
        embed.add_field(
            name="📸 Screenshot Evidence",
            value=(
                "Upload one final scoreboard for every game:\n"
                "• **2–0 series:** 2 screenshots\n"
                "• **2–1 series:** 3 screenshots\n"
                "The bot rejects duplicates and prepares one staff package. "
                "No result, statistic, or rank changes before staff approval."
            ),
            inline=False,
        )
        embed.add_field(
            name="🛡️ Conduct, No-Shows & Disputes",
            value=(
                "Reasonable times must be offered and accepted in good faith. "
                "Refusing all valid times may void the challenge. A documented "
                "ranked-player no-show may award the Challenger the rank. "
                "Substitutions, unclear evidence, disputes, and enforcement "
                "decisions are staff-reviewed and audit logged—never guessed."
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Statistics",
            value=(
                "Challenge W–L, win rate, streak, games won/lost, ranks climbed, "
                "and approved performance statistics are stored separately "
                "from Placement Tournament statistics."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Competitive integrity • Staff-approved results"
        )
        options = {
            "name": "📘 OFFICIAL TOP 25 & LADDER RULESET",
            "embed": embed,
            "reason": "Globo Sports official ladder ruleset",
        }
        if LADDER_RULESET_COVER.is_file():
            embed.set_image(url="attachment://top25-ladder-ruleset.png")
            options["file"] = discord.File(
                LADDER_RULESET_COVER,
                filename="top25-ladder-ruleset.png",
                description="Globo Sports Official Top 25 Ladder Ruleset.",
            )
        canonical_thread_id = channel_id("competition_rules")
        canonical_thread = interaction.guild.get_channel(
            canonical_thread_id
        )
        if canonical_thread is None:
            try:
                canonical_thread = await interaction.guild.fetch_channel(
                    canonical_thread_id
                )
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                canonical_thread = None
        rules_thread = None
        rules_message = None
        if (
            isinstance(canonical_thread, discord.Thread)
            and canonical_thread.parent_id == destination.id
        ):
            try:
                if canonical_thread.archived or canonical_thread.locked:
                    await canonical_thread.edit(
                        archived=False,
                        locked=False,
                        reason="Refreshing the canonical ladder ruleset",
                    )
                rules_message = await canonical_thread.fetch_message(
                    canonical_thread.id
                )
                await rules_message.edit(embed=embed)
                rules_thread = canonical_thread
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                rules_thread = None
                rules_message = None
        if rules_thread is None or rules_message is None:
            created = await destination.create_thread(**options)
            rules_thread = created.thread
            rules_message = created.message
        for previous in destination.threads:
            if (
                previous.id != rules_thread.id
                and previous.owner_id == self.bot.user.id
                and "OFFICIAL TOP 25" in previous.name.upper()
                and "RULESET" in previous.name.upper()
            ):
                try:
                    await previous.edit(
                        archived=True,
                        locked=True,
                        reason="Replaced by covered Globo Sports ruleset",
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass
        legacy = interaction.guild.get_channel(LEGACY_LADDER_FORUM_ID)
        if isinstance(legacy, discord.ForumChannel) and legacy.id != destination.id:
            for previous in legacy.threads:
                if (
                    previous.owner_id == self.bot.user.id
                    and "RULESET" in previous.name.upper()
                ):
                    try:
                        await previous.edit(
                            archived=True,
                            locked=True,
                            reason="Rules moved to the canonical Rules forum",
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
        try:
            await rules_thread.edit(pinned=True)
        except (discord.Forbidden, discord.HTTPException):
            pass
        await interaction.followup.send(
            (
                "Ruleset refreshed in place with its Gallery View cover: "
                f"{rules_message.jump_url}"
            ),
            ephemeral=True,
        )

    @top25.command(name="window-status", description="Show whether challenge requests are currently open.")
    async def window_status(self, interaction: discord.Interaction):
        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?", (interaction.guild_id,)
        )
        open_now, state = self.window_state(settings["timezone"] if settings else "America/New_York")
        await interaction.response.send_message(
            f"{'🟢' if open_now else '🔒'} **{state}**\n"
            "Challenge windows: days **1–7** and **15–21** each month.",
            ephemeral=True,
        )

    @top25.command(name="ladder", description="Display the current official Top 25.")
    async def ladder(self, interaction: discord.Interaction):
        latest = await self.bot.db.fetchone(
            "SELECT tournament_id FROM placement_rankings "
            "ORDER BY generated_at DESC,tournament_id DESC LIMIT 1"
        )
        if not latest:
            await interaction.response.send_message("The Top 25 has not been generated yet.", ephemeral=True)
            return
        rows = await self.bot.db.fetchall(
            """SELECT rank_number,user_id,display_name FROM placement_rankings
               WHERE tournament_id=? AND rank_number IS NOT NULL ORDER BY rank_number""",
            (latest["tournament_id"],),
        )
        lines = [
            f"**#{row['rank_number']}** • "
            f"{f'<@{row['user_id']}>' if row['user_id'] else row['display_name']}"
            for row in rows
        ]
        await interaction.response.send_message(
            embed=discord.Embed(
                title="🏆 Official Globo Sports Top 25",
                description="\n".join(lines) or "No ranked players.",
                color=discord.Color.gold(),
            ),
            delete_after=120,
        )

    @top25.command(
        name="rehearsal",
        description="Safely start, inspect, or close a six-player Ladder rehearsal.",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Start protected rehearsal", value="start"),
            app_commands.Choice(name="View rehearsal status", value="status"),
            app_commands.Choice(name="Close after rollback", value="close"),
        ]
    )
    async def rehearsal(
        self,
        interaction: discord.Interaction,
        action: app_commands.Choice[str],
        player_1: discord.Member | None = None,
        player_2: discord.Member | None = None,
        player_3: discord.Member | None = None,
        player_4: discord.Member | None = None,
        player_5: discord.Member | None = None,
        player_6: discord.Member | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        state = await self._rehearsal_state(interaction.guild_id)

        if action.value == "status":
            if not state or state.get("status") == "inactive":
                await interaction.followup.send(
                    "🧪 No protected Ladder rehearsal is active.",
                    ephemeral=True,
                )
                return
            selected = " ".join(
                f"<@{int(user_id)}>" for user_id in state.get("player_ids", [])
            )
            await interaction.followup.send(
                embed=discord.Embed(
                    title="🧪 Protected Ladder Rehearsal",
                    description=(
                        f"**Status:** {state.get('status', 'unknown')}\n"
                        f"**Selected players:** {selected or 'Unavailable'}\n"
                        f"**Expires:** <t:{int(datetime.fromisoformat(state['expires_at']).timestamp())}:R>\n"
                        f"**Backup:** `{Path(state.get('backup_path', '')).name}`\n\n"
                        "Only these six players can create or join the test challenge."
                    ),
                    color=discord.Color.orange(),
                ),
                ephemeral=True,
            )
            return

        if action.value == "start":
            if state and state.get("status") in {"active", "expired_locked"}:
                await interaction.followup.send(
                    "A protected rehearsal is already active or awaiting cleanup. "
                    "Use this command with **View rehearsal status**.",
                    ephemeral=True,
                )
                return
            players = [
                player_1,
                player_2,
                player_3,
                player_4,
                player_5,
                player_6,
            ]
            if any(player is None for player in players):
                await interaction.followup.send(
                    "Starting requires exactly six selected Discord members.",
                    ephemeral=True,
                )
                return
            selected_ids = [int(player.id) for player in players if player]
            if len(set(selected_ids)) != 6:
                await interaction.followup.send(
                    "Choose six different players.",
                    ephemeral=True,
                )
                return
            for player in players:
                if player.bot or not self._member_has_ladder_roles(player):
                    await interaction.followup.send(
                        f"{player.mention} must be a human Verified Player and "
                        "Cardholder before the rehearsal starts.",
                        ephemeral=True,
                    )
                    return
            active = await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM challenges
                   WHERE guild_id=? AND status IN (
                       'pending','accepted','scheduled','live',
                       'awaiting_review','overdue'
                   )""",
                (interaction.guild_id,),
            )
            if int(active["total"] or 0):
                await interaction.followup.send(
                    "Close all existing active challenges before starting the rehearsal.",
                    ephemeral=True,
                )
                return
            backup_path = await self.bot.db.backup(reason="ladder-rehearsal")
            maximum = await self.bot.db.fetchone(
                "SELECT COALESCE(MAX(id),0) maximum FROM challenges"
            )
            now = datetime.now(timezone.utc)
            state = {
                "status": "active",
                "player_ids": selected_ids,
                "started_by": interaction.user.id,
                "started_at": now.isoformat(),
                "expires_at": (now + timedelta(hours=4)).isoformat(),
                "challenge_floor": int(maximum["maximum"] or 0),
                "baseline_fingerprint": await self._competitive_fingerprint(
                    interaction.guild_id
                ),
                "backup_path": str(backup_path),
            }
            await self.bot.db.set_setting(
                interaction.guild_id,
                "ladder_rehearsal_mode",
                json.dumps(state, sort_keys=True),
            )
            await self.bot.db.audit(
                interaction.guild_id,
                interaction.user.id,
                "top25.rehearsal.start",
                f"players={','.join(map(str, selected_ids))}",
            )
            await interaction.followup.send(
                "✅ Protected rehearsal started.\n"
                "Only the selected six players can use the normal Challenge Center "
                "flow. The closed calendar window is bypassed only for them.\n"
                "After approval, run `/top25 void` on the test challenge, then close "
                "this rehearsal.",
                ephemeral=True,
            )
            return

        if not state or state.get("status") == "inactive":
            await interaction.followup.send(
                "No protected rehearsal is active.",
                ephemeral=True,
            )
            return
        rehearsal_challenges = await self.bot.db.fetchall(
            """SELECT id,status FROM challenges
               WHERE guild_id=? AND id>? ORDER BY id""",
            (interaction.guild_id, int(state.get("challenge_floor", 0))),
        )
        unfinished = [
            row for row in rehearsal_challenges
            if row["status"] not in {"void", "rejected", "cancelled"}
        ]
        if unfinished:
            details = ", ".join(
                f"#{row['id']} ({row['status']})" for row in unfinished
            )
            await interaction.followup.send(
                "Rehearsal cleanup is incomplete: "
                f"{details}.\nUse `/top25 void` before closing.",
                ephemeral=True,
            )
            return
        current = await self._competitive_fingerprint(interaction.guild_id)
        if current != state.get("baseline_fingerprint"):
            await interaction.followup.send(
                "❌ Competitive-state fingerprint mismatch. Ranks or Ladder "
                "statistics have not returned to their pre-rehearsal values. "
                "The safety lock remains active.",
                ephemeral=True,
            )
            return
        state["status"] = "inactive"
        state["closed_at"] = utc_now()
        state["closed_by"] = interaction.user.id
        await self.bot.db.set_setting(
            interaction.guild_id,
            "ladder_rehearsal_mode",
            json.dumps(state, sort_keys=True),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.rehearsal.close",
            "Competitive fingerprint restored; evidence retained.",
        )
        await interaction.followup.send(
            "✅ Rehearsal closed safely. Official ranks and Ladder statistics "
            "match the protected baseline. Evidence and audit history remain stored.",
            ephemeral=True,
        )

    @top25.command(
        name="preflight",
        description="Verify the complete Challenge Ladder without changing data.",
    )
    async def preflight(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        checks: list[tuple[bool, str]] = []

        integrity = await self.bot.db.fetchone("PRAGMA quick_check")
        integrity_value = integrity[0] if integrity else "unavailable"
        checks.append(
            (integrity_value == "ok", f"Database integrity: {integrity_value}")
        )
        migration = await self.bot.db.fetchone(
            "SELECT COALESCE(MAX(version),0) version FROM schema_migrations"
        )
        migration_version = int(migration["version"] or 0)
        checks.append(
            (
                migration_version >= 40,
                f"Challenge evidence schema: v{migration_version}",
            )
        )

        latest = await self.bot.db.fetchone(
            """SELECT tournament_id FROM placement_rankings
               ORDER BY generated_at DESC,tournament_id DESC LIMIT 1"""
        )
        rank_summary = None
        if latest:
            rank_summary = await self.bot.db.fetchone(
                """SELECT COUNT(*) total,
                          COUNT(DISTINCT rank_number) unique_ranks,
                          MIN(rank_number) min_rank,
                          MAX(rank_number) max_rank
                   FROM placement_rankings
                   WHERE tournament_id=? AND rank_number IS NOT NULL""",
                (latest["tournament_id"],),
            )
        ranks_ready = bool(
            rank_summary
            and int(rank_summary["total"] or 0) == 25
            and int(rank_summary["unique_ranks"] or 0) == 25
            and int(rank_summary["min_rank"] or 0) == 1
            and int(rank_summary["max_rank"] or 0) == 25
        )
        checks.append(
            (
                ranks_ready,
                (
                    "Official ranks: 25 unique positions (#01–#25)"
                    if ranks_ready
                    else "Official ranks are incomplete or duplicated"
                ),
            )
        )

        ladder_settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?",
            (interaction.guild_id,),
        )
        checks.append(
            (ladder_settings is not None, "Ladder configuration saved")
        )

        active_detail_gaps = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM challenges c
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.status IN (
                   'pending','accepted','scheduled','live',
                   'awaiting_review','overdue'
               ) AND d.challenge_id IS NULL"""
        )
        checks.append(
            (
                int(active_detail_gaps["total"] or 0) == 0,
                "Every active challenge has an operations record",
            )
        )
        roster_conflicts = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM (
                   SELECT rm.user_id
                   FROM ladder_challenge_roster_members rm
                   JOIN challenges c ON c.id=rm.challenge_id
                   WHERE c.status IN (
                       'pending','accepted','scheduled','live',
                       'awaiting_review','overdue'
                   )
                   GROUP BY rm.user_id
                   HAVING COUNT(DISTINCT rm.challenge_id)>1
               )"""
        )
        checks.append(
            (
                int(roster_conflicts["total"] or 0) == 0,
                "No player appears in multiple active challenge squads",
            )
        )
        malformed_packages = await self.bot.db.fetchone(
            """SELECT COUNT(*) total
               FROM ladder_evidence_packages p
               WHERE p.active=1 AND (
                   p.status!='pending' OR
                   (SELECT COUNT(*) FROM ladder_evidence_items i
                    WHERE i.package_id=p.id)
                    != (p.challenger_score+p.defender_score)
               )"""
        )
        checks.append(
            (
                int(malformed_packages["total"] or 0) == 0,
                "Pending evidence packages are complete and reviewable",
            )
        )

        async def resolve_channel(target_id: int):
            if not guild:
                return None
            target = guild.get_channel(target_id)
            if target is not None:
                return target
            try:
                return await guild.fetch_channel(target_id)
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                return None

        async def check_route(
            label: str,
            target_id: int,
            *,
            forum: bool = False,
            attachments: bool = False,
        ) -> object | None:
            target = await resolve_channel(target_id)
            if target is None or not guild or not guild.me:
                checks.append((False, f"{label}: unavailable"))
                return None
            permissions = target.permissions_for(guild.me)
            can_send = bool(
                permissions.send_messages
                or getattr(permissions, "send_messages_in_threads", False)
            )
            ready = bool(
                permissions.view_channel
                and permissions.read_message_history
                and can_send
                and permissions.embed_links
            )
            if forum:
                ready = bool(
                    ready
                    and isinstance(target, discord.ForumChannel)
                    and permissions.create_public_threads
                    and permissions.send_messages_in_threads
                )
            if attachments:
                ready = bool(ready and permissions.attach_files)
            checks.append(
                (
                    ready,
                    f"{label}: {'ready' if ready else 'permissions missing'}",
                )
            )
            return target

        challenge_forum_id = (
            int(ladder_settings["channel_id"])
            if ladder_settings
            else DEFAULT_CHALLENGE_CHANNEL_ID
        )
        await check_route(
            "Challenge Center forum",
            challenge_forum_id,
            forum=True,
            attachments=True,
        )
        rules_thread = await check_route(
            "Official Rules post",
            channel_id("competition_rules"),
        )
        checks.append(
            (
                isinstance(rules_thread, discord.Thread),
                "Official Rules resolves to one forum post",
            )
        )
        await check_route(
            "Screenshot intake",
            channel_id("submit_results"),
            attachments=True,
        )
        await check_route(
            "Staff evidence review",
            channel_id("commissioner_review"),
            attachments=True,
        )
        await check_route(
            "Rankings Library",
            channel_id("rankings_library"),
            forum=True,
            attachments=True,
        )
        archive_setting = await self.bot.db.get_setting(
            interaction.guild_id,
            "match_log_channel_id",
        )
        archive_id = (
            int(archive_setting)
            if archive_setting and str(archive_setting).isdigit()
            else channel_id("commissioner_review")
        )
        await check_route(
            "Private evidence archive",
            archive_id,
            attachments=True,
        )

        panel_ready = False
        if (
            ladder_settings
            and ladder_settings["panel_thread_id"]
            and ladder_settings["panel_message_id"]
        ):
            panel_channel = await resolve_channel(
                int(ladder_settings["panel_thread_id"])
            )
            if panel_channel and hasattr(panel_channel, "fetch_message"):
                try:
                    panel_message = await panel_channel.fetch_message(
                        int(ladder_settings["panel_message_id"])
                    )
                    panel_ready = panel_message.author.id == self.bot.user.id
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    panel_ready = False
        checks.append(
            (panel_ready, "Persistent Challenge Center panel is reachable")
        )

        required_custom_ids = {
            "globo:ladder:challenge",
            "globo:ladder:mine",
            "globo:ladder:accept",
            "globo:ladder:squad",
            "globo:ladder:times",
            "globo:ladder:availability",
            "globo:ladder:overlap",
            "globo:ladder:checkin",
            "globo:ladder:result",
            "globo:ladder:stats",
        }
        loaded_custom_ids = {
            child.custom_id
            for view in self.bot.persistent_views
            for child in view.children
            if getattr(child, "custom_id", None)
        }
        missing_controls = required_custom_ids - loaded_custom_ids
        checks.append(
            (
                not missing_controls,
                (
                    "All 10 persistent player controls are loaded"
                    if not missing_controls
                    else f"Missing controls: {', '.join(sorted(missing_controls))}"
                ),
            )
        )
        checks.append(
            (
                self.bot.get_cog("StatScannerCog") is not None,
                "Automatic ladder screenshot router is loaded",
            )
        )
        checks.append(
            (
                self.bot.get_cog("ContentLibraryCog") is not None,
                "Live Top 25 publisher is loaded",
            )
        )
        monitor_running = self.window_monitor.is_running()
        checks.append(
            (
                monitor_running,
                (
                    "Challenge deadline/window monitor is running"
                    if monitor_running
                    else "Challenge deadline/window monitor has stopped"
                ),
            )
        )

        open_now, window_label = self.window_state(
            ladder_settings["timezone"]
            if ladder_settings
            else "America/New_York"
        )
        active_count = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM challenges
               WHERE status IN (
                   'pending','accepted','scheduled','live',
                   'awaiting_review','overdue'
               )"""
        )
        pending_count = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM ladder_evidence_packages
               WHERE active=1 AND status='pending'"""
        )
        failures = [label for ok, label in checks if not ok]
        embed = discord.Embed(
            title="🛡️ GLOBO SPORTS — CHALLENGE SYSTEM PREFLIGHT",
            description="\n".join(
                f"{'✅' if ok else '❌'} {label}"
                for ok, label in checks
            )[:3900],
            color=(
                discord.Color.green()
                if not failures
                else discord.Color.orange()
            ),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="📅 Challenge Window",
            value=(
                f"{'🟢 Open' if open_now else '🔒 Closed'} — {window_label}\n"
                "A closed window is normal and does not fail preflight."
            ),
            inline=False,
        )
        rehearsal_state = await self._rehearsal_state(interaction.guild_id)
        if rehearsal_state and rehearsal_state.get("status") != "inactive":
            embed.add_field(
                name="🧪 Rehearsal Safety Lock",
                value=(
                    f"Status: **{rehearsal_state.get('status')}**\n"
                    f"Selected players: "
                    f"**{len(rehearsal_state.get('player_ids', []))}/6**\n"
                    "Normal challenge creation is locked."
                ),
                inline=False,
            )
        embed.add_field(
            name="📊 Current Work",
            value=(
                f"Active challenges: **{int(active_count['total'] or 0)}**\n"
                f"Evidence awaiting review: "
                f"**{int(pending_count['total'] or 0)}**"
            ),
            inline=True,
        )
        embed.add_field(
            name="🏁 Verdict",
            value=(
                "✅ **READY FOR CHALLENGES**"
                if not failures
                else f"⚠️ **{len(failures)} item(s) require attention**"
            ),
            inline=True,
        )
        embed.set_footer(
            text="Read-only audit • No ranks, challenges, or evidence changed"
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @top25.command(name="review-queue", description="Show challenge results awaiting staff review.")
    async def review_queue(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.challenger_id,c.defender_id,d.challenger_score,
               d.defender_score,d.evidence_url FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=? AND c.status='awaiting_review' ORDER BY c.id""",
            (interaction.guild_id,),
        )
        lines = [
            f"**#{row['id']}** • <@{row['challenger_id']}> "
            f"{row['challenger_score']}-{row['defender_score']} <@{row['defender_id']}> • "
            f"[Evidence]({row['evidence_url']})"
            for row in rows
        ]
        await interaction.response.send_message(
            embed=discord.Embed(
                title="📋 Ladder Result Review Queue",
                description="\n".join(lines) or "✅ Nothing is waiting for review.",
                color=discord.Color.orange(),
            ),
            ephemeral=True,
        )

    async def send_scheduled_reminders(self) -> None:
        now = datetime.now(timezone.utc)
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.status='scheduled' AND d.scheduled_at IS NOT NULL"""
        )
        for row in rows:
            try:
                scheduled = datetime.fromisoformat(
                    row["scheduled_at"]
                ).astimezone(timezone.utc)
            except (TypeError, ValueError):
                logging.error(
                    "Challenge %s has an invalid scheduled time.", row["id"]
                )
                continue
            seconds = (scheduled - now).total_seconds()
            reminder_type = None
            label = None
            if 23 * 3600 <= seconds <= 24 * 3600:
                reminder_type, label = "24h", "24 hours"
            elif 29 * 60 <= seconds <= 30 * 60:
                reminder_type, label = "30m", "30 minutes"
            if reminder_type is None:
                continue
            already_sent = await self.bot.db.fetchone(
                """SELECT 1 FROM ladder_challenge_notifications
                   WHERE challenge_id=? AND notification_type=?""",
                (row["id"], reminder_type),
            )
            if already_sent:
                continue
            await self.bot.db.execute(
                """INSERT OR IGNORE INTO ladder_challenge_notifications(
                       challenge_id,notification_type,sent_at
                   ) VALUES(?,?,?)""",
                (row["id"], reminder_type, utc_now()),
            )
            starters = await self.bot.db.fetchall(
                """SELECT user_id FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND active=1
                     AND squad_role IN ('captain','starter')""",
                (row["id"],),
            )
            timestamp = int(scheduled.timestamp())
            for starter in starters:
                try:
                    user = self.bot.get_user(starter["user_id"])
                    if user is None:
                        user = await self.bot.fetch_user(starter["user_id"])
                    await user.send(
                        f"⏰ Globo Sports challenge **#{row['id']}** begins "
                        f"in **{label}**: <t:{timestamp}:F>.\n"
                        + (
                            "Match check-in is now open in the Challenge Center."
                            if reminder_type == "30m"
                            else "Your confirmed 3v3 squad is locked."
                        )
                    )
                except (discord.Forbidden, discord.HTTPException):
                    continue
            await self.post_case_update(
                row["guild_id"],
                row["id"],
                f"⏰ Match Reminder — {label}",
                (
                    f"Challenge **#{row['id']}** begins <t:{timestamp}:R>.\n"
                    + (
                        "All six starters should complete **Match Check-In**."
                        if reminder_type == "30m"
                        else "Both squads remain locked for this match."
                    )
                ),
                discord.Color.orange(),
            )

    async def _process_overdue_challenge(self, row) -> None:
        """Escalate one overdue challenge while preserving the monitor loop."""
        await self.bot.db.execute(
            "UPDATE challenges SET status='overdue' WHERE id=?", (row["id"],)
        )
        guild = self.bot.get_guild(row["guild_id"])
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (row["guild_id"],)
        )
        channel = (
            guild.get_channel(settings["panel_thread_id"] or settings["channel_id"])
            if guild and settings
            else None
        )
        if channel and hasattr(channel, "send"):
            await channel.send(
                f"⏰ Challenge **#{row['id']}** is overdue.\n"
                f"<@{row['challenger_id']}> vs <@{row['defender_id']}>\n"
                "Staff will review scheduling evidence and apply the void or no-show rule."
            )
        await self.post_case_update(
            row["guild_id"],
            row["id"],
            "⏰ Challenge Deadline Reached",
            (
                f"**Challenger:** <@{row['challenger_id']}>\n"
                f"**Defender:** <@{row['defender_id']}>\n"
                "Staff must review scheduling evidence and choose **Void** or **Forfeit**."
            ),
            discord.Color.orange(),
        )

    async def _process_window_transition(self, guild: discord.Guild) -> None:
        """Refresh and announce one guild without risking the global monitor."""
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (guild.id,)
        )
        if not settings:
            if guild.get_channel(DEFAULT_CHALLENGE_CHANNEL_ID):
                await self.bot.db.execute(
                    """INSERT INTO ladder_settings(guild_id,channel_id,timezone,updated_at)
                       VALUES(?,?,'America/New_York',?)""",
                    (guild.id, DEFAULT_CHALLENGE_CHANNEL_ID, utc_now()),
                )
                await self.ensure_center(guild)
            return
        if not settings["leaderboard_message_id"]:
            await self.refresh_ladder_board(guild.id)
        if not self._center_boot_refreshed:
            await self.ensure_center(guild)
        timezone_name = settings["timezone"] or "America/New_York"
        open_now, state = self.window_state(timezone_name)
        state_key = self.window_transition_key(timezone_name)
        if settings["last_window_state"] == state_key:
            return
        legacy_state_key = "open" if open_now else "closed"
        if settings["last_window_state"] == legacy_state_key:
            # Upgrade the old two-state marker without producing a false
            # announcement during the deployment restart.
            await self.bot.db.execute(
                "UPDATE ladder_settings SET last_window_state=?,updated_at=? WHERE guild_id=?",
                (state_key, utc_now(), guild.id),
            )
            return
        # Refresh first, announce second, and persist last. If Discord is
        # unavailable, the next monitor pass safely retries this transition.
        await self.ensure_center(guild)
        channel = guild.get_channel(
            settings["panel_thread_id"] or settings["channel_id"]
        )
        if not channel or not hasattr(channel, "send"):
            raise RuntimeError("Challenge Center announcement route is unavailable.")
        await channel.send(
            f"{'🟢 **LADDER CHALLENGES ARE NOW OPEN**' if open_now else '🔒 **LADDER CHALLENGES ARE NOW CLOSED**'}\n"
            f"{state}\nExisting accepted matches may still be completed within their seven-day deadline."
        )
        await self.bot.db.execute(
            "UPDATE ladder_settings SET last_window_state=?,updated_at=? WHERE guild_id=?",
            (state_key, utc_now(), guild.id),
        )

    @tasks.loop(minutes=1)
    async def window_monitor(self):
        try:
            await self.send_scheduled_reminders()
        except Exception:
            # Reminder delivery must never stop deadline enforcement or
            # automatic challenge-window processing.
            logging.exception("Ladder reminder processing failed.")
        try:
            overdue = await self.bot.db.fetchall(
                """SELECT c.id,c.guild_id,c.challenger_id,c.defender_id
                   FROM challenges c JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   WHERE c.status IN ('pending','accepted','scheduled') AND d.deadline_at<=?""",
                (utc_now(),),
            )
        except Exception:
            logging.exception("Ladder deadline query failed.")
            overdue = []
        for row in overdue:
            try:
                await self._process_overdue_challenge(row)
            except Exception:
                logging.exception(
                    "Overdue challenge processing failed for challenge %s; "
                    "continuing with the remaining ladder work.",
                    row["id"],
                )
        for guild in self.bot.guilds:
            try:
                await self._process_window_transition(guild)
            except Exception:
                logging.exception(
                    "Ladder window processing failed for guild %s; retrying next pass.",
                    guild.id,
                )
        self._center_boot_refreshed = True

    @window_monitor.before_loop
    async def before_window_monitor(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(Top25Cog(bot))
