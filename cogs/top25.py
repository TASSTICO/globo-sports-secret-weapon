from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import logging
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image

from checks import require_staff, serialized
from challenge_badges import BADGES_BY_CODE, RARITY_ORDER, RARITY_STYLE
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
DEFAULT_CLUBHOUSE_CHANNEL_ID = 1520519462565052607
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
TEAMMATE_INVITE_EXPIRY_MINUTES = 60
CLUB_SUPPORT_CARD_CLEANUP_MINUTES = 10


def ladder_evidence_visual_hash(payload: bytes) -> str | None:
    """Return the stable visual fingerprint used by ladder intake."""
    try:
        with Image.open(io.BytesIO(payload)) as source:
            image = source.convert("L").resize(
                (32, 18), Image.Resampling.LANCZOS
            )
            pixels = list(image.getdata())
        average = sum(pixels) / len(pixels)
        bits = "".join(
            "1" if pixel >= average else "0" for pixel in pixels
        )
        return "".join(
            f"{int(bits[index:index + 4], 2):x}"
            for index in range(0, len(bits), 4)
        )
    except (OSError, ValueError):
        return None


def ladder_evidence_visual_distance(first: str, second: str) -> int:
    if len(first) != len(second):
        return 10_000
    return sum(
        (int(a, 16) ^ int(b, 16)).bit_count()
        for a, b in zip(first, second)
    )


def challenger_support_rank_allowed(
    challenger_rank: int | None,
    support_rank: int | None,
) -> bool:
    """Only lower-ranked or Unranked support may join the Challenger squad."""
    challenger_number = (
        int(challenger_rank)
        if challenger_rank is not None and 1 <= int(challenger_rank) <= 25
        else 26
    )
    support_number = (
        int(support_rank)
        if support_rank is not None and 1 <= int(support_rank) <= 25
        else 26
    )
    if challenger_number == 26:
        return support_number == 26
    return support_number > challenger_number


MOJIBAKE_REPLACEMENTS = {
    "\u00f0\u0178\u00aa\u00aa": "🪪",
    "\u00f0\u0178\u201d\u00b5": "🔵",
    "\u00f0\u0178\u203a\u00a1\u00ef\u00b8\u008f": "🛡️",
    "\u00f0\u0178\u2022\u2019": "🕒",
    "\u00f0\u0178\u2018\u2018": "👑",
    "\u00f0\u0178\u201c\u00b8": "📸",
    "\u00f0\u0178\u0178\u00a2": "🟢",
    "\u00e2\u0161\u201d\u00ef\u00b8\u008f": "⚔️",
    "\u00e2\u0153\u2026": "✅",
    "\u00e2\u009d\u0152": "❌",
    "\u00e2\u008f\u00b3": "⏳",
    "\u00e2\u0161\u00bd": "⚽",
    "\u00e2\u20ac\u201d": "—",
    "\u00e2\u20ac\u201c": "–",
    "\u00e2\u20ac\u00a2": "•",
    "\u00e2\u2020\u2019": "→",
    "\u00c2\u00b7": "·",
    "\u00e2\u20ac\u00a6": "…",
}


def clean_ladder_text(value):
    if not isinstance(value, str):
        return value
    for bad, good in MOJIBAKE_REPLACEMENTS.items():
        value = value.replace(bad, good)
    return value


def clean_embed_text(embed: discord.Embed) -> discord.Embed:
    data = embed.to_dict()

    def walk(value):
        if isinstance(value, str):
            return clean_ladder_text(value)
        if isinstance(value, list):
            return [walk(item) for item in value]
        if isinstance(value, dict):
            return {key: walk(item) for key, item in value.items()}
        return value

    return discord.Embed.from_dict(walk(data))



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
            await self.cog.invoke_check_in(interaction, challenge_id)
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
            placeholder="Tap here, then type any 2 player names",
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


class SquadManualEntryModal(discord.ui.Modal, title="🔎 Type Teammate Names"):
    teammate_1 = discord.ui.TextInput(
        label="Teammate 1",
        placeholder="@player, Discord ID, exact username, or exact display name",
        max_length=100,
    )
    teammate_2 = discord.ui.TextInput(
        label="Teammate 2",
        placeholder="@player, Discord ID, exact username, or exact display name",
        max_length=100,
    )

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        owner_id: int,
    ):
        super().__init__()
        self.cog = cog
        self.challenge_id = challenge_id
        self.owner_id = owner_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the squad captain can submit this teammate form.",
                ephemeral=True,
            )
            return
        guild = interaction.guild
        if guild is None:
            row = await self.cog.bot.db.fetchone(
                "SELECT guild_id FROM challenges WHERE id=?",
                (self.challenge_id,),
            )
            guild = (
                self.cog.bot.get_guild(int(row["guild_id"]))
                if row and row["guild_id"] is not None
                else None
            )
        if guild is None:
            await interaction.response.send_message(
                "I cannot load the Globo Sports server right now. Try again shortly.",
                ephemeral=True,
            )
            return
        members, error = await self.cog.resolve_ladder_squad_members(
            guild,
            [str(self.teammate_1.value), str(self.teammate_2.value)],
        )
        if error:
            await interaction.response.send_message(error, ephemeral=True)
            return
        await self.cog.save_squad(
            interaction,
            self.challenge_id,
            (members[0], members[1]),
            None,
        )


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
        self.add_item(self.starters)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Only the squad captain can use this setup.",
            ephemeral=True,
        )
        return False

    @discord.ui.button(
        label="Confirm Dropdown Picks",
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
                "Choose exactly **2 starting teammates** first, or press **Type Names Instead** if Discord does not show the player.",
                ephemeral=True,
            )
            return
        await self.cog.save_squad(
            interaction,
            self.challenge_id,
            tuple(self.starters.values),
            None,
        )

    @discord.ui.button(
        label="Type Names Instead",
        emoji="🔎",
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def manual_entry(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            SquadManualEntryModal(self.cog, self.challenge_id, self.owner_id)
        )


class SquadCandidateSelect(discord.ui.Select):
    def __init__(self, view: "PagedSquadBuilderView"):
        self.builder = view
        start = view.page * 25
        page_options = view.options[start : start + 25]
        super().__init__(
            placeholder=(
                f"Eligible players — page {view.page + 1}/{view.page_count}"
            ),
            min_values=1,
            max_values=min(2, len(page_options)),
            options=page_options,
            disabled=len(view.selected_ids) >= 2,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        for value in self.values:
            user_id = int(value)
            if user_id not in self.builder.selected_ids:
                self.builder.selected_ids.append(user_id)
            if len(self.builder.selected_ids) == 2:
                break
        self.builder.rebuild()
        await interaction.response.edit_message(
            content=self.builder.selection_summary(),
            view=self.builder,
        )


class PagedSquadBuilderView(discord.ui.View):
    """Browse every eligible player while carrying two picks across pages."""

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        owner_id: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.challenge_id = challenge_id
        self.owner_id = owner_id
        self.options = options
        self.option_by_id = {int(option.value): option for option in options}
        self.selected_ids: list[int] = []
        self.page = 0
        self.rebuild()

    @property
    def page_count(self) -> int:
        return max(1, (len(self.options) + 24) // 25)

    def selection_summary(self) -> str:
        if not self.selected_ids:
            picked = "No teammates selected yet."
        else:
            picked = "Selected: " + ", ".join(
                self.option_by_id[user_id].label
                for user_id in self.selected_ids
                if user_id in self.option_by_id
            )
        return (
            f"{picked}\n"
            f"Showing eligible-player page **{self.page + 1}/{self.page_count}** "
            f"({len(self.options)} total)."
        )

    def rebuild(self) -> None:
        self.clear_items()
        self.add_item(SquadCandidateSelect(self))

        previous = discord.ui.Button(
            label="Previous",
            style=discord.ButtonStyle.secondary,
            disabled=self.page == 0,
            row=1,
        )
        previous.callback = self.previous_page
        self.add_item(previous)

        next_page = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
            disabled=self.page >= self.page_count - 1,
            row=1,
        )
        next_page.callback = self.next_page
        self.add_item(next_page)

        reset = discord.ui.Button(
            label="Reset Picks",
            style=discord.ButtonStyle.secondary,
            disabled=not self.selected_ids,
            row=1,
        )
        reset.callback = self.reset_picks
        self.add_item(reset)

        confirm = discord.ui.Button(
            label="Confirm 2 Teammates",
            style=discord.ButtonStyle.success,
            disabled=len(self.selected_ids) != 2,
            row=2,
        )
        confirm.callback = self.confirm_picks
        self.add_item(confirm)

        search = discord.ui.Button(
            label="Search by Name",
            style=discord.ButtonStyle.primary,
            row=2,
        )
        search.callback = self.search_by_name
        self.add_item(search)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "Only the squad captain can use this setup.",
            ephemeral=True,
        )
        return False

    async def previous_page(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self.rebuild()
        await interaction.response.edit_message(
            content=self.selection_summary(),
            view=self,
        )

    async def next_page(self, interaction: discord.Interaction) -> None:
        self.page = min(self.page_count - 1, self.page + 1)
        self.rebuild()
        await interaction.response.edit_message(
            content=self.selection_summary(),
            view=self,
        )

    async def reset_picks(self, interaction: discord.Interaction) -> None:
        self.selected_ids.clear()
        self.rebuild()
        await interaction.response.edit_message(
            content=self.selection_summary(),
            view=self,
        )

    async def confirm_picks(self, interaction: discord.Interaction) -> None:
        if len(self.selected_ids) != 2:
            await interaction.response.send_message(
                "Choose exactly two eligible teammates.",
                ephemeral=True,
            )
            return
        guild = interaction.guild
        if guild is None:
            row = await self.cog.bot.db.fetchone(
                "SELECT guild_id FROM challenges WHERE id=?",
                (self.challenge_id,),
            )
            guild = (
                self.cog.bot.get_guild(int(row["guild_id"]))
                if row and row["guild_id"] is not None
                else None
            )
        if guild is None:
            await interaction.response.send_message(
                "I cannot load the Globo Sports server right now. Try again shortly.",
                ephemeral=True,
            )
            return
        members = []
        for user_id in self.selected_ids:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    member = None
            if member is None:
                await interaction.response.send_message(
                    "One selected player is no longer available. Reset and choose again.",
                    ephemeral=True,
                )
                return
            members.append(member)
        await self.cog.save_squad(
            interaction,
            self.challenge_id,
            (members[0], members[1]),
            None,
        )

    async def search_by_name(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            SquadManualEntryModal(self.cog, self.challenge_id, self.owner_id)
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


class ReplacementPlayerSelect(discord.ui.UserSelect):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        captain_id: int,
    ):
        self.cog = cog
        self.challenge_id = challenge_id
        self.captain_id = captain_id
        super().__init__(
            placeholder="Tap here, then type any player name",
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.replace_missing_starter(
            interaction,
            self.challenge_id,
            self.captain_id,
            self.values[0].id,
        )


class ReplacementNameModal(discord.ui.Modal, title="🔎 Find Replacement Player"):
    player_name = discord.ui.TextInput(
        label="Player name, mention, or Discord ID",
        placeholder="Exact username, display name, @mention, or user ID",
        max_length=100,
    )

    def __init__(
        self,
        cog: "Top25Cog",
        guild_id: int,
        challenge_id: int,
        captain_id: int,
    ):
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id
        self.challenge_id = challenge_id
        self.captain_id = captain_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = self.cog.bot.get_guild(self.guild_id)
        if guild is None:
            await interaction.response.send_message(
                "I cannot load the Globo Sports server right now. Try again shortly."
            )
            return
        members, error = await self.cog.resolve_ladder_squad_members(
            guild,
            [str(self.player_name.value)],
        )
        if error:
            await interaction.response.send_message(error)
            return
        await self.cog.replace_missing_starter(
            interaction,
            self.challenge_id,
            self.captain_id,
            members[0].id,
        )


class ReplacementPickerView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        guild_id: int,
        challenge_id: int,
        captain_id: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.guild_id = guild_id
        self.challenge_id = challenge_id
        self.captain_id = captain_id
        self.options = options
        self.page = 0
        self.message: discord.InteractionMessage | None = None
        # Discord custom dropdowns cap at 25 choices. A native UserSelect is
        # searchable across the entire server and keeps this workflow on one screen.
        self.clear_items()
        self.add_item(
            ReplacementPlayerSelect(
                self.cog,
                self.challenge_id,
                self.captain_id,
            )
        )
        manual = discord.ui.Button(
            label="Type Name Instead",
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        manual.callback = self.open_name_modal
        self.add_item(manual)
        clubhouse = discord.ui.Button(
            label="Ask Clubhouse",
            emoji="\U0001f4e3",
            style=discord.ButtonStyle.primary,
            row=1,
        )
        clubhouse.callback = self.open_clubhouse_recruitment
        self.add_item(clubhouse)

    async def open_name_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ReplacementNameModal(
                self.cog,
                self.guild_id,
                self.challenge_id,
                self.captain_id,
            )
        )

    async def open_clubhouse_recruitment(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await self.cog.open_club_support_spot(
            interaction,
            self.challenge_id,
        )

    @property
    def page_count(self) -> int:
        return max(1, (len(self.options) + 24) // 25)

    def refresh_page(self) -> None:
        for item in list(self.children):
            if isinstance(item, ReplacementPlayerSelect):
                self.remove_item(item)
        if self.options:
            start = self.page * 25
            self.add_item(
                ReplacementPlayerSelect(
                    self.cog,
                    self.challenge_id,
                    self.captain_id,
                    self.options[start : start + 25],
                )
            )
        self.previous_page.disabled = self.page == 0
        self.next_page.disabled = self.page >= self.page_count - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.captain_id:
            return True
        await interaction.response.send_message(
            "Only the affected squad captain can choose this replacement.",
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.delete()
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    @discord.ui.button(
        label="Previous",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def previous_page(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        self.page = max(0, self.page - 1)
        self.refresh_page()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Next",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def next_page(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        self.page = min(self.page_count - 1, self.page + 1)
        self.refresh_page()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(
        label="Search by Name",
        emoji="🔎",
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def search_by_name(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            ReplacementNameModal(
                self.cog,
                self.guild_id,
                self.challenge_id,
                self.captain_id,
            )
        )


class ClubSupportConfirmView(discord.ui.View):
    """Short-lived confirmation before a player commits to the locked match."""

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        side: str,
        user_id: int,
    ):
        super().__init__(timeout=120)
        self.cog = cog
        self.challenge_id = challenge_id
        self.side = side
        self.user_id = user_id

    @discord.ui.button(
        label="Confirm I Can Play",
        style=discord.ButtonStyle.success,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "This confirmation belongs to another player.",
                ephemeral=True,
            )
            return
        await self.cog.claim_club_support_spot(
            interaction,
            self.challenge_id,
            self.side,
        )


class ClubSupportApplicantSelect(discord.ui.UserSelect):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        side: str,
        captain_id: int,
    ):
        self.cog = cog
        self.challenge_id = challenge_id
        self.side = side
        self.captain_id = captain_id
        super().__init__(
            placeholder="Choose the applicant you want for this spot",
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.captain_id:
            await interaction.response.send_message(
                "Only the affected captain can choose the Club Support applicant.",
                ephemeral=True,
            )
            return
        await self.cog.captain_choose_club_support_applicant(
            interaction,
            self.challenge_id,
            self.side,
            self.values[0].id,
        )


class ClubSupportApplicantChoiceView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        side: str,
        captain_id: int,
    ):
        super().__init__(timeout=86400)
        self.add_item(
            ClubSupportApplicantSelect(
                cog,
                challenge_id,
                side,
                captain_id,
            )
        )


class ClubSupportClaimButton(discord.ui.Button):
    """Persistent, challenge-bound entry point for a public support opening."""

    def __init__(self, cog: "Top25Cog", challenge_id: int, side: str):
        super().__init__(
            label="Apply to Help",
            emoji="\U0001f91d",
            style=discord.ButtonStyle.success,
            custom_id=f"globo:ladder:support_join:{challenge_id}:{side}",
        )
        self.cog = cog
        self.challenge_id = challenge_id
        self.side = side

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.preview_club_support_claim(
            interaction,
            self.challenge_id,
            self.side,
        )


class ClubSupportClaimView(discord.ui.View):
    def __init__(self, cog: "Top25Cog", challenge_id: int, side: str):
        super().__init__(timeout=None)
        self.add_item(
            ClubSupportClaimButton(cog, challenge_id, side)
        )


class CaptainReplacementDMView(discord.ui.View):
    """Persistent captain action for declined, expired, or released spots."""

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int | None = None,
    ):
        super().__init__(timeout=None)
        self.cog = cog
        self.challenge_id = challenge_id
        self.add_item(
            discord.ui.Button(
                label="Open Challenge Hub",
                emoji="⚔️",
                style=discord.ButtonStyle.link,
                url=channel_url("challenge_center"),
                row=0,
            )
        )

    @discord.ui.button(
        label="Pick Replacement",
        emoji="👥",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:captain_pick_replacement",
        row=0,
    )
    async def pick_replacement(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.open_replacement_picker(
            interaction,
            self.challenge_id,
        )

    @discord.ui.button(
        label="Ask Clubhouse",
        emoji="\U0001f4e3",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:captain_request_support",
        row=0,
    )
    async def request_support(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.open_club_support_spot(
            interaction,
            self.challenge_id,
        )


class CaptainSquadDMView(discord.ui.View):
    """Direct DM entry point so captains do not need channel access to pick squads."""

    def __init__(self, cog: "Top25Cog", challenge_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.challenge_id = challenge_id

    @discord.ui.button(
        label="Pick Squad Now",
        emoji="👥",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:captain_pick_squad_dm",
        row=0,
    )
    async def pick_squad(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.open_squad_builder(interaction, self.challenge_id)

    @discord.ui.button(
        label="Type Names Instead",
        emoji="🔎",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:captain_type_squad_dm",
        row=0,
    )
    async def type_names(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            SquadManualEntryModal(
                self.cog,
                self.challenge_id,
                interaction.user.id,
            )
        )


class TimeOfferModal(discord.ui.Modal, title="Offer 3 Match Times"):
    date_1 = discord.ui.TextInput(
        label="Date for the first 2 times",
        placeholder="Example: August 5",
        max_length=50,
    )
    times_date_1 = discord.ui.TextInput(
        label="Two times on that date",
        placeholder="Example: 8:00 PM, 8:30 PM",
        max_length=100,
    )
    date_2 = discord.ui.TextInput(
        label="Date for the 3rd time",
        placeholder="Example: August 6",
        max_length=50,
    )
    time_date_2 = discord.ui.TextInput(
        label="One time on that date",
        placeholder="Example: 8:30 PM",
        max_length=100,
    )
    server_region = discord.ui.TextInput(
        label="Server region",
        placeholder="Central, East, or West",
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


class TimePresetSelect(discord.ui.Select):
    def __init__(self, cog: "Top25Cog", challenge_id: int):
        self.cog = cog
        self.challenge_id = challenge_id
        options = [
            discord.SelectOption(
                label="Fastest: next 2 nights",
                value="fast_8",
                description="8:00, 8:30, and 9:00 PM Eastern",
                emoji="⚡",
            ),
            discord.SelectOption(
                label="Late: next 2 nights",
                value="late_9",
                description="9:00, 9:30, and 10:00 PM Eastern",
                emoji="🌙",
            ),
            discord.SelectOption(
                label="Weekend evening",
                value="weekend_8",
                description="Next weekend days at 8:00, 8:30, and 9:00 PM Eastern",
                emoji="📅",
            ),
            discord.SelectOption(
                label="Early evening",
                value="early_7",
                description="7:00, 7:30, and 8:00 PM Eastern",
                emoji="🕖",
            ),
        ]
        super().__init__(
            placeholder="Recommended: pick one clean time package",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.save_time_preset(
            interaction,
            self.challenge_id,
            str(self.values[0]),
        )


class DefenderTimePresetView(discord.ui.View):
    def __init__(self, cog: "Top25Cog", challenge_id: int):
        super().__init__(timeout=600)
        self.cog = cog
        self.challenge_id = challenge_id
        self.add_item(TimePresetSelect(cog, challenge_id))

    @discord.ui.button(
        label="Custom Times",
        emoji="✍️",
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def custom_times(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            TimeOfferModal(self.cog, self.challenge_id)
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


class ScheduleTimePickButton(discord.ui.Button):
    def __init__(self, index: int, label: str):
        super().__init__(
            label=f"Pick Time {index + 1}",
            emoji="🕒",
            style=discord.ButtonStyle.success,
            row=0,
        )
        self.index = index
        self.full_label = label

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if not isinstance(view, ScheduleTimeView):
            await interaction.response.send_message(
                "This time picker expired. Reopen **4. Set Match Time**.",
                ephemeral=True,
            )
            return
        await view.cog.confirm_selected_time(
            interaction,
            view.challenge_id,
            self.index,
        )


class ScheduleTimeView(discord.ui.View):
    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        options: list[discord.SelectOption],
    ):
        super().__init__(timeout=604800)
        self.cog = cog
        self.challenge_id = challenge_id
        for index, option in enumerate(options[:3]):
            self.add_item(ScheduleTimePickButton(index, option.label))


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


class ChallengeInviteDMView(discord.ui.View):
    """Private exact-challenge DM button for defenders."""

    def __init__(self, cog: "Top25Cog", challenge_id: int, defender_id: int):
        super().__init__(timeout=604800)
        self.cog = cog
        self.challenge_id = challenge_id
        self.defender_id = defender_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.defender_id:
            return True
        await interaction.response.send_message(
            "This challenge invite belongs to another player.",
        )
        return False

    @discord.ui.button(
        label="Accept Challenge",
        emoji="⚔️",
        style=discord.ButtonStyle.success,
    )
    async def accept_challenge(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.accept_challenge(interaction, self.challenge_id)

    @discord.ui.button(
        label="Decline Challenge",
        emoji="❌",
        style=discord.ButtonStyle.danger,
    )
    async def decline_challenge_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.show_withdrawal_confirmation(
            interaction,
            self.challenge_id,
        )



class DefenderActionDMView(discord.ui.View):
    """Restart-safe private actions for the challenged player."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

    async def _pending_challenge(self, interaction: discord.Interaction):
        rows = await self.cog.bot.db.fetchall(
            """SELECT id FROM challenges
               WHERE defender_id=? AND status='pending'
               ORDER BY id DESC LIMIT 2""",
            (interaction.user.id,),
        )
        if len(rows) == 1:
            return int(rows[0]["id"])
        message = (
            "You do not have a pending challenge to answer."
            if not rows
            else "More than one pending challenge was found. Staff must resolve the duplicate before you respond."
        )
        if interaction.response.is_done():
            await interaction.followup.send(message)
        else:
            await interaction.response.send_message(message)
        return None

    async def _declinable_challenge(self, interaction: discord.Interaction):
        rows = await self.cog.bot.db.fetchall(
            """SELECT c.id FROM challenges c
               WHERE c.defender_id=?
                 AND c.status IN ('pending','accepted','scheduled')
               ORDER BY c.id DESC LIMIT 2""",
            (interaction.user.id,),
        )
        if len(rows) == 1:
            return int(rows[0]["id"])
        message = (
            "You do not have a challenge that can be declined or withdrawn."
            if not rows
            else (
                "More than one challenge is awaiting your response. "
                "Staff must resolve the duplicate before you continue."
            )
        )
        if interaction.response.is_done():
            await interaction.followup.send(message)
        else:
            await interaction.response.send_message(message)
        return None

    @discord.ui.button(
        label="Accept and Offer Times",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:defender_accept",
    )
    async def accept_challenge(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        challenge_id = await self._pending_challenge(interaction)
        if challenge_id is not None:
            await self.cog.accept_challenge(interaction, challenge_id)

    @discord.ui.button(
        label="Use Monthly Decline",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:defender_decline",
    )
    async def decline_challenge(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        challenge_id = await self._declinable_challenge(interaction)
        if challenge_id is not None:
            await self.cog.show_withdrawal_confirmation(
                interaction,
                challenge_id,
            )


class DefenderTimesDMView(discord.ui.View):
    """Restart-safe private time-offer action for an accepted defender."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Offer Times",
        emoji="🕒",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:defender_offer_times",
    )
    async def offer_times(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        rows = await self.cog.bot.db.fetchall(
            """SELECT c.id FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.defender_id=? AND c.status IN ('pending','accepted')
                 AND (d.proposed_times IS NULL OR d.proposed_times='')
                 AND d.scheduled_at IS NULL
               ORDER BY c.id DESC LIMIT 2""",
            (interaction.user.id,),
        )
        if len(rows) != 1:
            message = (
                "You do not have a challenge waiting for match times."
                if not rows
                else "More than one challenge is waiting for times. Staff must resolve the duplicate first."
            )
            await interaction.response.send_message(message)
            return
        challenge_id = int(rows[0]["id"])
        await self.cog.show_defender_time_presets(interaction, challenge_id)
        await self.cog.bot.db.execute(
            "UPDATE challenges SET status='accepted' WHERE id=? AND status='pending'",
            (challenge_id,),
        )

    @discord.ui.button(
        label="Withdraw Challenge",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:defender_withdraw_accepted",
    )
    async def withdraw_challenge(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        rows = await self.cog.bot.db.fetchall(
            """SELECT id FROM challenges
               WHERE defender_id=?
                 AND status IN ('accepted','scheduled')
               ORDER BY id DESC LIMIT 2""",
            (interaction.user.id,),
        )
        if len(rows) != 1:
            message = (
                "You do not have an accepted challenge that can be withdrawn."
                if not rows
                else (
                    "More than one accepted challenge was found. "
                    "Staff must resolve the duplicate before you continue."
                )
            )
            await interaction.response.send_message(message)
            return
        await self.cog.show_withdrawal_confirmation(
            interaction,
            int(rows[0]["id"]),
        )


class ConfirmDefenderWithdrawalView(discord.ui.View):
    """Two-step guard against an accidental accepted-challenge withdrawal."""

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        defender_id: int,
    ):
        super().__init__(timeout=120)
        self.cog = cog
        self.challenge_id = challenge_id
        self.defender_id = defender_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.defender_id:
            return True
        await interaction.response.send_message(
            "Only the challenged player can withdraw this challenge.",
            ephemeral=interaction.guild is not None,
        )
        return False

    @discord.ui.button(
        label="Confirm Monthly Decline",
        style=discord.ButtonStyle.danger,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.decline_challenge(
            interaction,
            self.challenge_id,
            reason=(
                "Defender withdrew after accepting because their "
                "availability changed."
            ),
        )


class ChallengerTimeDMView(discord.ui.View):
    """Restart-safe private offered-time choices for a challenger."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

    async def _challenge_id(self, interaction: discord.Interaction):
        rows = await self.cog.bot.db.fetchall(
            """SELECT c.id FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.challenger_id=? AND c.status='accepted'
                 AND d.proposed_times IS NOT NULL AND d.proposed_times<>''
                 AND d.scheduled_at IS NULL
               ORDER BY c.id DESC LIMIT 2""",
            (interaction.user.id,),
        )
        if len(rows) == 1:
            return int(rows[0]["id"])
        message = (
            "You do not have a challenge waiting for a time choice."
            if not rows
            else "More than one challenge is waiting for a time choice. Staff must resolve the duplicate first."
        )
        await interaction.response.send_message(message)
        return None

    async def _pick(self, interaction: discord.Interaction, index: int) -> None:
        challenge_id = await self._challenge_id(interaction)
        if challenge_id is not None:
            await self.cog.confirm_selected_time(interaction, challenge_id, index)

    @discord.ui.button(
        label="Pick Time 1",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:pick_time_1",
    )
    async def pick_1(self, interaction, _):
        await self._pick(interaction, 0)

    @discord.ui.button(
        label="Pick Time 2",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:pick_time_2",
    )
    async def pick_2(self, interaction, _):
        await self._pick(interaction, 1)

    @discord.ui.button(
        label="Pick Time 3",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:pick_time_3",
    )
    async def pick_3(self, interaction, _):
        await self._pick(interaction, 2)


class LegacyDeclineTimeDMView(discord.ui.View):
    """Handle already-posted decline buttons without exposing one going forward."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Decline Times",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:decline_times",
    )
    async def decline(self, interaction, _):
        rows = await self.cog.bot.db.fetchall(
            """SELECT c.id FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.challenger_id=?
                 AND c.status IN ('accepted','scheduled','live','awaiting_review')
                 AND d.proposed_times IS NOT NULL AND d.proposed_times<>''
               ORDER BY c.id DESC LIMIT 2""",
            (interaction.user.id,),
        )
        if len(rows) != 1:
            await interaction.response.send_message(
                "This old decline control is retired. Open your Live Challenge Card "
                "to continue the current match.",
                ephemeral=True,
            )
            return
        await self.cog.decline_time_options(interaction, int(rows[0]["id"]))


class TeammateConsentDMView(discord.ui.View):
    """Persistent private DM buttons for selected 3v3 teammates."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Accept Spot",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:dm_accept_spot",
    )
    async def accept_spot(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.teammate_response_action(interaction, "accepted")

    @discord.ui.button(
        label="Decline Spot",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:dm_decline_spot",
    )
    async def decline_spot(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.teammate_response_action(interaction, "declined")


class TwoHourCheckInDMView(discord.ui.View):
    """Restart-safe one-action check-in control sent before kickoff."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Check In Now",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:dm_checkin_2h",
    )
    async def check_in_now(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        challenge_id = None
        if interaction.message and interaction.message.embeds:
            title = interaction.message.embeds[0].title or ""
            match = re.search(r"Challenge\s+#(\d+)", title, flags=re.IGNORECASE)
            if match:
                challenge_id = int(match.group(1))
        if challenge_id is None:
            await interaction.response.send_message(
                "I could not identify this match. Open your Live Challenge Card "
                "and press Match Check-In."
            )
            return
        await self.cog.invoke_check_in(interaction, challenge_id)


class LegacyChallengeCenterView(discord.ui.View):
    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog

        # Keep the public Challenge Center calm on mobile.
        # Private/teammate-specific actions still exist through DMs and
        # challenge-specific flows; they do not need to crowd the main hub.
        visible_buttons = {
            "globo:ladder:challenge": {
                "label": "⚔️ Start Challenge",
                "style": discord.ButtonStyle.danger,
                "row": 0,
            },
            "globo:ladder:next": {
                "label": "📍 My Next Step",
                "style": discord.ButtonStyle.success,
                "row": 0,
            },
            "globo:ladder:challenge_card": {
                "label": "🪪 My Live Card",
                "style": discord.ButtonStyle.primary,
                "row": 0,
            },
        }

        for item in list(self.children):
            custom_id = getattr(item, "custom_id", None)
            config = visible_buttons.get(custom_id)
            if config is None:
                self.remove_item(item)
                continue
            item.label = config["label"]
            item.style = config["style"]
            item.row = config["row"]

        self.add_item(
            discord.ui.Button(
                label="Official Top 25",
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
        label="⚔️ 1. Challenge Player",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:challenge",
        row=0,
    )
    async def challenge_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_eligible_opponents(interaction)

    @discord.ui.button(
        label="🪪 My Status",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:mine",
        row=0,
    )
    async def mine_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_my_challenges(interaction)

    @discord.ui.button(
        label="📍 My Next Step",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:next",
        row=0,
    )
    async def next_step_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.my_next_ladder_step(interaction)

    @discord.ui.button(
        label="✅ 2. Respond",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:accept",
        row=0,
    )
    async def accept_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.choose_player_challenge(interaction, "accept")

    @discord.ui.button(
        label="✅ 5. Confirm Spot",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:teammate_accept",
        row=1,
    )
    async def teammate_accept_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.teammate_response_action(interaction, "accepted")

    @discord.ui.button(
        label="❌ Decline Spot",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:teammate_decline",
        row=1,
    )
    async def teammate_decline_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.teammate_response_action(interaction, "declined")

    @discord.ui.button(
        label="🪪 Live Challenge Card",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:challenge_card",
        row=0,
    )
    async def challenge_card_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.show_active_challenge_card(interaction)

    @discord.ui.button(
        label="🏟️ 6. Match Check-In",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:checkin",
        row=2,
    )
    async def checkin_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.choose_player_challenge(interaction, "check in")

    @discord.ui.button(
        label="📨 7. Send Screenshots",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:result",
        row=2,
    )
    async def result_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.choose_player_challenge(interaction, "report")

    @discord.ui.button(
        label="📊 My Rank Card",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:stats",
        row=3,
    )
    async def stats_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_player_stats(interaction, interaction.user, ephemeral=True)

    @discord.ui.button(
        label="👥 3. Pick Squad",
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
        label="🕒 4. Set Match Time",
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
        label="📅 Optional: Availability",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:availability",
        row=4,
    )
    async def availability_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.availability_button_action(interaction)

    @discord.ui.button(
        label="🌡️ Optional: Time Fit",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:ladder:overlap",
        row=4,
    )
    async def overlap_button(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ):
        await self.cog.overlap_button_action(interaction)


class ChallengeCenterView(discord.ui.View):
    """Persistent concierge surface; detailed actions arrive contextually."""

    def __init__(self, cog: "Top25Cog"):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(
            discord.ui.Button(
                label="Official Top 25",
                emoji="🏆",
                style=discord.ButtonStyle.link,
                url=channel_url("rankings_library"),
                row=1,
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Official Rules",
                emoji="📘",
                style=discord.ButtonStyle.link,
                url=channel_url("competition_rules"),
                row=1,
            )
        )

    @discord.ui.button(
        label="Start Challenge",
        emoji="⚔️",
        style=discord.ButtonStyle.danger,
        custom_id="globo:ladder:challenge",
        row=0,
    )
    async def challenge_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_eligible_opponents(interaction)

    @discord.ui.button(
        label="My Next Step",
        emoji="📍",
        style=discord.ButtonStyle.success,
        custom_id="globo:ladder:next",
        row=0,
    )
    async def next_step_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.my_next_ladder_step(interaction)

    @discord.ui.button(
        label="My Live Card",
        emoji="🪪",
        style=discord.ButtonStyle.primary,
        custom_id="globo:ladder:challenge_card",
        row=0,
    )
    async def live_card_button(self, interaction: discord.Interaction, _: discord.ui.Button):
        await self.cog.show_active_challenge_card(interaction)


class LiveChallengeCardActionButton(discord.ui.Button):
    """A persistent button bound to one exact ladder challenge."""

    def __init__(
        self,
        cog: "Top25Cog",
        challenge_id: int,
        action: str,
        *,
        label: str,
        emoji: str,
        style: discord.ButtonStyle,
    ):
        super().__init__(
            label=label,
            emoji=emoji,
            style=style,
            custom_id=f"globo:ladder:live_card:{action}:{challenge_id}",
            row=0,
        )
        self.cog = cog
        self.challenge_id = challenge_id
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        if self.action == "next":
            await self.cog.challenge_card_next_step(
                interaction,
                self.challenge_id,
            )
        elif self.action == "squad":
            await self.cog.challenge_card_squad_action(
                interaction,
                self.challenge_id,
            )
        else:
            await self.cog.challenge_card_time_action(
                interaction,
                self.challenge_id,
            )


class LiveChallengeCardActionView(discord.ui.View):
    """Compact actions that can never jump to a different challenge."""

    def __init__(self, cog: "Top25Cog", challenge_id: int):
        super().__init__(timeout=None)
        self.add_item(
            LiveChallengeCardActionButton(
                cog,
                challenge_id,
                "next",
                label="Continue",
                emoji="\U0001f4cd",
                style=discord.ButtonStyle.success,
            )
        )
        self.add_item(
            LiveChallengeCardActionButton(
                cog,
                challenge_id,
                "squad",
                label="Pick / Replace",
                emoji="\U0001f465",
                style=discord.ButtonStyle.primary,
            )
        )
        self.add_item(
            LiveChallengeCardActionButton(
                cog,
                challenge_id,
                "time",
                label="Match Time",
                emoji="\U0001f552",
                style=discord.ButtonStyle.primary,
            )
        )


class Top25Cog(commands.Cog):
    top25 = app_commands.Group(name="top25", description="Official Top 25 ladder challenge center.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._result_lock = asyncio.Lock()
        self._archive_lock = asyncio.Lock()
        self._availability_lock = asyncio.Lock()
        self._support_claim_lock = asyncio.Lock()
        self._center_boot_refreshed = False
        self._ladder_refresh_last: dict[int, datetime] = {}
        self._ladder_refresh_tasks: dict[int, asyncio.Task] = {}
        self._ladder_refresh_min_seconds = 60

    async def send_player_dm(self, recipient, *args, **kwargs):
        """Send and persist a player DM for automatic 48-hour cleanup."""
        try:
            return await self.bot.db.send_player_dm(
                recipient,
                *args,
                lifetime_hours=48,
                **kwargs,
            )
        except Exception:
            # Preserve delivery if cleanup tracking is temporarily unavailable.
            logging.exception(
                "Could not send and queue a player DM for 48-hour cleanup."
            )
            raise

    async def _visible_player_label(
        self,
        guild: discord.Guild,
        user_id: int,
    ) -> str:
        """Return a readable player name plus mention without relying on friendship."""
        user_id = int(user_id)
        display_name: str | None = None

        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        if member is not None:
            display_name = member.display_name

        if not display_name:
            user = self.bot.get_user(user_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    user = None
            if user is not None:
                display_name = getattr(user, "display_name", None) or user.name

        if not display_name:
            profile = await self.bot.db.fetchone(
                """SELECT rematch_name
                   FROM player_profiles
                   WHERE guild_id=? AND user_id=?
                   LIMIT 1""",
                (guild.id, user_id),
            )
            if profile and profile["rematch_name"]:
                display_name = str(profile["rematch_name"]).strip()

        if not display_name:
            ranking = await self.bot.db.fetchone(
                """SELECT display_name
                   FROM placement_rankings
                   WHERE user_id=? AND display_name IS NOT NULL
                   ORDER BY generated_at DESC,tournament_id DESC
                   LIMIT 1""",
                (user_id,),
            )
            if ranking and ranking["display_name"]:
                display_name = str(ranking["display_name"]).strip()

        if not display_name:
            display_name = f"Player {user_id}"
        safe_name = discord.utils.escape_markdown(display_name)
        return f"**{safe_name}** (<@{user_id}>)"

    async def cleanup_expired_player_dms(self) -> None:
        """Delete due bot-authored DMs without touching player messages."""
        rows = await self.bot.db.fetchall(
            """SELECT channel_id,message_id,user_id
               FROM bot_player_dm_cleanup
               WHERE deleted_at IS NULL AND expires_at<=?
               ORDER BY expires_at,message_id
               LIMIT 50""",
            (utc_now(),),
        )
        for row in rows:
            channel_id = int(row["channel_id"])
            message_id = int(row["message_id"])
            user_id = int(row["user_id"])
            try:
                user = self.bot.get_user(user_id)
                if user is None:
                    user = await self.bot.fetch_user(user_id)
                channel = user.dm_channel or await user.create_dm()
                if int(channel.id) != channel_id:
                    raise RuntimeError("Tracked DM channel no longer matches recipient.")
                message = await channel.fetch_message(message_id)
                await message.delete()
            except discord.NotFound:
                # Already deleted by Discord, staff, or a previous interrupted pass.
                pass
            except (discord.Forbidden, discord.HTTPException, RuntimeError) as exc:
                await self.bot.db.execute(
                    """UPDATE bot_player_dm_cleanup SET last_error=?
                       WHERE channel_id=? AND message_id=?""",
                    (str(exc)[:500], channel_id, message_id),
                )
                continue
            await self.bot.db.execute(
                """UPDATE bot_player_dm_cleanup
                   SET deleted_at=?,last_error=NULL
                   WHERE channel_id=? AND message_id=?""",
                (utc_now(), channel_id, message_id),
            )

    async def cog_load(self) -> None:
        self.bot.add_view(ChallengeCenterView(self))
        self.bot.add_view(TeammateConsentDMView(self))
        self.bot.add_view(TwoHourCheckInDMView(self))
        self.bot.add_view(CaptainReplacementDMView(self))
        self.bot.add_view(DefenderActionDMView(self))
        self.bot.add_view(DefenderTimesDMView(self))
        self.bot.add_view(ChallengerTimeDMView(self))
        self.bot.add_view(LegacyDeclineTimeDMView(self))
        active_cards = await self.bot.db.fetchall(
            """SELECT id FROM challenges
               WHERE status IN (
                   'pending','accepted','scheduled','live',
                   'awaiting_review','overdue'
               )"""
        )
        for row in active_cards:
            self.bot.add_view(
                LiveChallengeCardActionView(self, int(row["id"]))
            )
        support_openings = await self.bot.db.fetchall(
            """SELECT challenge_id,side FROM ladder_support_openings
               WHERE status='open'"""
        )
        for row in support_openings:
            self.bot.add_view(
                ClubSupportClaimView(
                    self,
                    int(row["challenge_id"]),
                    str(row["side"]),
                )
            )
        pending = await self.bot.db.fetchall(
            "SELECT id FROM challenges WHERE status='awaiting_review'"
        )
        for row in pending:
            self.bot.add_view(
                LadderEvidenceReviewView(self, int(row["id"]))
            )
        stale_cards = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,c.status,
                      COALESCE(d.review_note,dc.reason,'Challenge closed.') AS reason,
                      CASE WHEN dc.id IS NULL THEN 0 ELSE 1 END AS decline_used
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               LEFT JOIN ladder_challenge_declines dc ON dc.challenge_id=c.id
               WHERE c.status NOT IN (
                   'pending','accepted','scheduled','live','awaiting_review','overdue'
               )
                 AND d.public_card_channel_id IS NOT NULL
                 AND d.public_card_message_id IS NOT NULL"""
        )
        for row in stale_cards:
            if row["status"] == "void":
                await self.notify_voided_challenge(
                    int(row["guild_id"]),
                    int(row["id"]),
                    reason=str(row["reason"] or "Challenge closed."),
                    decline_used=bool(row["decline_used"]),
                )
            else:
                await self.archive_public_challenge_card(
                    int(row["guild_id"]),
                    int(row["id"]),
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
    def monthly_ladder_key(
        timezone_name: str = "America/New_York",
        now: datetime | None = None,
    ) -> str:
        now = now or datetime.now(ZoneInfo(timezone_name))
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo(timezone_name))
        else:
            now = now.astimezone(ZoneInfo(timezone_name))
        return f"{now:%Y-%m}"

    @staticmethod
    def challenge_window_key(
        timezone_name: str = "America/New_York",
        now: datetime | None = None,
    ) -> str | None:
        """Return the one-use captain window key, or None outside a window."""
        now = now or datetime.now(ZoneInfo(timezone_name))
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo(timezone_name))
        else:
            now = now.astimezone(ZoneInfo(timezone_name))
        if 1 <= now.day <= 7:
            return f"{now:%Y-%m}:week1"
        if 15 <= now.day <= 21:
            return f"{now:%Y-%m}:week3"
        return None

    async def window_participation(
        self,
        guild_id: int,
        user_id: int,
        window_key: str,
    ):
        return await self.bot.db.fetchone(
            """SELECT challenge_id,role,created_at
               FROM ladder_window_participation
               WHERE guild_id=? AND window_key=? AND user_id=?""",
            (guild_id, window_key, user_id),
        )

    async def monthly_defender_declines(
        self,
        guild_id: int,
        defender_id: int,
        month_key: str,
    ) -> int:
        row = await self.bot.db.fetchone(
            """SELECT COUNT(*) count FROM ladder_challenge_declines
               WHERE guild_id=? AND defender_id=? AND month_key=?""",
            (guild_id, defender_id, month_key),
        )
        return int(row["count"] if row else 0)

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

    async def _live_card_row(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ):
        if interaction.guild_id is None:
            return None
        return await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times,d.scheduled_at,d.deadline_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (challenge_id, interaction.guild_id),
        )

    async def _live_card_member(
        self,
        challenge_id: int,
        user_id: int,
    ):
        return await self.bot.db.fetchone(
            """SELECT side,squad_role,response_status
               FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1
               LIMIT 1""",
            (challenge_id, user_id),
        )

    async def challenge_card_time_action(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        """Run scheduling only for the challenge whose card was clicked."""
        row = await self._live_card_row(interaction, challenge_id)
        if not row:
            await interaction.response.send_message(
                "This Challenge Card is no longer available.",
                ephemeral=True,
            )
            return
        user_id = interaction.user.id
        challenger_id = int(row["challenger_id"])
        defender_id = int(row["defender_id"])
        if user_id not in (challenger_id, defender_id):
            await interaction.response.send_message(
                f"Challenge **#{challenge_id}** belongs to <@{challenger_id}> "
                f"and <@{defender_id}>. Its Match Time button cannot open "
                "one of your other challenges.",
                ephemeral=True,
            )
            return
        if row["status"] == "pending":
            if user_id == defender_id:
                await self.accept_challenge(interaction, challenge_id)
            else:
                await interaction.response.send_message(
                    f"Challenge **#{challenge_id}** is waiting for "
                    f"<@{defender_id}> to accept and offer three match times.",
                    ephemeral=True,
                )
            return
        if row["status"] == "accepted":
            await self.schedule_button_action(
                interaction,
                challenge_id=challenge_id,
            )
            return
        if row["scheduled_at"]:
            scheduled = datetime.fromisoformat(row["scheduled_at"])
            await interaction.response.send_message(
                f"Challenge **#{challenge_id}** already has a locked time:\n"
                f"\U0001f552 {self._discord_time_pair(row['scheduled_at'])}\n"
                "Discord shows this in your local timezone.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"Challenge **#{challenge_id}** is currently "
            f"**{str(row['status']).replace('_', ' ').title()}** and cannot "
            "change its match time.",
            ephemeral=True,
        )

    async def challenge_card_squad_action(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        """Open squad management only for the clicked challenge and its captain."""
        row = await self._live_card_row(interaction, challenge_id)
        if not row:
            await interaction.response.send_message(
                "This Challenge Card is no longer available.",
                ephemeral=True,
            )
            return
        if interaction.user.id not in (
            int(row["challenger_id"]),
            int(row["defender_id"]),
        ):
            await interaction.response.send_message(
                "Only the Challenger or Defender captain on this exact card "
                "can pick or replace its squad.",
                ephemeral=True,
            )
            return
        if row["status"] != "accepted" or not row["scheduled_at"]:
            await interaction.response.send_message(
                f"\U0001f552 Challenge **#{challenge_id}** must complete its "
                "Match Time step before either captain can pick teammates.",
                ephemeral=True,
            )
            return
        _, side, starters = await self._replacement_context(
            interaction.user.id,
            challenge_id,
        )
        if side is not None and len(starters) == 1:
            await self.open_replacement_picker(
                interaction,
                challenge_id=challenge_id,
            )
            return
        await self.open_squad_builder(interaction, challenge_id)

    async def challenge_card_next_step(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        """Route a participant inside the exact card they clicked."""
        row = await self._live_card_row(interaction, challenge_id)
        if not row:
            await interaction.response.send_message(
                "This Challenge Card is no longer available.",
                ephemeral=True,
            )
            return
        user_id = interaction.user.id
        is_challenger = user_id == int(row["challenger_id"])
        is_defender = user_id == int(row["defender_id"])
        roster_member = await self._live_card_member(challenge_id, user_id)
        if not is_challenger and not is_defender and not roster_member:
            await interaction.response.send_message(
                f"You are not part of Challenge **#{challenge_id}**. "
                "This card will not redirect you into another match.",
                ephemeral=True,
            )
            return

        if row["status"] == "pending":
            if is_defender:
                await self.accept_challenge(interaction, challenge_id)
            else:
                await interaction.response.send_message(
                    f"Challenge **#{challenge_id}** is waiting for "
                    f"<@{row['defender_id']}> to accept and offer times.",
                    ephemeral=True,
                )
            return

        if row["status"] == "accepted" and not row["scheduled_at"]:
            if is_challenger or is_defender:
                await self.challenge_card_time_action(
                    interaction,
                    challenge_id,
                )
            else:
                await interaction.response.send_message(
                    "The captains must lock this challenge's match time before "
                    "teammate actions open.",
                    ephemeral=True,
                )
            return

        if row["status"] == "accepted" and (is_challenger or is_defender):
            side = "challenger" if is_challenger else "defender"
            squad = await self.bot.db.fetchall(
                """SELECT squad_role,response_status
                   FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND side=? AND active=1
                     AND squad_role IN ('captain','starter')""",
                (challenge_id, side),
            )
            if len(squad) < 3:
                await self.challenge_card_squad_action(
                    interaction,
                    challenge_id,
                )
                return
            pending = [
                member
                for member in squad
                if member["squad_role"] == "starter"
                and member["response_status"] != "accepted"
            ]
            if pending:
                await interaction.response.send_message(
                    f"Challenge **#{challenge_id}** is waiting for "
                    f"**{len(pending)}** selected teammate"
                    f"{'' if len(pending) == 1 else 's'} to respond. "
                    "A decline or expired invite will reopen that captain's spot.",
                    ephemeral=True,
                )
                return

        if roster_member and row["status"] in ("scheduled", "live"):
            if roster_member["response_status"] != "accepted":
                await interaction.response.send_message(
                    embed=discord.Embed(
                        title=f"\u2705 Challenge #{challenge_id} - Confirm Your Spot",
                        description=(
                            "Accept if you can play the locked time, or decline "
                            "so your captain can replace you immediately."
                        ),
                        color=discord.Color.green(),
                    ),
                    view=TeammateConsentDMView(self),
                    ephemeral=True,
                )
                return
            checked = await self.bot.db.fetchone(
                """SELECT 1 FROM ladder_challenge_checkins
                   WHERE challenge_id=? AND user_id=?""",
                (challenge_id, user_id),
            )
            if not checked:
                await self.check_in(interaction, challenge_id)
                return

        if row["status"] in ("live", "overdue") and (
            is_challenger or is_defender
        ):
            await self.show_ladder_submission_instructions(
                interaction,
                challenge_id,
            )
            return

        await interaction.response.send_message(
            embed=await self.challenge_card_embed(
                interaction.guild,
                challenge_id,
            ),
            ephemeral=True,
        )

    async def my_next_ladder_step(self, interaction: discord.Interaction) -> None:
        """Route a player to the single next ladder action they personally need."""
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Open this from inside Globo Sports so I can read your active challenge.",
                ephemeral=True,
            )
            return

        user_id = interaction.user.id
        guild_id = interaction.guild_id

        pending_defender = await self.bot.db.fetchall(
            """SELECT c.id,c.challenger_id,c.defender_id,c.defender_rank,c.status
               FROM challenges c
               WHERE c.guild_id=? AND c.defender_id=? AND c.status='pending'
               ORDER BY c.id""",
            (guild_id, user_id),
        )
        if pending_defender:
            if len(pending_defender) == 1:
                await self.accept_challenge(interaction, int(pending_defender[0]["id"]))
                return
            await self.choose_player_challenge(interaction, "accept")
            return

        active = await self.bot.db.fetchall(
            """SELECT c.id,c.challenger_id,c.defender_id,c.challenger_rank,
                      c.defender_rank,c.status,d.proposed_times,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=? AND c.status IN ('accepted','scheduled','live','overdue')
                 AND (c.challenger_id=? OR c.defender_id=?
                      OR EXISTS (
                          SELECT 1 FROM ladder_challenge_roster_members r
                          WHERE r.challenge_id=c.id AND r.user_id=? AND r.active=1
                      ))
               ORDER BY c.id DESC""",
            (guild_id, user_id, user_id, user_id),
        )

        teammate_pending = await self.bot.db.fetchone(
            """SELECT c.id,c.challenger_id,c.defender_id,r.side,r.squad_role
               FROM challenges c
               JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
               WHERE c.guild_id=? AND c.status IN ('accepted','scheduled','live')
                 AND r.squad_role='starter'
                 AND COALESCE(r.response_status,'pending')='pending'
               ORDER BY c.id DESC LIMIT 1""",
            (user_id, guild_id),
        )
        if teammate_pending:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title=f"✅ Challenge #{teammate_pending['id']} — Confirm Your Spot",
                    description=(
                        "You were selected for a 3v3 squad.\n\n"
                        "Press **Accept Spot** if you can play the locked time. "
                        "Press **Decline Spot** if you cannot make it so your captain can replace you."
                    ),
                    color=discord.Color.green(),
                ),
                view=TeammateConsentDMView(self),
                ephemeral=True,
            )
            return

        for row in active:
            challenge_id = int(row["id"])
            is_defender = user_id == int(row["defender_id"])
            is_challenger = user_id == int(row["challenger_id"])

            if row["status"] == "accepted" and not row["scheduled_at"]:
                if is_defender and not row["proposed_times"]:
                    await self.schedule_button_action(interaction)
                    return
                if is_challenger and row["proposed_times"]:
                    await self.schedule_button_action(interaction)
                    return
                message = (
                    f"🕒 Challenge **#{challenge_id}** is waiting for the defender to offer 3 times."
                    if is_challenger
                    else f"🕒 Challenge **#{challenge_id}** is waiting for the challenger to lock one offered time."
                )
                await interaction.response.send_message(message, ephemeral=True)
                return

            if row["scheduled_at"] and (is_challenger or is_defender):
                side = "challenger" if is_challenger else "defender"
                roster = await self.bot.db.fetchall(
                    """SELECT squad_role,response_status,active
                       FROM ladder_challenge_roster_members
                       WHERE challenge_id=? AND side=? AND active=1""",
                    (challenge_id, side),
                )
                active_starters = [
                    item for item in roster
                    if item["squad_role"] in ("captain", "starter")
                ]
                needs_replacement = any(
                    item["squad_role"] == "starter"
                    and item["response_status"] == "declined"
                    for item in roster
                )
                if len(active_starters) < 3 or needs_replacement:
                    await self.choose_squad_challenge(interaction)
                    return

            if row["status"] in ("scheduled", "live"):
                roster_member = await self.bot.db.fetchone(
                    """SELECT response_status FROM ladder_challenge_roster_members
                       WHERE challenge_id=? AND user_id=? AND active=1""",
                    (challenge_id, user_id),
                )
                if roster_member and roster_member["response_status"] == "accepted":
                    await self.check_in(interaction, challenge_id)
                    return

            if row["status"] in ("live", "overdue") and (is_challenger or is_defender):
                await self.show_ladder_submission_instructions(interaction, challenge_id)
                return

        await interaction.response.send_message(
            embed=discord.Embed(
                title="📍 No Ladder Action Needed",
                description=(
                    "You do not have a challenge waiting on you right now.\n\n"
                    "Use **Start Challenge** if you want to issue a new ladder challenge, "
                    "or **My Live Card** to view your current challenge status."
                ),
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    async def choose_squad_challenge(
        self,
        interaction: discord.Interaction,
    ) -> None:
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.challenger_id,c.defender_id,c.defender_rank,
                      d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=? AND c.status='accepted'
                 AND d.scheduled_at IS NOT NULL
                 AND (c.challenger_id=? OR c.defender_id=?)
               ORDER BY c.id""",
            (
                interaction.guild_id,
                interaction.user.id,
                interaction.user.id,
            ),
        )
        if not rows:
            pending = await self.bot.db.fetchall(
                """SELECT c.id,c.challenger_id,c.defender_id,c.status,d.proposed_times
                   FROM challenges c
                   JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   WHERE c.guild_id=? AND c.status IN ('pending','accepted')
                     AND (c.challenger_id=? OR c.defender_id=?)
                   ORDER BY c.id""",
                (
                    interaction.guild_id,
                    interaction.user.id,
                    interaction.user.id,
                ),
            )
            if pending:
                lines = []
                for item in pending[:5]:
                    if item["status"] == "pending":
                        lines.append(
                            f"**Challenge #{item['id']}** — defender must accept first."
                        )
                    elif interaction.user.id == item["defender_id"] and not item["proposed_times"]:
                        lines.append(
                            f"**Challenge #{item['id']}** — you are the defender. Press **4. Set Match Time** and offer 3 times first."
                        )
                    elif interaction.user.id == item["challenger_id"] and item["proposed_times"]:
                        lines.append(
                            f"**Challenge #{item['id']}** — choose one of the offered times first."
                        )
                    else:
                        lines.append(
                            f"**Challenge #{item['id']}** — waiting for match time to lock before squads."
                        )
                await interaction.response.send_message(
                    (
                        "🕒 Match time comes first. Defender offers 3 times, Challenger locks one, then captains pick squads.\n\n"
                        + "\n".join(lines)
                    ),
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                "You need an accepted challenge with a locked match time before registering a squad. "
                "Defender offers times first, then Challenger locks one.",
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

    async def eligible_squad_player_options(
        self,
        guild: discord.Guild,
        challenge,
        captain_id: int,
    ) -> list[discord.SelectOption]:
        """Return every selectable verified Cardholder with rank context."""
        rank_rows = await self.bot.db.fetchall(
            """SELECT user_id,rank_number
               FROM (
                   SELECT user_id,rank_number,
                          ROW_NUMBER() OVER (
                              PARTITION BY user_id
                              ORDER BY generated_at DESC,tournament_id DESC
                          ) AS row_number
                   FROM placement_rankings
               )
               WHERE row_number=1"""
        )
        rank_by_user = {
            int(item["user_id"]): (
                int(item["rank_number"])
                if item["rank_number"] is not None
                else 26
            )
            for item in rank_rows
        }
        member_pool = await self._complete_ladder_member_pool(
            guild,
            set(rank_by_user),
        )
        other_active = await self.bot.db.fetchall(
            """SELECT DISTINCT r.user_id
               FROM ladder_challenge_roster_members r
               JOIN challenges c ON c.id=r.challenge_id
               WHERE r.active=1 AND r.challenge_id<>?
                 AND c.status IN ('pending','accepted','scheduled','live',
                                  'awaiting_review','overdue')""",
            (int(challenge["id"]),),
        )
        excluded = {int(item["user_id"]) for item in other_active}
        excluded.update(
            (
                int(challenge["challenger_id"]),
                int(challenge["defender_id"]),
            )
        )
        captain_rank = rank_by_user.get(captain_id, 26)
        challenger_side = captain_id == int(challenge["challenger_id"])
        options: list[discord.SelectOption] = []
        for member in sorted(
            member_pool,
            key=lambda item: item.display_name.casefold(),
        ):
            if (
                member.bot
                or member.id in excluded
                or not self._member_has_ladder_roles(member)
            ):
                continue
            player_rank = rank_by_user.get(member.id, 26)
            if challenger_side and not challenger_support_rank_allowed(
                captain_rank,
                player_rank,
            ):
                continue
            rank_label = f"#{player_rank:02d}" if player_rank <= 25 else "UR"
            options.append(
                discord.SelectOption(
                    label=f"{rank_label} • {member.display_name}"[:100],
                    value=str(member.id),
                    description=(
                        f"Official rank #{player_rank}"
                        if player_rank <= 25
                        else "Verified Cardholder • Unranked"
                    )[:100],
                )
            )
        return options

    async def _complete_ladder_member_pool(
        self,
        guild: discord.Guild,
        required_user_ids: set[int],
    ) -> list[discord.Member]:
        """Merge the live member cache with every official ranked competitor."""
        members = {member.id: member for member in guild.members}
        for user_id in sorted(required_user_ids):
            if user_id in members:
                continue
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                continue
            members[member.id] = member
        return list(members.values())

    async def open_squad_builder(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        guild_filter = ""
        params: list[int] = [challenge_id]
        if interaction.guild_id is not None:
            guild_filter = " AND c.guild_id=?"
            params.append(interaction.guild_id)
        row = await self.bot.db.fetchone(
            f"""SELECT c.*,d.scheduled_at,d.proposed_times
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?{guild_filter}""",
            tuple(params),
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
        if not row["scheduled_at"]:
            if interaction.user.id == row["defender_id"] and not row["proposed_times"]:
                message = (
                    "🕒 Offer the three match-time choices first. "
                    "Then the challenger locks one time, and squads open."
                )
            elif interaction.user.id == row["challenger_id"] and row["proposed_times"]:
                message = (
                    "🕒 Choose one of the defender's offered times first. "
                    "Then squads open."
                )
            else:
                message = "🕒 Match time must be locked before squads open."
            await interaction.response.send_message(message, ephemeral=True)
            return

        guild = interaction.guild or self.bot.get_guild(int(row["guild_id"]))
        if guild is None:
            await interaction.response.send_message(
                "I cannot load the Globo Sports server right now. Try again shortly.",
                ephemeral=True,
            )
            return

        side = (
            "Challenger"
            if interaction.user.id == row["challenger_id"]
            else "Defender"
        )
        embed = discord.Embed(
            title=f"👥 Challenge #{challenge_id} — Pick {side} Teammates",
            description=(
                f"**Captain:** {interaction.user.mention}\n"
                "Choose your **two teammates** for this 3v3 challenge.\n\n"
                "Every player must have a Player Card plus the Verified Player "
                "and Cardholder roles. The match time is locked first so selected "
                "teammates know exactly what they are accepting."
            ),
            color=discord.Color.from_rgb(122, 90, 248),
        )
        await interaction.response.send_message(
            content=(
                "**One-screen player search:** tap the selector and type each "
                "teammate's Discord name. The bot checks roles, ranks, duplicate "
                "squads, and active-challenge locks before saving."
            ),
            embed=embed,
            view=SquadBuilderView(
                self,
                challenge_id,
                interaction.user.id,
            ),
            ephemeral=True,
        )

    async def _replacement_context(
        self,
        captain_id: int,
        challenge_id: int | None = None,
    ):
        params: list[int] = [captain_id, captain_id]
        challenge_filter = ""
        if challenge_id is not None:
            challenge_filter = "AND c.id=?"
            params.append(challenge_id)
        rows = await self.bot.db.fetchall(
            f"""SELECT c.id,c.guild_id,c.status,c.challenger_id,c.defender_id,
                       c.challenger_rank,c.defender_rank,d.scheduled_at
                FROM challenges c
                JOIN ladder_challenge_details d ON d.challenge_id=c.id
                WHERE c.status='accepted'
                  AND d.scheduled_at IS NOT NULL
                  AND (c.challenger_id=? OR c.defender_id=?)
                  {challenge_filter}
                ORDER BY c.id DESC""",
            tuple(params),
        )
        for row in rows:
            side = (
                "challenger"
                if captain_id == int(row["challenger_id"])
                else "defender"
            )
            starters = await self.bot.db.fetchall(
                """SELECT user_id,response_status
                   FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND side=? AND squad_role='starter'
                     AND active=1
                   ORDER BY added_at,user_id""",
                (int(row["id"]), side),
            )
            if len(starters) < 2:
                return row, side, starters
        return None, None, []

    async def open_replacement_picker(
        self,
        interaction: discord.Interaction,
        challenge_id: int | None = None,
    ) -> None:
        row, side, starters = await self._replacement_context(
            interaction.user.id,
            challenge_id,
        )
        if row is None or side is None:
            await interaction.response.send_message(
                "You do not currently have an open squad spot to replace."
            )
            return
        expected_side = (
            "challenger"
            if interaction.user.id == int(row["challenger_id"])
            else (
                "defender"
                if interaction.user.id == int(row["defender_id"])
                else None
            )
        )
        if side != expected_side:
            await interaction.response.send_message(
                "This replacement belongs to the opposing squad captain.",
                ephemeral=True,
            )
            return
        if len(starters) != 1:
            await interaction.response.send_message(
                "This squad needs more than one starter. Open the Challenge Hub and "
                "use **Pick Squad** to rebuild both positions safely."
            )
            return

        guild = self.bot.get_guild(int(row["guild_id"]))
        if guild is None:
            await interaction.response.send_message(
                "I cannot load the Globo Sports server right now. Try again shortly."
            )
            return

        active_rows = await self.bot.db.fetchall(
            """SELECT user_id FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1""",
            (int(row["id"]),),
        )
        excluded = {int(item["user_id"]) for item in active_rows}
        excluded.update(
            (int(row["challenger_id"]), int(row["defender_id"]))
        )

        candidates: list[tuple[discord.Member, int]] = []
        rank_rows = await self.bot.db.fetchall(
            """SELECT user_id,rank_number
               FROM (
                   SELECT user_id,rank_number,
                          ROW_NUMBER() OVER (
                              PARTITION BY user_id
                              ORDER BY generated_at DESC,tournament_id DESC
                          ) AS row_number
                   FROM placement_rankings
               )
               WHERE row_number=1"""
        )
        rank_by_user = {
            int(item["user_id"]): (
                int(item["rank_number"])
                if item["rank_number"] is not None
                else 26
            )
            for item in rank_rows
        }
        member_pool = await self._complete_ladder_member_pool(
            guild,
            set(rank_by_user),
        )
        captain_number = rank_by_user.get(interaction.user.id, 26)
        for member in sorted(
            member_pool,
            key=lambda item: item.display_name.casefold(),
        ):
            if (
                member.bot
                or member.id in excluded
                or not self._member_has_ladder_roles(member)
            ):
                continue
            member_number = rank_by_user.get(member.id, 26)
            if side == "challenger" and member_number < captain_number:
                continue
            candidates.append((member, member_number))

        options = [
            discord.SelectOption(
                label=(
                    f"#{rank_number:02d} • {member.display_name}"
                    if rank_number <= 25
                    else f"UR • {member.display_name}"
                )[:100],
                value=str(member.id),
                description=(
                    f"Rank #{rank_number}"
                    if rank_number <= 25
                    else "Unranked"
                ),
                emoji="⚽",
            )
            for member, rank_number in candidates
        ]
        scheduled = datetime.fromisoformat(row["scheduled_at"])
        embed = discord.Embed(
            title=(
                f"👥 Challenge #{row['id']} — Pick Your "
                f"{side.title()} Replacement"
            ),
            description=(
                f"**Captain:** {interaction.user.mention}\n"
                f"**Locked match time:** {self._discord_time_pair(row['scheduled_at'])}\n"
                "🌐 Shown in your local timezone.\n"
                f"**Keeping:** <@{starters[0]['user_id']}>\n\n"
                "Choose one eligible player below. The bot will preserve the accepted "
                "starter, invite the replacement privately, and refresh the Live Card."
            ),
            color=discord.Color.blurple(),
        )
        if not options:
            embed.add_field(
                name="No dropdown candidates found",
                value="Press **Search by Name** and enter an eligible player's exact name.",
                inline=False,
            )
        picker_view = ReplacementPickerView(
            self,
            guild.id,
            int(row["id"]),
            interaction.user.id,
            options,
        )
        await interaction.response.send_message(
            embed=embed,
            view=picker_view,
            ephemeral=True,
        )
        try:
            picker_view.message = await interaction.original_response()
        except discord.HTTPException:
            picker_view.message = None
        await self.bot.db.audit(
            guild.id,
            interaction.user.id,
            "top25.replacement_picker_opened",
            f"challenge={int(row['id'])};side={side};captain={interaction.user.id}",
        )

    async def open_club_support_spot(
        self,
        interaction: discord.Interaction,
        challenge_id: int | None = None,
    ) -> None:
        """Let the affected captain optionally recruit one public support player."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        row, side, starters = await self._replacement_context(
            interaction.user.id,
            challenge_id,
        )
        if row is None or side is None or len(starters) != 1:
            await interaction.followup.send(
                "You do not currently have exactly one open starter spot.",
                ephemeral=True,
            )
            return
        if starters[0]["response_status"] != "accepted":
            await interaction.followup.send(
                "Your remaining starter must accept before public recruitment opens.",
                ephemeral=True,
            )
            return

        guild = self.bot.get_guild(int(row["guild_id"]))
        if guild is None:
            await interaction.followup.send(
                "I cannot load the Globo Sports server right now.",
                ephemeral=True,
            )
            return
        existing = await self.bot.db.fetchone(
            """SELECT channel_id,message_id FROM ladder_support_openings
               WHERE challenge_id=? AND side=? AND status='open'""",
            (int(row["id"]), side),
        )
        if existing:
            if int(existing["channel_id"]) > 0 and int(existing["message_id"]) > 0:
                url = (
                    f"https://discord.com/channels/{guild.id}/"
                    f"{int(existing['channel_id'])}/{int(existing['message_id'])}"
                )
                message = f"Club Support is already open: {url}"
            else:
                message = "The Club Support card is already being prepared."
            await interaction.followup.send(
                message,
                ephemeral=True,
            )
            return

        clubhouse = guild.get_channel(DEFAULT_CLUBHOUSE_CHANNEL_ID)
        if clubhouse is None:
            try:
                clubhouse = await guild.fetch_channel(DEFAULT_CLUBHOUSE_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                clubhouse = None
        if not hasattr(clubhouse, "send"):
            await interaction.followup.send(
                "I cannot access the Clubhouse channel. Staff must restore View Channel, "
                "Send Messages, Embed Links, and Read Message History.",
                ephemeral=True,
            )
            return
        reserved = await self.bot.db.reserve_ladder_support_opening(
            challenge_id=int(row["id"]),
            side=side,
            guild_id=guild.id,
            captain_id=interaction.user.id,
        )
        if not reserved:
            await interaction.followup.send(
                "Club Support is already open for this spot.",
                ephemeral=True,
            )
            return

        scheduled = datetime.fromisoformat(row["scheduled_at"])
        captain_rank = await self.latest_rank(interaction.user.id)
        captain_number = (
            int(captain_rank["rank_number"])
            if captain_rank and captain_rank["rank_number"] is not None
            else 26
        )
        eligibility = (
            f"Verified Cardholder ranked **below #{captain_number}**, or Unranked."
            if side == "challenger"
            else "Any eligible Verified Cardholder."
        )
        embed = discord.Embed(
            title=f"Club Support Needed - Challenge #{int(row['id'])}",
            description=(
                f"{interaction.user.mention} needs **one starter** for the "
                f"**{side.title()} Squad**.\n\n"
                f"**Kickoff:** {self._discord_time_pair(row['scheduled_at'])}\n"
                "🌐 Shown in your local timezone.\n"
                "**Server:** Central\n"
                f"**Eligibility:** {eligibility}\n\n"
                "Press **Apply to Help**, review the locked time, then confirm you can play. "
                "The captain receives the applicant list and chooses who fills the spot."
            ),
            color=discord.Color.from_rgb(122, 90, 248),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(
            text="Globo Sports - Captain-authorized support request - One open spot"
        )
        verified_role = next(
            (
                role
                for role in guild.roles
                if self._member_lookup_key(role.name) == "verified player"
            ),
            None,
        )
        content = (
            f"{verified_role.mention} - a captain requested club support."
            if verified_role
            else "A captain requested club support."
        )
        try:
            message = await clubhouse.send(
                content=content,
                embed=embed,
                view=ClubSupportClaimView(self, int(row["id"]), side),
                allowed_mentions=discord.AllowedMentions(
                    roles=[verified_role] if verified_role else False,
                    users=False,
                    everyone=False,
                ),
            )
        except (discord.Forbidden, discord.HTTPException):
            await self.bot.db.execute(
                """UPDATE ladder_support_openings
                   SET status='closed',closed_at=?
                   WHERE challenge_id=? AND side=? AND status='open'""",
                (utc_now(), int(row["id"]), side),
            )
            await interaction.followup.send(
                "I could not post the Club Support card. Check the bot permissions in "
                "Clubhouse.",
                ephemeral=True,
            )
            return

        await self.bot.db.execute(
            """INSERT INTO ladder_support_openings(
                   challenge_id,side,guild_id,captain_id,channel_id,message_id,
                   status,claimed_by,opened_at,closed_at)
               VALUES(?,?,?,?,?,?,'open',NULL,?,NULL)
               ON CONFLICT(challenge_id,side) DO UPDATE SET
                   guild_id=excluded.guild_id,
                   captain_id=excluded.captain_id,
                   channel_id=excluded.channel_id,
                   message_id=excluded.message_id,
                   status='open',
                   claimed_by=NULL,
                   opened_at=excluded.opened_at,
                   closed_at=NULL""",
            (
                int(row["id"]),
                side,
                guild.id,
                interaction.user.id,
                message.channel.id,
                message.id,
                utc_now(),
            ),
        )
        await self.bot.db.audit(
            guild.id,
            interaction.user.id,
            "top25.club_support_opened",
            (
                f"challenge={int(row['id'])};side={side};"
                f"channel={message.channel.id};message={message.id}"
            ),
        )
        await interaction.followup.send(
            f"Club Support is open: {message.jump_url}",
            ephemeral=True,
        )

    async def preview_club_support_claim(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        side: str,
    ) -> None:
        opening = await self.bot.db.fetchone(
            """SELECT o.status,d.scheduled_at
               FROM ladder_support_openings o
               JOIN ladder_challenge_details d ON d.challenge_id=o.challenge_id
               WHERE o.challenge_id=? AND o.side=?""",
            (challenge_id, side),
        )
        if not opening or opening["status"] != "open":
            await interaction.response.send_message(
                "That support spot has already closed.",
                ephemeral=True,
            )
            return
        if not isinstance(interaction.user, discord.Member) or not self._member_has_ladder_roles(
            interaction.user
        ):
            await interaction.response.send_message(
                "You need both Verified Player and Cardholder before joining.",
                ephemeral=True,
            )
            return
        scheduled = datetime.fromisoformat(opening["scheduled_at"])
        embed = discord.Embed(
            title=f"Confirm Club Support - Challenge #{challenge_id}",
            description=(
                f"**Kickoff:** {self._discord_time_pair(opening['scheduled_at'])}\n"
                "🌐 Shown in your local timezone.\n"
                "**Server:** Central\n\n"
                "Confirm only if you can attend and play the complete Best-of-3. "
                "Your eligibility is checked again before the spot is awarded."
            ),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=ClubSupportConfirmView(
                self,
                challenge_id,
                side,
                interaction.user.id,
            ),
            ephemeral=True,
        )

    async def _edit_club_support_card(
        self,
        guild: discord.Guild,
        challenge_id: int,
        side: str,
        *,
        title: str,
        description: str,
        color: discord.Color,
    ) -> None:
        opening = await self.bot.db.fetchone(
            """SELECT channel_id,message_id FROM ladder_support_openings
               WHERE challenge_id=? AND side=?""",
            (challenge_id, side),
        )
        if not opening:
            return
        channel = guild.get_channel(int(opening["channel_id"]))
        if channel is None:
            try:
                channel = await guild.fetch_channel(int(opening["channel_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        if not hasattr(channel, "fetch_message"):
            return
        try:
            message = await channel.fetch_message(int(opening["message_id"]))
            await message.edit(
                content=None,
                embed=discord.Embed(
                    title=title,
                    description=description,
                    color=color,
                    timestamp=datetime.now(timezone.utc),
                ),
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return

    async def close_club_support_opening(
        self,
        guild: discord.Guild,
        challenge_id: int,
        side: str,
        *,
        reason: str,
    ) -> None:
        opening = await self.bot.db.fetchone(
            """SELECT status FROM ladder_support_openings
               WHERE challenge_id=? AND side=?""",
            (challenge_id, side),
        )
        if not opening or opening["status"] != "open":
            return
        await self.bot.db.execute(
            """UPDATE ladder_support_openings
               SET status='closed',closed_at=?
               WHERE challenge_id=? AND side=? AND status='open'""",
            (utc_now(), challenge_id, side),
        )
        await self._edit_club_support_card(
            guild,
            challenge_id,
            side,
            title=f"Club Support Closed - Challenge #{challenge_id}",
            description=reason,
            color=discord.Color.dark_grey(),
        )

    async def _delete_club_support_card(
        self,
        guild: discord.Guild,
        challenge_id: int,
        side: str,
    ) -> None:
        """Remove a finished public recruitment card without losing its audit row."""
        opening = await self.bot.db.fetchone(
            """SELECT channel_id,message_id FROM ladder_support_openings
               WHERE challenge_id=? AND side=?""",
            (challenge_id, side),
        )
        if (
            not opening
            or int(opening["channel_id"] or 0) <= 0
            or int(opening["message_id"] or 0) <= 0
        ):
            return
        channel = guild.get_channel(int(opening["channel_id"]))
        if channel is None:
            try:
                channel = await guild.fetch_channel(int(opening["channel_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if channel is not None and hasattr(channel, "fetch_message"):
            try:
                message = await channel.fetch_message(int(opening["message_id"]))
                await message.delete()
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException):
                return
        await self.bot.db.execute(
            """UPDATE ladder_support_openings
               SET channel_id=0,message_id=0
               WHERE challenge_id=? AND side=?""",
            (challenge_id, side),
        )

    async def claim_club_support_spot(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        side: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "Open the Clubhouse support card inside Globo Sports.",
                ephemeral=True,
            )
            return
        member = interaction.user
        if not self._member_has_ladder_roles(member):
            await interaction.followup.send(
                "You need both Verified Player and Cardholder before joining.",
                ephemeral=True,
            )
            return

        async with self._support_claim_lock:
            opening = await self.bot.db.fetchone(
                """SELECT o.*,c.challenger_id,c.defender_id,c.challenger_rank,
                          c.defender_rank,d.scheduled_at
                   FROM ladder_support_openings o
                   JOIN challenges c ON c.id=o.challenge_id
                   JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   WHERE o.challenge_id=? AND o.side=?""",
                (challenge_id, side),
            )
            if not opening or opening["status"] != "open":
                await interaction.followup.send(
                    "That spot was already filled or closed.",
                    ephemeral=True,
                )
                return
            scheduled = datetime.fromisoformat(opening["scheduled_at"]).astimezone(
                timezone.utc
            )
            if scheduled <= datetime.now(timezone.utc):
                await interaction.followup.send(
                    "That match time has already arrived.",
                    ephemeral=True,
                )
                return
            if side == "challenger":
                claimant_rank = await self.latest_rank(member.id)
                claimant_number = (
                    int(claimant_rank["rank_number"])
                    if claimant_rank and claimant_rank["rank_number"] is not None
                    else 26
                )
                challenger_number = int(opening["challenger_rank"])
                if not challenger_support_rank_allowed(
                    challenger_number,
                    claimant_number,
                ):
                    await interaction.followup.send(
                        f"You are ranked **#{claimant_number}**. Challenger support "
                        f"must rank below **#{challenger_number}** or be Unranked.",
                        ephemeral=True,
                    )
                    return

            other_matches = await self.bot.db.fetchall(
                """SELECT c.id,d.scheduled_at
                   FROM ladder_challenge_roster_members r
                   JOIN challenges c ON c.id=r.challenge_id
                   JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   WHERE r.user_id=? AND r.active=1 AND c.id<>?
                     AND c.status IN ('accepted','scheduled','live')
                     AND d.scheduled_at IS NOT NULL""",
                (member.id, challenge_id),
            )
            for other in other_matches:
                try:
                    other_time = datetime.fromisoformat(
                        other["scheduled_at"]
                    ).astimezone(timezone.utc)
                except (TypeError, ValueError):
                    continue
                if abs((other_time - scheduled).total_seconds()) < 2 * 60 * 60:
                    await interaction.followup.send(
                        f"Challenge **#{int(other['id'])}** overlaps this kickoff. "
                        "You cannot hold two support spots within two hours.",
                        ephemeral=True,
                    )
                    return

            captain_id = int(opening["captain_id"])
            applicant_key = (
                f"ladder_support_applicants:{challenge_id}:{side}"
            )
            raw_applicants = await self.bot.db.get_setting(
                interaction.guild.id,
                applicant_key,
            )
            applicant_ids = (
                [int(item) for item in json.loads(raw_applicants)]
                if raw_applicants
                else []
            )
            if member.id not in applicant_ids:
                applicant_ids.append(member.id)
            await self.bot.db.set_setting(
                interaction.guild.id,
                applicant_key,
                json.dumps(applicant_ids),
            )

        applicant_label = await self._visible_player_label(
            interaction.guild,
            member.id,
        )
        applicant_lines = [
            f"• <@{user_id}>"
            for user_id in applicant_ids[-10:]
        ]
        await self._edit_club_support_card(
            interaction.guild,
            challenge_id,
            side,
            title=f"Club Support Applicants - Challenge #{challenge_id}",
            description=(
                f"{len(applicant_ids)} player(s) have applied for the "
                f"**{side.title()} Squad** support spot.\n\n"
                + "\n".join(applicant_lines)
                + "\n\nThe captain chooses who gets the spot."
            ),
            color=discord.Color.blurple(),
        )
        captain = interaction.guild.get_member(captain_id)
        if captain is None:
            try:
                captain = await interaction.guild.fetch_member(captain_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                captain = None
        captain_embed = discord.Embed(
            title=f"Challenge #{challenge_id} - Club Support Applicant",
            description=(
                f"{applicant_label} applied for your **{side.title()} Squad** open spot.\n"
                f"**Kickoff:** {self._discord_time_pair(scheduled.isoformat())}\n"
                "🌐 Shown in your local timezone.\n\n"
                "Use the selector below to choose the player you want. The spot is "
                "not filled until the captain chooses."
            ),
            color=discord.Color.blurple(),
        )
        if captain is not None:
            try:
                await self.send_player_dm(
                    captain,
                    embed=captain_embed,
                    view=ClubSupportApplicantChoiceView(
                        self,
                        challenge_id,
                        side,
                        captain_id,
                    ),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        try:
            await self.send_player_dm(member,
                embed=discord.Embed(
                    title=f"Challenge #{challenge_id} - Application Sent",
                    description=(
                        f"You applied for the **{side.title()} Squad** support spot.\n"
                        f"**Kickoff:** {self._discord_time_pair(scheduled.isoformat())}\n"
                        "🌐 Shown in your local timezone.\n"
                        "**Server:** Central\n\n"
                        "The captain chooses who fills the spot. Watch for a follow-up DM."
                    ),
                    color=discord.Color.blurple(),
                )
            )
        except (discord.Forbidden, discord.HTTPException):
            pass
        await self.bot.db.audit(
            interaction.guild.id,
            member.id,
            "top25.club_support_applied",
            (
                f"challenge={challenge_id};side={side};captain={captain_id};"
                f"applicant={member.id}"
            ),
        )
        await self.refresh_public_challenge_card(
            interaction.guild.id,
            challenge_id,
        )
        await interaction.followup.send(
            f"✅ Application sent for Challenge **#{challenge_id}**. The captain "
            "will choose who fills the spot.",
            ephemeral=True,
        )

    async def captain_choose_club_support_applicant(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        side: str,
        applicant_id: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        opening = await self.bot.db.fetchone(
            """SELECT o.guild_id,o.captain_id,o.status,d.scheduled_at
               FROM ladder_support_openings o
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=o.challenge_id
               WHERE o.challenge_id=? AND o.side=?""",
            (challenge_id, side),
        )
        if not opening:
            await interaction.followup.send(
                "That Club Support spot is no longer open.",
                ephemeral=True,
            )
            return
        guild_id = int(opening["guild_id"])
        captain_id = int(opening["captain_id"])
        guild = interaction.guild or self.bot.get_guild(guild_id)
        is_captain = interaction.user.id == captain_id
        is_staff = False
        if interaction.guild is not None:
            is_staff = await require_staff(interaction, silent=True)
        if not is_captain and not is_staff:
            await interaction.followup.send(
                "Only the affected captain or staff can choose this applicant.",
                ephemeral=True,
            )
            return
        if str(opening["status"]) != "open":
            await interaction.followup.send(
                "That Club Support spot has already been filled or closed.",
                ephemeral=True,
            )
            return
        applicant_key = f"ladder_support_applicants:{challenge_id}:{side}"
        raw_applicants = await self.bot.db.get_setting(
            guild_id,
            applicant_key,
        )
        applicant_ids = (
            [int(item) for item in json.loads(raw_applicants)]
            if raw_applicants
            else []
        )
        if applicant_id not in applicant_ids:
            await interaction.followup.send(
                "That player has not applied for this Club Support spot yet.",
                ephemeral=True,
            )
            return
        try:
            _, preserved_id = await self.bot.db.claim_ladder_support_spot(
                challenge_id=challenge_id,
                side=side,
                claimant_id=applicant_id,
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        if guild is None:
            await interaction.followup.send(
                "The applicant was chosen, but I could not refresh Discord messages because the server was not cached. Use the live card refresh command.",
                ephemeral=True,
            )
            return
        scheduled_at = opening["scheduled_at"] if opening else None
        applicant = guild.get_member(applicant_id)
        if applicant is None:
            try:
                applicant = await guild.fetch_member(applicant_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                applicant = None
        joined_label = await self._visible_player_label(guild, applicant_id)
        preserved_label = await self._visible_player_label(guild, preserved_id)
        await self._edit_club_support_card(
            guild,
            challenge_id,
            side,
            title=f"Club Support Filled - Challenge #{challenge_id}",
            description=(
                f"{joined_label} was chosen for the **{side.title()} Squad**.\n"
                f"{preserved_label} remains confirmed.\n"
                + (
                    f"Kickoff: {self._discord_time_pair(scheduled_at)}\n"
                    "🌐 Shown in your local timezone.\n\n"
                    if scheduled_at
                    else ""
                )
                + "Captain-selected support spot filled."
            ),
            color=discord.Color.green(),
        )
        if applicant is not None:
            try:
                await self.send_player_dm(
                    applicant,
                    embed=discord.Embed(
                        title=f"Challenge #{challenge_id} - You Are In",
                        description=(
                            f"You were chosen for the **{side.title()} Squad**.\n"
                            + (
                                f"**Kickoff:** {self._discord_time_pair(scheduled_at)}\n"
                                "🌐 Shown in your local timezone.\n"
                                if scheduled_at
                                else ""
                            )
                            + "**Server:** Central"
                        ),
                        color=discord.Color.green(),
                    ),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        await self.bot.db.audit(
            guild_id,
            interaction.user.id,
            "top25.club_support_chosen",
            f"challenge={challenge_id};side={side};applicant={applicant_id}",
        )
        await self.refresh_public_challenge_card(guild_id, challenge_id)
        await interaction.followup.send(
            f"✅ {joined_label} was chosen for Challenge **#{challenge_id}**.",
            ephemeral=True,
        )

    async def replace_missing_starter(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        captain_id: int,
        replacement_id: int,
    ) -> None:
        if interaction.user.id != captain_id:
            await interaction.response.send_message(
                "Only the affected squad captain can choose this replacement."
            )
            return
        await interaction.response.defer(thinking=True)
        row, side, starters = await self._replacement_context(
            captain_id,
            challenge_id,
        )
        if row is None or side is None:
            await interaction.followup.send(
                "That replacement spot is already filled or the challenge is closed."
            )
            return
        if len(starters) != 1:
            await interaction.followup.send(
                "This squad no longer has exactly one open starter spot. Use the full "
                "**Pick Squad** panel so no accepted player is overwritten."
            )
            return

        guild = self.bot.get_guild(int(row["guild_id"]))
        if guild is None:
            await interaction.followup.send(
                "I cannot load the Globo Sports server right now."
            )
            return
        replacement = guild.get_member(replacement_id)
        if replacement is None:
            try:
                replacement = await guild.fetch_member(replacement_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                replacement = None
        if replacement is None or replacement.bot:
            await interaction.followup.send(
                "That replacement is not a current Globo Sports player."
            )
            return

        if not self._member_has_ladder_roles(replacement):
            await interaction.followup.send(
                f"{replacement.mention} needs both **Verified Player** and "
                "**Cardholder** before joining this squad."
            )
            return
        active = await self.bot.db.fetchone(
            """SELECT side FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (challenge_id, replacement.id),
        )
        if active:
            await interaction.followup.send(
                f"{replacement.mention} is already on the {active['side']} squad."
            )
            return
        if replacement.id in (
            int(row["challenger_id"]),
            int(row["defender_id"]),
        ):
            await interaction.followup.send(
                "The opposing captain cannot be selected as a teammate."
            )
            return

        rehearsal_active, rehearsal_allowed, _ = await self._rehearsal_access(
            guild.id,
            captain_id,
            int(starters[0]["user_id"]),
            replacement.id,
        )
        if rehearsal_active and not rehearsal_allowed:
            await interaction.followup.send(
                "🧪 Every rehearsal squad member must be one of the selected test players."
            )
            return

        if side == "challenger":
            captain_rank = await self.latest_rank(captain_id)
            captain_number = (
                int(captain_rank["rank_number"])
                if captain_rank and captain_rank["rank_number"] is not None
                else 26
            )
            replacement_rank = await self.latest_rank(replacement.id)
            replacement_number = (
                int(replacement_rank["rank_number"])
                if replacement_rank
                and replacement_rank["rank_number"] is not None
                else 26
            )
            if not challenger_support_rank_allowed(
                captain_number,
                replacement_number,
            ):
                await interaction.followup.send(
                    f"❌ {replacement.mention} is ranked **#{replacement_number}**, "
                    "but Challenger teammates must rank strictly below the "
                    "Challenger or be Unranked."
                )
                return

        remaining_id = int(starters[0]["user_id"])
        try:
            await self.bot.db.replace_ladder_squad(
                challenge_id=challenge_id,
                side=side,
                captain_id=captain_id,
                starter_ids=(remaining_id, replacement.id),
                substitute_id=None,
                actor_id=captain_id,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}")
            return

        captain = guild.get_member(captain_id)
        if captain is None:
            try:
                captain = await guild.fetch_member(captain_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                captain = None
        if captain is None:
            await interaction.followup.send(
                "The squad was updated, but I could not load the captain account."
            )
            return

        dm_summary = await self.send_teammate_consent_dms(
            guild,
            challenge_id,
            side,
            captain,
            [replacement],
        )
        await self.bot.db.audit(
            guild.id,
            captain_id,
            "top25.replacement_selected",
            (
                f"challenge={challenge_id};side={side};"
                f"kept={remaining_id};replacement={replacement.id}"
            ),
        )
        await self.post_case_update(
            guild.id,
            challenge_id,
            "👥 Replacement Player Selected",
            (
                f"**Captain:** {captain.mention}\n"
                f"**Kept starter:** <@{remaining_id}>\n"
                f"**Replacement invited:** {replacement.mention}\n\n"
                f"{dm_summary}"
            ),
            discord.Color.blurple(),
        )
        await self.close_club_support_opening(
            guild,
            challenge_id,
            side,
            reason=(
                f"{replacement.mention} was selected privately by the captain. "
                "The public opening is closed while that invitation is pending."
            ),
        )
        await self.refresh_public_challenge_card(guild.id, challenge_id)
        try:
            await interaction.edit_original_response(
                content=(
                    f"✅ {replacement.mention} was invited to the **{side.title()}** "
                    "squad. This replacement picker is now closed."
                ),
                embed=None,
                view=None,
            )
        except (discord.NotFound, discord.HTTPException):
            pass
        await interaction.followup.send(
            embed=discord.Embed(
                title="✅ Replacement Invitation Sent",
                description=(
                    f"{replacement.mention} was added to Challenge **#{challenge_id}**.\n"
                    "They received the locked time with **Accept Spot** and "
                    "**Decline Spot** buttons. The Live Card updates automatically."
                ),
                color=discord.Color.green(),
            )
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

    @staticmethod
    def _member_lookup_key(value: str | None) -> str:
        return " ".join(
            re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).split()
        )

    async def resolve_ladder_squad_members(
        self,
        guild: discord.Guild,
        raw_values: list[str],
    ) -> tuple[list[discord.Member], str | None]:
        resolved: list[discord.Member] = []
        for raw in raw_values:
            cleaned = raw.strip()
            if not cleaned:
                return [], "Enter two teammate names, mentions, or Discord IDs."

            member: discord.Member | None = None
            user_id = parse_user_id(cleaned)
            if user_id is not None:
                member = guild.get_member(user_id)
                if member is None:
                    try:
                        member = await guild.fetch_member(user_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        member = None
            else:
                needle = self._member_lookup_key(cleaned.lstrip("@"))
                matches = [
                    candidate
                    for candidate in guild.members
                    if needle
                    and needle
                    in {
                        self._member_lookup_key(candidate.display_name),
                        self._member_lookup_key(candidate.name),
                        self._member_lookup_key(candidate.global_name),
                    }
                ]
                if len(matches) == 1:
                    member = matches[0]
                elif len(matches) > 1:
                    names = ", ".join(m.display_name for m in matches[:5])
                    return [], (
                        f"More than one member matches **{cleaned}**: {names}. "
                        "Use the exact Discord ID or @mention instead."
                    )
                else:
                    try:
                        queried = await guild.query_members(
                            query=cleaned.lstrip("@"),
                            limit=100,
                            cache=True,
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        queried = []
                    remote_matches = [
                        candidate
                        for candidate in queried
                        if needle
                        in {
                            self._member_lookup_key(candidate.display_name),
                            self._member_lookup_key(candidate.name),
                            self._member_lookup_key(candidate.global_name),
                        }
                    ]
                    if len(remote_matches) == 1:
                        member = remote_matches[0]
                    elif len(remote_matches) > 1:
                        names = ", ".join(
                            candidate.display_name
                            for candidate in remote_matches[:5]
                        )
                        return [], (
                            f"More than one member matches **{cleaned}**: {names}. "
                            "Use the exact Discord ID or @mention instead."
                        )

            if member is None:
                return [], (
                    f"I could not find **{cleaned}**. Use an @mention or copy "
                    "their Discord user ID for the safest match."
                )
            resolved.append(member)

        if len({member.id for member in resolved}) != len(resolved):
            return [], "Choose two different teammates."
        return resolved, None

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
            """SELECT side,squad_role,user_id,response_status FROM ladder_challenge_roster_members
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

        unaccepted = [
            row for row in starters
            if row["response_status"] != "accepted"
        ]
        if unaccepted:
            return "Every selected teammate must accept their squad spot before this step."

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
            # The official Discord roles are the access authority. Older published
            # cards may predate the player_profiles link migration, so requiring a
            # database URL here incorrectly blocks legitimate legacy Cardholders.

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
            if not challenger_support_rank_allowed(
                captain_number,
                support_number,
            ):
                captain_label = f"#{captain_number}" if captain_number <= 25 else "Unranked"
                return (
                    f"<@{row['user_id']}> is ranked #{support_number}; Challenger "
                    f"support must rank below {captain_label} or be Unranked."
                )
        return None



    async def _reset_ladder_scheduling_after_roster_change(
        self,
        guild_id: int,
        challenge_id: int,
        actor_id: int,
    ) -> None:
        """Clear pre-match timing artifacts whenever a squad changes."""
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details
               SET proposed_times=?,scheduled_at=NULL
               WHERE challenge_id=?""",
            ("[]", challenge_id),
        )
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_availability WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_checkins WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            "DELETE FROM guild_settings WHERE guild_id=? AND setting_key LIKE ?",
            (guild_id, f"ladder_nudge:{challenge_id}:%"),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads
               SET locked_at=NULL,updated_by=?,updated_at=?
               WHERE challenge_id=?""",
            (actor_id, utc_now(), challenge_id),
        )

    async def _challenge_consent_status(
        self,
        challenge_id: int,
    ) -> dict[str, object]:
        rows = await self.bot.db.fetchall(
            """SELECT side,squad_role,user_id,response_status,active
               FROM ladder_challenge_roster_members
               WHERE challenge_id=?
               ORDER BY side,
                   CASE squad_role WHEN 'captain' THEN 0 WHEN 'starter' THEN 1 ELSE 2 END,
                   user_id""",
            (challenge_id,),
        )
        active_starters = [
            row for row in rows
            if int(row["active"] or 0) == 1
            and row["squad_role"] in ("captain", "starter")
        ]
        ready = (
            len(active_starters) == 6
            and all(row["response_status"] == "accepted" for row in active_starters)
        )
        pending = [
            int(row["user_id"]) for row in active_starters
            if row["response_status"] != "accepted"
        ]
        declined = [
            int(row["user_id"]) for row in rows
            if row["response_status"] == "declined"
        ]
        return {
            "rows": rows,
            "ready": ready,
            "pending": pending,
            "declined": declined,
            "active_starter_count": len(active_starters),
        }

    @staticmethod
    def _consent_icon(row) -> str:
        if int(row["active"] or 0) == 0 or row["response_status"] == "declined":
            keys = row.keys() if hasattr(row, "keys") else ()
            reason = (
                str(row["response_reason"] or "").strip().lower()
                if "response_reason" in keys
                else ""
            )
            if reason == "expired":
                return "⌛ Expired"
            if reason == "released":
                return "🔁 Released"
            return "❌ Declined"
        if row["response_status"] == "accepted":
            return "✅ Accepted"
        return "⏳ Pending"

    @staticmethod
    def _discord_time(value: str | None, style: str = "F") -> str:
        if not value:
            return "Not set"
        try:
            parsed = datetime.fromisoformat(str(value))
            return f"<t:{int(parsed.timestamp())}:{style}>"
        except (TypeError, ValueError, OSError):
            return str(value)

    @classmethod
    def _discord_time_pair(cls, value: str | None) -> str:
        """Render one instant in each viewer's local timezone plus countdown."""
        absolute = cls._discord_time(value, "F")
        if absolute == "Not set" or not absolute.startswith("<t:"):
            return absolute
        return f"{absolute} • {cls._discord_time(value, 'R')}"

    @staticmethod
    def _status_label(status: str) -> str:
        labels = {
            "pending": "🟡 Pending Acceptance",
            "accepted": "🔵 Accepted / Scheduling",
            "scheduled": "🟢 Scheduled",
            "live": "🔴 Live",
            "awaiting_review": "📸 Awaiting Staff Review",
            "overdue": "⚠️ Overdue",
            "completed": "✅ Completed",
            "void": "🚫 Voided",
            "rejected": "❌ Rejected",
        }
        return labels.get(str(status), str(status).replace("_", " ").title())

    async def challenge_card_embed(
        self,
        guild: discord.Guild,
        challenge_id: int,
    ) -> discord.Embed:
        challenge = await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times,d.scheduled_at,d.deadline_at
               FROM challenges c
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (challenge_id, guild.id),
        )
        if not challenge:
            return discord.Embed(
                title="🪪 Challenge Card",
                description="Challenge not found.",
                color=discord.Color.red(),
            )

        consent = await self._challenge_consent_status(challenge_id)
        rows = consent["rows"]
        status = str(challenge["status"])
        challenger_id = int(challenge["challenger_id"])
        defender_id = int(challenge["defender_id"])
        visible_ids = {challenger_id, defender_id}
        visible_ids.update(
            int(row["user_id"])
            for row in rows
            if int(row["active"] or 0) == 1
        )
        player_labels = {
            user_id: await self._visible_player_label(guild, user_id)
            for user_id in sorted(visible_ids)
        }

        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?",
            (guild.id,),
        )
        timezone_name = (
            settings["timezone"]
            if settings and settings["timezone"]
            else "America/New_York"
        )
        month_key = self.monthly_ladder_key(timezone_name)
        defender_declines = await self.monthly_defender_declines(
            guild.id,
            defender_id,
            month_key,
        )

        active_starter_ids = [
            int(row["user_id"])
            for row in rows
            if int(row["active"] or 0) == 1
            and row["squad_role"] in ("captain", "starter")
        ]
        if active_starter_ids:
            placeholders = ",".join("?" for _ in active_starter_ids)
            checked_rows = await self.bot.db.fetchall(
                f"""SELECT user_id FROM ladder_challenge_checkins
                    WHERE challenge_id=? AND user_id IN ({placeholders})""",
                (challenge_id, *active_starter_ids),
            )
            checked_ids = {int(row["user_id"]) for row in checked_rows}
        else:
            checked_ids = set()

        evidence = await self.bot.db.fetchone(
            """SELECT
                   COUNT(*) total,
                   SUM(CASE WHEN status='pending' AND active=1 THEN 1 ELSE 0 END) pending,
                   SUM(CASE WHEN status='approved' THEN 1 ELSE 0 END) approved,
                   SUM(CASE WHEN status IN ('rejected','void') THEN 1 ELSE 0 END) closed
               FROM ladder_evidence_packages
               WHERE challenge_id=?""",
            (challenge_id,),
        )

        def roster_lines(side: str, captain_id: int) -> str:
            # Show only the squad that will actually play. Replaced/declined
            # rows remain stored for audit history, but are not active members.
            side_rows = [
                row
                for row in rows
                if row["side"] == side and int(row["active"] or 0) == 1
            ]
            if not side_rows:
                return (
                    f"👑 Captain: {player_labels[captain_id]} — ✅ Accepted\n"
                    "⚽ Starter: open\n"
                    "⚽ Starter: open"
                )
            lines = []
            for row in side_rows:
                active = int(row["active"] or 0) == 1
                user_id = int(row["user_id"])
                if row["squad_role"] == "captain":
                    role = "👑 Captain"
                elif row["squad_role"] == "substitute":
                    role = "🔁 Substitute"
                else:
                    role = "⚽ Starter"
                check = " · 🟢 checked in" if user_id in checked_ids else ""
                inactive = " · inactive" if not active else ""
                lines.append(
                    f"{role}: {player_labels[user_id]} — "
                    f"{self._consent_icon(row)}{check}{inactive}"
                )
            active_starters = [
                row for row in side_rows
                if int(row["active"] or 0) == 1
                and row["squad_role"] in ("captain", "starter")
            ]
            missing = 3 - len(active_starters)
            if missing > 0:
                side_label = "Challenger" if side == "challenger" else "Defender"
                lines.append(
                    f"🚨 Replacement needed: **{side_label} captain must pick {missing} starter"
                    f"{'' if missing == 1 else 's'}**"
                )
            return "\n".join(lines)[:1024]

        proposed_times = []
        if challenge["proposed_times"]:
            try:
                payload = json.loads(challenge["proposed_times"])
                proposed_times = payload.get("options", [])
            except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
                proposed_times = []
        if proposed_times:
            time_lines = "\n".join(
                f"**{index}.** {self._discord_time_pair(option.get('scheduled_at'))}"
                for index, option in enumerate(proposed_times[:3], 1)
            )
        else:
            time_lines = "No offered times yet."

        if status == "pending":
            next_step = "Defender must press **Accept Challenge** or use their monthly decline."
            color = discord.Color.orange()
        elif status == "accepted" and consent["declined"]:
            next_step = "A teammate declined. The affected captain must press **Pick Squad** and replace that spot."
            color = discord.Color.red()
        elif status == "accepted" and not challenge["proposed_times"]:
            next_step = "Defender must offer **3 match times** before anyone picks teammates."
            color = discord.Color.blurple()
        elif status == "accepted" and not challenge["scheduled_at"]:
            next_step = "Challenger must choose **1 offered time**. The accepted challenge is now binding."
            color = discord.Color.blurple()
        elif status == "accepted" and not consent["ready"]:
            next_step = "Captains pick or adjust squads. Each selected teammate accepts once by DM; accepted players are never asked twice."
            color = discord.Color.orange()
        elif status == "accepted" and consent["ready"]:
            next_step = "All six players accepted. Bot can lock the match into scheduled status."
            color = discord.Color.green()
        elif status == "scheduled":
            next_step = "Match is scheduled. Players check in before kickoff."
            color = discord.Color.green()
        elif status == "live":
            next_step = "Match is live. Upload 2–3 scoreboard screenshots after the Best-of-3."
            color = discord.Color.red()
        elif status == "awaiting_review":
            next_step = "Staff reviews the screenshot package. Ranks update only after approval."
            color = discord.Color.gold()
        elif status == "overdue":
            next_step = "Challenge is overdue. Staff/no-show automation decides the outcome."
            color = discord.Color.red()
        else:
            next_step = "Challenge is closed."
            color = discord.Color.dark_grey()

        embed = discord.Embed(
            title=f"🪪 CHALLENGE #{challenge_id} — LIVE CONTROL CARD",
            description=(
                f"{rank_badge(int(challenge['challenger_rank']))} "
                f"{player_labels[challenger_id]} challenges "
                f"{rank_badge(int(challenge['defender_rank']))} "
                f"{player_labels[defender_id]}\n"
                f"**Status:** {self._status_label(status)}\n"
                f"**Next action:** {next_step}"
            ),
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="🛡️ Defender Monthly Responsibility",
            value=(
                f"Declines used this month: **{defender_declines}/1**\n"
                + (
                    "🔒 Next valid challenge must be accepted unless staff grants an emergency exception."
                    if defender_declines >= 1
                    else "✅ Defender may decline this challenge once this month."
                )
            ),
            inline=False,
        )
        embed.add_field(
            name="🕒 Match Time — Shown in Your Timezone",
            value=(
                f"**Locked time:** {self._discord_time_pair(challenge['scheduled_at'])}\n"
                f"**Offered times:**\n{time_lines}"
            )[:1024],
            inline=False,
        )
        embed.add_field(
            name="⚔️ Challenger Squad",
            value=roster_lines("challenger", challenger_id),
            inline=False,
        )
        embed.add_field(
            name="🛡️ Defender Squad",
            value=roster_lines("defender", defender_id),
            inline=False,
        )
        embed.add_field(
            name="✅ Check-In",
            value=f"Accepted starters checked in: **{len(checked_ids)}/6**",
            inline=True,
        )
        embed.add_field(
            name="📸 Evidence",
            value=(
                f"Packages: **{int(evidence['total'] or 0)}**\n"
                f"Pending: **{int(evidence['pending'] or 0)}** · "
                f"Approved: **{int(evidence['approved'] or 0)}**"
            ),
            inline=True,
        )
        if challenge["deadline_at"]:
            embed.add_field(
                name="⏳ Deadline",
                value=self._discord_time_pair(challenge["deadline_at"]),
                inline=True,
            )
        embed.set_footer(
            text=(
                "Globo Sports • Squads → Time Lock → Screenshots → "
                "Staff Approval → Rank Update"
            )
        )
        return clean_embed_text(embed)

    async def show_active_challenge_card(
        self,
        interaction: discord.Interaction,
    ) -> None:
        row = await self.bot.db.fetchone(
            """SELECT c.id
               FROM challenges c
               LEFT JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
               WHERE c.guild_id=?
                 AND c.status IN ('pending','accepted','scheduled','live','awaiting_review','overdue')
                 AND (c.challenger_id=? OR c.defender_id=? OR r.user_id=?)
               ORDER BY c.id DESC LIMIT 1""",
            (
                interaction.user.id,
                interaction.guild_id,
                interaction.user.id,
                interaction.user.id,
                interaction.user.id,
            ),
        )
        if not row:
            await interaction.response.send_message(
                "You do not have an active ladder challenge card right now.",
                ephemeral=True,
            )
            return
        embed = await self.challenge_card_embed(interaction.guild, int(row["id"]))
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def activate_scheduled_challenge_if_ready(
        self,
        guild: discord.Guild,
        challenge_id: int,
        actor_id: int,
    ) -> bool:
        row = await self.bot.db.fetchone(
            """SELECT c.status,d.scheduled_at,d.proposed_times
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (challenge_id, guild.id),
        )
        if not row or row["status"] != "accepted" or not row["scheduled_at"]:
            return False
        consent = await self._challenge_consent_status(challenge_id)
        if not consent["ready"]:
            return False
        security_error = await self.validate_ladder_squad_security(guild, challenge_id)
        if security_error:
            await self.post_case_update(
                guild.id,
                challenge_id,
                "🛡️ Match Activation Blocked",
                f"Security check blocked roster lock: {security_error}",
                discord.Color.red(),
            )
            return False
        scheduled = datetime.fromisoformat(row["scheduled_at"])
        try:
            payload = json.loads(row["proposed_times"] or "{}")
            region = payload.get("server_region", "Central")
        except (TypeError, ValueError, json.JSONDecodeError):
            region = "Central"
        await self.bot.db.execute(
            "UPDATE challenges SET status='scheduled' WHERE id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads SET locked_at=COALESCE(locked_at,?),
               updated_by=?,updated_at=? WHERE challenge_id=?""",
            (utc_now(), actor_id, utc_now(), challenge_id),
        )
        await self.bot.db.audit(
            guild.id,
            actor_id,
            "top25.match_ready_rosters_locked",
            f"challenge={challenge_id};time={row['scheduled_at']};server={region}",
        )
        await self.post_case_update(
            guild.id,
            challenge_id,
            "🔒 Match Ready — Squads Locked",
            (
                f"🕒 **Time:** {self._discord_time_pair(row['scheduled_at'])}\n"
                "🌐 **Timezone:** Automatically localized by Discord\n"
                f"🌎 **Server:** {region}\n"
                "✅ All six starters accepted. Check-in opens 30 minutes before the match."
            ),
            discord.Color.green(),
        )
        return True

    async def send_teammate_consent_dms(
        self,
        guild: discord.Guild,
        challenge_id: int,
        side: str,
        captain: discord.Member,
        support_members: list[discord.Member],
    ) -> str:
        """Privately ask selected teammates/substitutes to accept or decline."""
        if not support_members:
            return "No teammate DMs were needed."

        status_rows = await self.bot.db.fetchall(
            """SELECT user_id,response_status
               FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1""",
            (challenge_id,),
        )
        status_by_user = {
            int(row["user_id"]): str(row["response_status"] or "pending")
            for row in status_rows
        }

        time_row = await self.bot.db.fetchone(
            "SELECT scheduled_at FROM ladder_challenge_details WHERE challenge_id=?",
            (challenge_id,),
        )
        time_locked = bool(time_row and time_row["scheduled_at"])
        match_time_text = "Time pending — your captain may replace you if the final time does not work."
        action_text = (
            "Press **Accept Spot** only if you can play that locked time.\n"
            "Press **Decline Spot** if you cannot make it so your captain can replace you quickly.\n"
            f"No response after **{TEAMMATE_INVITE_EXPIRY_MINUTES} minutes** "
            "opens your spot back up for your captain."
        )
        if time_locked:
            scheduled = datetime.fromisoformat(time_row["scheduled_at"])
            match_time_text = self._discord_time_pair(time_row["scheduled_at"])
        else:
            action_text = (
                "Press **Accept Spot** if you are willing to join this squad.\n"
                "Your acceptance remains valid when the final match time is locked.\n"
                f"No response after **{TEAMMATE_INVITE_EXPIRY_MINUTES} minutes** "
                "opens your spot back up for your captain."
            )

        sent: list[str] = []
        failed: list[str] = []
        preserved: list[str] = []
        side_label = "Challenger" if side == "challenger" else "Defender"
        for member in support_members:
            if status_by_user.get(member.id) == "accepted":
                preserved.append(member.mention)
                continue
            embed = discord.Embed(
                title=f"✅ Globo Sports 3v3 Invite — Challenge #{challenge_id}",
                description=(
                    f"{captain.mention} selected you for the **{side_label}** squad.\n\n"
                    f"🕒 **Match time:** {match_time_text}\n\n"
                    f"{action_text}"
                ),
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(
                name="🏟️ Server",
                value=guild.name,
                inline=True,
            )
            embed.add_field(
                name="👑 Captain",
                value=captain.display_name,
                inline=True,
            )
            embed.add_field(
                name="📋 Your action",
                value="Accept or decline below. The public Challenge Card updates automatically.",
                inline=False,
            )
            embed.set_footer(text="Globo Sports • Private teammate confirmation")
            try:
                await self.send_player_dm(
                    member,
                    embed=embed,
                    view=TeammateConsentDMView(self),
                )
                sent.append(member.mention)
            except (discord.Forbidden, discord.HTTPException):
                failed.append(member.mention)

        parts: list[str] = []
        if preserved:
            parts.append(
                "✅ Already accepted — no new response required: "
                + ", ".join(preserved)
            )
        if sent:
            parts.append("📩 Private accept/decline DM sent to: " + ", ".join(sent))
        if failed:
            parts.append(
                "⚠️ Could not DM: "
                + ", ".join(failed)
                + ". They can still press **Accept Spot** in the Challenge Center."
            )
        return "\n".join(parts) if parts else "No teammate DMs were sent."

    async def notify_squad_captain_of_teammate_response(
        self,
        guild: discord.Guild,
        challenge_id: int,
        captain_id: int,
        teammate: discord.abc.User,
        side: str,
        response_status: str,
    ) -> None:
        """DM the captain when a selected teammate accepts or declines."""
        captain = guild.get_member(captain_id)
        if captain is None:
            try:
                captain = await guild.fetch_member(captain_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                return

        side_label = "Challenger" if side == "challenger" else "Defender"
        teammate_label = await self._visible_player_label(guild, teammate.id)
        accepted = response_status == "accepted"
        expired = response_status == "expired"
        if accepted:
            title = f"\u2705 Challenge #{challenge_id} ? Teammate Confirmed"
            description = (
                f"{teammate_label} confirmed their **{side_label}** squad spot."
            )
            color = discord.Color.green()
            next_step = "No action needed for this player."
        elif expired:
            title = f"\u23f3 Challenge #{challenge_id} - Spot Expired"
            description = (
                f"{teammate_label} did not respond to their **{side_label}** squad invite "
                f"within **{TEAMMATE_INVITE_EXPIRY_MINUTES} minutes**.\n\n"
                "Their spot has opened back up. The match time stays locked; "
                "choose a replacement who can make that time."
            )
            color = discord.Color.orange()
            next_step = "Press **Pick Squad** and replace the expired player."
        elif response_status == "released":
            title = f"\U0001f501 Challenge #{challenge_id} - Spot Released"
            description = (
                f"{teammate_label} was released from their **{side_label}** squad "
                "spot by the captain/staff.\n\n"
                "The match time stays locked. Choose a replacement who can make that time."
            )
            color = discord.Color.orange()
            next_step = "Press **Pick Squad** and replace the released player."
        else:
            title = f"\u274c Challenge #{challenge_id} - Replacement Needed"
            description = (
                f"{teammate_label} declined their **{side_label}** squad spot.\n\n"
                "The match time stays locked. Press **Pick Squad** and choose a replacement."
            )
            color = discord.Color.red()
            next_step = "Replace the declined player, then the bot will DM the new teammate."
        embed = discord.Embed(
            title=title,
            description=description,
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Next step",
            value=next_step,
            inline=False,
        )
        embed.set_footer(text="Globo Sports • Captain squad update")

        if accepted:
            view = discord.ui.View(timeout=604800)
            view.add_item(
                discord.ui.Button(
                    label="Open Challenge Hub",
                    emoji="⚔️",
                    style=discord.ButtonStyle.link,
                    url=channel_url("challenge_center"),
                )
            )
        else:
            view = CaptainReplacementDMView(self)
        teammate_id = int(getattr(teammate, "id", 0) or 0)
        try:
            await self.send_player_dm(captain, embed=embed, view=view)
        except (discord.Forbidden, discord.HTTPException) as exc:
            await self.bot.db.audit(
                guild.id,
                teammate_id,
                "top25.captain_dm_failed",
                (
                    f"challenge={challenge_id};captain={captain_id};"
                    f"teammate={teammate_id};side={side};response={response_status};"
                    f"error={exc.__class__.__name__}"
                ),
            )
            return
        await self.bot.db.audit(
            guild.id,
            teammate_id,
            "top25.captain_dm_sent",
            (
                f"challenge={challenge_id};captain={captain_id};"
                f"teammate={teammate_id};side={side};response={response_status}"
            ),
        )
        if not accepted:
            await self.bot.db.audit(
                guild.id,
                captain_id,
                "top25.replacement_picker_dm_sent",
                f"challenge={challenge_id};side={side};captain={captain_id}",
            )

    async def teammate_response_action(
        self,
        interaction: discord.Interaction,
        response_status: str,
    ) -> None:
        async def reply(
            content: str | None = None,
            *,
            embed: discord.Embed | None = None,
        ) -> None:
            kwargs: dict[str, object] = {}
            if content is not None:
                kwargs["content"] = content
            if embed is not None:
                kwargs["embed"] = embed
            if interaction.guild is not None:
                kwargs["ephemeral"] = True
            if interaction.response.is_done():
                await interaction.followup.send(**kwargs)
            else:
                await interaction.response.send_message(**kwargs)

        if response_status not in {"accepted", "declined"}:
            await reply("Unknown response.")
            return

        guild_filter = ""
        params: list[int] = [interaction.user.id]
        if interaction.guild_id is not None:
            guild_filter = "AND c.guild_id=?"
            params.append(interaction.guild_id)
        row = await self.bot.db.fetchone(
            f"""SELECT c.id,c.guild_id,c.status,c.challenger_id,c.defender_id,
                       r.side,r.squad_role,r.response_status
                FROM challenges c
                JOIN ladder_challenge_roster_members r
                  ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
                WHERE c.status='accepted' {guild_filter}
                ORDER BY c.id DESC LIMIT 1""",
            tuple(params),
        )
        if not row:
            await reply("You are not currently waiting to accept or decline a team spot.")
            return

        guild_id = int(row["guild_id"])
        guild = interaction.guild or self.bot.get_guild(guild_id)
        if guild is None:
            await reply(
                "I found your challenge invite, but I cannot load the Globo Sports server right now. "
                "Please try again from the Challenge Center."
            )
            return

        if row["squad_role"] == "captain":
            await reply(
                "Captains are already accepted. If a captain cannot play, staff should void or replace the challenge."
            )
            return
        if response_status == "accepted":
            await self.bot.db.execute(
                """UPDATE ladder_challenge_roster_members
                   SET response_status='accepted',
                       response_reason='member_response',
                       responded_at=?
                   WHERE challenge_id=? AND user_id=? AND active=1""",
                (utc_now(), int(row["id"]), interaction.user.id),
            )
            await self.bot.db.audit(
                guild_id,
                interaction.user.id,
                "top25.teammate_accepted",
                f"challenge={int(row['id'])};side={row['side']}",
            )
            embed = await self.challenge_card_embed(guild, int(row["id"]))
            captain_id = (
                int(row["challenger_id"])
                if row["side"] == "challenger"
                else int(row["defender_id"])
            )
            await self.post_case_update(
                guild_id,
                int(row["id"]),
                "✅ Teammate Accepted Spot",
                f"{interaction.user.mention} accepted their {row['side']} squad spot.",
                discord.Color.green(),
            )
            await self.notify_squad_captain_of_teammate_response(
                guild,
                int(row["id"]),
                captain_id,
                interaction.user,
                row["side"],
                "accepted",
            )
            activated = await self.activate_scheduled_challenge_if_ready(
                guild,
                int(row["id"]),
                interaction.user.id,
            )
            if activated:
                embed = await self.challenge_card_embed(guild, int(row["id"]))
            await self.refresh_public_challenge_card(guild_id, int(row["id"]))
            await reply(embed=embed)
            return

        await self.bot.db.execute(
            """UPDATE ladder_challenge_roster_members
               SET response_status='declined',
                   response_reason='member_response',
                   responded_at=?,
                   active=0
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (utc_now(), int(row["id"]), interaction.user.id),
        )
        captain_id = (
            int(row["challenger_id"])
            if row["side"] == "challenger"
            else int(row["defender_id"])
        )
        await self.bot.db.audit(
            guild_id,
            interaction.user.id,
            "top25.teammate_declined",
            f"challenge={int(row['id'])};side={row['side']};captain={captain_id}",
        )
        embed = await self.challenge_card_embed(guild, int(row["id"]))
        await self.post_case_update(
            guild_id,
            int(row["id"]),
            "❌ Teammate Declined — Replacement Needed",
            (
                f"{interaction.user.mention} declined their {row['side']} squad spot.\n"
                f"<@{captain_id}> must press **Pick Squad** and choose a replacement."
            ),
            discord.Color.red(),
        )
        await self.notify_squad_captain_of_teammate_response(
            guild,
            int(row["id"]),
            captain_id,
            interaction.user,
            row["side"],
            "declined",
        )
        await self.refresh_public_challenge_card(guild_id, int(row["id"]))
        await reply(embed=embed)

    async def save_squad(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        starters: tuple[discord.Member, discord.Member],
        substitute: discord.Member | None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild_filter = ""
        params: list[int] = [challenge_id]
        if interaction.guild_id is not None:
            guild_filter = " AND c.guild_id=?"
            params.append(interaction.guild_id)
        row = await self.bot.db.fetchone(
            f"""SELECT c.*,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?{guild_filter}""",
            tuple(params),
        )
        if not row or row["status"] != "accepted":
            await interaction.followup.send(
                "This challenge is no longer accepting squad changes.",
                ephemeral=True,
            )
            return
        if not row["scheduled_at"]:
            await interaction.followup.send(
                "🕒 Lock the match time before picking teammates.",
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

        guild_id = int(row["guild_id"])
        guild = interaction.guild or self.bot.get_guild(guild_id)
        if guild is None:
            await interaction.followup.send(
                "I cannot load the Globo Sports server right now. Try again shortly.",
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
            guild_id,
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
                if not challenger_support_rank_allowed(
                    captain_number,
                    support_number,
                ):
                    captain_label = (
                        f"#{captain_number}"
                        if captain_number <= 25
                        else "Unranked"
                    )
                    await interaction.followup.send(
                        f"❌ {member.mention} is ranked **#{support_number}**, "
                        f"but Challenger support must rank below "
                        f"{captain_label} or be Unranked.",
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
            guild_id,
            interaction.user.id,
            "top25.squad_registered",
            f"challenge={challenge_id};side={side}",
        )
        dm_summary = await self.send_teammate_consent_dms(
            guild,
            challenge_id,
            side,
            interaction.user,
            [member for member in (*starters, substitute) if member is not None],
        )
        await self.post_case_update(
            guild_id,
            challenge_id,
            f"👥 {side.title()} 3v3 Squad Registered",
            (
                f"{mentions}\n\n"
                f"**Squad status:** {'✅ Both squads picked' if len(ready_sides) == 2 else '⏳ Opposing squad pending'}\n"
                "Selected teammates accept once in DM. Accepted players are not asked again when kickoff locks.\n"
                f"{dm_summary}"
            ),
            discord.Color.green(),
        )
        await interaction.followup.send(
            embed=discord.Embed(
                title="✅ 3v3 Squad Saved",
                description=(
                    f"{mentions}\n\n"
                    f"{dm_summary}\n\n"
                    + (
                        "Both squads are selected. Lock the match time, then every non-captain starter confirms they can make it."
                        if len(ready_sides) == 2 and not row["scheduled_at"]
                        else (
                            "Both squads are selected. The match becomes live-ready after every starter accepts."
                            if len(ready_sides) == 2
                            else "Waiting for the opposing captain to register."
                        )
                    )
                ),
                color=discord.Color.green(),
            ),
            ephemeral=True,
        )

    async def schedule_button_action(
        self,
        interaction: discord.Interaction,
        challenge_id: int | None = None,
    ) -> None:
        challenge_filter = ""
        params: list[int] = [
            interaction.guild_id,
            interaction.user.id,
            interaction.user.id,
        ]
        if challenge_id is not None:
            challenge_filter = "AND c.id=?"
            params.append(challenge_id)
        row = await self.bot.db.fetchone(
            f"""SELECT c.*,d.proposed_times,d.deadline_at,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=? AND c.status IN ('pending','accepted')
                 AND (c.challenger_id=? OR c.defender_id=?)
                 {challenge_filter}
               ORDER BY c.id DESC LIMIT 1""",
            tuple(params),
        )
        if not row:
            await interaction.response.send_message(
                "You do not have a challenge waiting for match times.",
                ephemeral=True,
            )
            return
        if interaction.user.id == row["defender_id"]:
            if row["scheduled_at"]:
                await interaction.response.send_message(
                    "This challenge already has a selected time.\n"
                    f"{self._discord_time_pair(row['scheduled_at'])}\n"
                    "Shown in your local timezone.\n"
                    "Next: selected teammates confirm they can make the locked time.",
                    ephemeral=True,
                )
                return
            if row["proposed_times"]:
                await interaction.response.send_message(
                    "You already offered three times. The challenger must choose one.",
                    ephemeral=True,
                )
                return
            await self.show_defender_time_presets(interaction, int(row["id"]))
            if row["status"] == "pending":
                await self.bot.db.execute(
                    "UPDATE challenges SET status='accepted' WHERE id=? AND status='pending'",
                    (row["id"],),
                )
                await self.bot.db.audit(
                    int(row["guild_id"]),
                    interaction.user.id,
                    "top25.challenge_accepted_from_time_button",
                    f"challenge={row['id']}",
                )
                await self.refresh_public_challenge_card(
                    int(row["guild_id"]),
                    int(row["id"]),
                )
            return
        if row["status"] == "pending":
            await interaction.response.send_message(
                f"Challenge **#{row['id']}** is waiting for <@{row['defender_id']}> "
                "to accept and offer three match times.",
                ephemeral=True,
            )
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
        member = await self.bot.db.fetchone(
            """SELECT response_status FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (row["id"], interaction.user.id),
        )
        if not member or member["response_status"] != "accepted":
            await interaction.response.send_message(
                "Press **Accept Spot** before marking availability.",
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
            options.append(
                discord.SelectOption(
                    label=f"Option {index + 1} — use the local time shown above",
                    value=str(index),
                    description="Discord converts the timestamp to your timezone.",
                    emoji="🕒",
                )
            )
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"📅 Challenge #{row['id']} — Optional Availability",
                description=(
                    "Select **every** option you can genuinely attend. You may "
                    "submit again to replace your choices.\n\n"
                    + "\n".join(
                        f"**{index + 1}.** "
                        + self._discord_time_pair(value["scheduled_at"])
                        for index, value in enumerate(payload["options"])
                    )
                    + "\n\n🌐 Discord automatically shows these times in your timezone."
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
            member = await self.bot.db.fetchone(
                """SELECT response_status FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND user_id=? AND active=1""",
                (challenge_id, interaction.user.id),
            )
            if not member or member["response_status"] != "accepted":
                await interaction.followup.send(
                    "Press **Accept Spot** before saving availability.",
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
        quality = await self.availability_quality_report(interaction.guild, challenge_id)
        ready = [
            str(index + 1)
            for index, count in quality["counts"].items()
            if count == 6
        ]
        status = (
            f"Certified option(s): **{', '.join(ready)}**. Challenger may now choose."
            if ready
            else f"Responses: **{quality['responded']}/{quality['expected']}** starters."
        )
        await interaction.followup.send(
            "✅ Availability saved. Reopen **Optional: Availability** whenever you "
            f"need to replace your choices.\n{status}",
            ephemeral=True,
        )


    async def availability_summary(self, challenge_id: int):
        starters = await self.bot.db.fetchall(
            """SELECT user_id FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1
                 AND squad_role IN ('captain','starter')
               ORDER BY side,squad_role,user_id""",
            (challenge_id,),
        )
        starter_ids = {int(row["user_id"]) for row in starters}
        counts = {0: 0, 1: 0, 2: 0}
        option_users: dict[int, set[int]] = {0: set(), 1: set(), 2: set()}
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
                    option_users[option_index].add(user_id)
                    responded.add(user_id)
        return counts, len(responded), len(starter_ids)

    async def availability_quality_report(self, guild: discord.Guild, challenge_id: int):
        starters = await self.bot.db.fetchall(
            """SELECT side,squad_role,user_id
               FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1
                 AND squad_role IN ('captain','starter')
               ORDER BY side,squad_role,user_id""",
            (challenge_id,),
        )
        starter_ids = [int(row["user_id"]) for row in starters]
        rows = await self.bot.db.fetchall(
            """SELECT user_id,option_index FROM ladder_challenge_availability
               WHERE challenge_id=? AND available=1""",
            (challenge_id,),
        )
        option_users: dict[int, set[int]] = {0: set(), 1: set(), 2: set()}
        responded: set[int] = set()
        for row in rows:
            user_id = int(row["user_id"])
            option_index = int(row["option_index"])
            if user_id in starter_ids and option_index in option_users:
                option_users[option_index].add(user_id)
                responded.add(user_id)
        missing = [user_id for user_id in starter_ids if user_id not in responded]

        async def label(user_id: int) -> str:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    member = None
            return member.mention if member else f"<@{user_id}>"

        missing_labels = [await label(user_id) for user_id in missing]
        option_missing: dict[int, list[str]] = {}
        for index in range(3):
            option_missing[index] = [
                await label(user_id)
                for user_id in starter_ids
                if user_id not in option_users[index]
            ]
        return {
            "expected": len(starter_ids),
            "responded": len(responded),
            "counts": {index: len(option_users[index]) for index in range(3)},
            "missing": missing_labels,
            "option_missing": option_missing,
        }

    @staticmethod
    def format_availability_quality_lines(payload: dict, quality: dict) -> list[str]:
        lines: list[str] = []
        expected = int(quality["expected"] or 0)
        for index, value in enumerate(payload["options"]):
            count = int(quality["counts"].get(index, 0))
            timestamp = int(datetime.fromisoformat(value["scheduled_at"]).timestamp())
            if expected == 6 and count == 6:
                status = "🟢 CERTIFIED"
            elif count >= max(0, expected - 1) and expected:
                status = "🟡 CLOSE"
            elif count:
                status = "🔴 NOT READY"
            else:
                status = "⚫ NO RESPONSES"
            missing = quality["option_missing"].get(index, [])
            missing_text = (
                "Everyone available"
                if not missing
                else "Missing: " + ", ".join(missing[:6])
            )
            lines.append(
                f"{status} **Option {index + 1}** — **{count}/{expected}**\n"
                f"<t:{timestamp}:F>\n"
                f"{missing_text}"
            )
        return lines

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
        quality = await self.availability_quality_report(interaction.guild, row["id"])
        lines = self.format_availability_quality_lines(payload, quality)
        missing = quality["missing"]
        description = (
            "\n\n".join(lines)
            + f"\n\n**Responses:** {quality['responded']}/{quality['expected']} starters"
        )
        if missing:
            description += "\n**Still needs to respond:** " + ", ".join(missing[:6])
        else:
            description += "\n**All starters have submitted availability.**"
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🌡️ Challenge #{row['id']} — Availability Quality",
                description=description[:4000],
                color=(
                    discord.Color.green()
                    if any(count == 6 for count in quality["counts"].values())
                    else discord.Color.orange()
                ),
            ),
            ephemeral=True,
        )
    @staticmethod
    def _parse_offer_date(value: str) -> datetime | None:
        cleaned = " ".join(value.strip().replace(",", "").split())
        cleaned = re.sub(
            r"\b\d{1,2}:\d{2}\s*(?:a\.?m\.?|p\.?m\.?|et|est|edt)?\b|\b\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?|et|est|edt)\b",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = " ".join(cleaned.split())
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
        cleaned = re.sub(r"\s+", " ", cleaned)
        if re.fullmatch(r"\d{1,2}(?::\d{2})?", cleaned):
            hour_text = cleaned.split(":", 1)[0]
            if int(hour_text) < 12:
                cleaned = f"{cleaned} PM"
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

    @staticmethod
    def _extract_offer_times(value: str) -> list[str]:
        matches = re.findall(
            r"\b\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?|et|est|edt)?\b",
            value,
            flags=re.IGNORECASE,
        )
        if matches:
            return [" ".join(match.split()) for match in matches]
        return [
            item.strip()
            for item in re.split(
                r"\s+(?:and|or)\s+|[,;]",
                value,
                flags=re.IGNORECASE,
            )
            if item.strip()
        ]

    @staticmethod
    def _date_label(value: datetime) -> str:
        return value.strftime("%Y-%m-%d")

    def _preset_offer_parts(self, preset: str) -> tuple[str, str, str, str, str] | None:
        eastern = ZoneInfo("America/New_York")
        now = datetime.now(eastern)

        def next_play_date(hour: int, *, offset_days: int = 0) -> datetime:
            candidate = now.replace(
                hour=hour,
                minute=0,
                second=0,
                microsecond=0,
            ) + timedelta(days=offset_days)
            if candidate <= now + timedelta(minutes=45):
                candidate += timedelta(days=1)
            return candidate

        def weekend_pair() -> tuple[datetime, datetime]:
            if now.weekday() == 5 and now.hour < 18:
                return next_play_date(20), next_play_date(21, offset_days=1)
            if now.weekday() == 6 and now.hour < 18:
                return next_play_date(20), next_play_date(21, offset_days=1)
            days_until_friday = (4 - now.weekday()) % 7
            if days_until_friday == 0 and now.hour >= 18:
                days_until_friday = 7
            friday = next_play_date(20, offset_days=days_until_friday)
            saturday = next_play_date(21, offset_days=days_until_friday + 1)
            return friday, saturday

        weekend_first, weekend_second = weekend_pair()

        presets = {
            "fast_8": (
                next_play_date(20),
                "8:00 PM, 8:30 PM",
                next_play_date(21, offset_days=1),
                "9:00 PM",
                "Central",
            ),
            "late_9": (
                next_play_date(21),
                "9:00 PM, 9:30 PM",
                next_play_date(22, offset_days=1),
                "10:00 PM",
                "Central",
            ),
            "early_7": (
                next_play_date(19),
                "7:00 PM, 7:30 PM",
                next_play_date(20, offset_days=1),
                "8:00 PM",
                "Central",
            ),
            "weekend_8": (
                weekend_first,
                "8:00 PM, 8:30 PM",
                weekend_second,
                "9:00 PM",
                "Central",
            ),
        }
        selected = presets.get(preset)
        if selected is None:
            return None
        first_date, first_times, second_date, second_time, region = selected
        return (
            self._date_label(first_date),
            first_times,
            self._date_label(second_date),
            second_time,
            region,
        )

    async def show_defender_time_presets(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (challenge_id,),
        )
        if (
            not row
            or interaction.user.id != int(row["defender_id"])
            or row["status"] not in ("pending", "accepted")
        ):
            await interaction.response.send_message(
                "Only the challenged player can offer match times.",
                ephemeral=True,
            )
            return
        if row["scheduled_at"]:
            await interaction.response.send_message(
                "This challenge already has a locked match time.\n"
                f"{self._discord_time_pair(row['scheduled_at'])}",
                ephemeral=True,
            )
            return
        if row["proposed_times"]:
            await interaction.response.send_message(
                "You already offered three times. The challenger must choose one.",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title=f"🕒 Challenge #{challenge_id} — Offer Match Times",
            description=(
                "Pick **one preset package** below. No typing required.\n\n"
                "The bot will send the challenger three clear choices in their local timezone.\n"
                "Use **Custom Times** only if none of the presets work."
            ),
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="Recommended",
            value=(
                "⚡ **Fastest: next 2 nights**\n"
                "8:00 PM · 8:30 PM · 9:00 PM Eastern"
            ),
            inline=False,
        )
        embed.add_field(
            name="Other options",
            value=(
                "🌙 Late evening\n"
                "📅 Weekend evening\n"
                "🕖 Early evening"
            ),
            inline=False,
        )
        await interaction.response.send_message(
            embed=embed,
            view=DefenderTimePresetView(self, challenge_id),
            ephemeral=True,
        )

    async def save_time_preset(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        preset: str,
    ) -> None:
        parts = self._preset_offer_parts(preset)
        if parts is None:
            await interaction.response.send_message(
                "That preset is no longer available. Reopen **Match Time** and try again.",
                ephemeral=True,
            )
            return
        await self.save_time_options(interaction, challenge_id, *parts)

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
               WHERE c.id=?""",
            (challenge_id,),
        )
        guild_id = int(row["guild_id"]) if row else interaction.guild_id
        guild = interaction.guild or (self.bot.get_guild(guild_id) if guild_id else None)
        if (
            not row
            or row["status"] not in ("pending", "accepted")
            or interaction.user.id != row["defender_id"]
        ):
            await interaction.followup.send(
                "Only the challenged player may offer times for this challenge.",
                ephemeral=True,
            )
            return
        first_date = self._parse_offer_date(date_1)
        second_date = self._parse_offer_date(date_2)
        if not first_date or not second_date:
            await interaction.followup.send(
                "Use simple dates such as **August 5**, **Aug 5**, "
                "**08/05**, or **2026-08-05**. If you include a time in "
                "the date box, I will ignore it and only use the date.",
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
                f"{self._discord_time_pair(row['deadline_at'])}.",
                ephemeral=True,
            )
            return
        first_times = self._extract_offer_times(times_date_1)
        if len(first_times) != 2:
            await interaction.followup.send(
                "Enter exactly two first-date times, for example "
                "**8:00 PM, 8:30 PM**. You can also type **8:00 8:30**; "
                "plain evening numbers are treated as PM Eastern.",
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
                "Use times such as **8:00 PM**, **9 PM**, **8:30**, or **20:30**. "
                "Plain evening numbers are treated as PM Eastern.",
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
            "UPDATE challenges SET status='accepted' WHERE id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details SET proposed_times=?
               WHERE challenge_id=?""",
            (payload, challenge_id),
        )
        await self.bot.db.audit(
            guild_id,
            interaction.user.id,
            "top25.accept_and_offer_times",
            f"challenge={challenge_id}",
        )
        # Replacing the offered times invalidates every prior availability
        # response. This prevents stale votes from confirming a new time.
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_availability WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            "DELETE FROM guild_settings WHERE guild_id=? AND setting_key LIKE ?",
            (guild_id, f"ladder_nudge:{challenge_id}:%"),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads SET server_region=?,
               updated_by=?,updated_at=? WHERE challenge_id=?""",
            (region, interaction.user.id, utc_now(), challenge_id),
        )
        choices = "\n".join(
            f"**{index}.** {self._discord_time_pair(value['scheduled_at'])}"
            for index, value in enumerate(options, 1)
        )
        await self.post_case_update(
            guild_id,
            challenge_id,
            "🕒 Three Match Times Offered",
            (
                f"{choices}\n"
                f"🌎 **Server:** {region}\n\n"
                "🌐 Times automatically display in each player's local timezone.\n"
                "The Challenger now chooses one of the three binding time options. "
                "After the time locks, both captains pick teammates who can make that exact time."
            ),
            discord.Color.blue(),
        )
        challenger = guild.get_member(int(row["challenger_id"])) if guild else None
        if challenger is None and guild is not None:
            try:
                challenger = await guild.fetch_member(int(row["challenger_id"]))
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                challenger = None
        if challenger is not None:
            try:
                await self.send_player_dm(challenger,
                    embed=discord.Embed(
                        title=f"🕒 Choose Match Time — Challenge #{challenge_id}",
                        description=(
                            f"{choices}\n\n"
                            f"🌎 **Server:** {region}\n\n"
                            "🌐 Times automatically display in your local timezone.\n\n"
                            "Choose one of these binding times in the Challenge Center. "
                            "The Defender may still use their one monthly decline until "
                            "gameplay or screenshot evidence begins."
                        ),
                        color=discord.Color.blue(),
                        timestamp=datetime.now(timezone.utc),
                    ),
                    view=ChallengerTimeDMView(self),
                )
            except discord.HTTPException:
                pass
        await self.refresh_public_challenge_card(interaction.guild_id, challenge_id)
        await interaction.followup.send(
            f"✅ Times saved for challenge **#{challenge_id}**:\n"
            f"{choices}\n🌎 **Server:** {region}\n\n"
            "🌐 Discord displays these times in each player's local timezone.\n"
            "The Challenger has been privately prompted to choose the locked match option.",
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
                "The challenged player has not submitted the required three guided "
                "time choices yet.",
                ephemeral=True,
            )
            return
        if row["scheduled_at"]:
            scheduled = datetime.fromisoformat(row["scheduled_at"])
            await interaction.response.send_message(
                "✅ A match time is already locked for this challenge.\n"
                f"🕒 {self._discord_time_pair(row['scheduled_at'])}\n"
                "🌐 Shown in your local timezone.\n"
                "Next: selected teammates confirm the locked time, and captains replace anyone unavailable.",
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
        ]
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🕒 Challenge #{row['id']} — Choose Match Time",
                description=(
                    "Pick one of the three binding times offered by the Defender. "
                    "If the Defender's availability changes, they may still use their "
                    "one monthly decline until gameplay or screenshot evidence begins.\n\n"
                    + "\n".join(
                        f"**{index}.** {self._discord_time_pair(value['scheduled_at'])}"
                        for index, value in enumerate(values, 1)
                    )
                    + f"\n\n🌎 **Server:** {region}"
                    + "\n🌐 Discord displays every option in your local timezone."
                ),
                color=discord.Color.green(),
            ),
            view=ScheduleTimeView(self, row["id"], options),
            ephemeral=True,
        )

    async def decline_time_options(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        """Reject legacy time-decline controls after a challenge is binding."""
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.proposed_times,d.scheduled_at
               FROM challenges c
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (challenge_id,),
        )
        if not row or interaction.user.id != row["challenger_id"]:
            await interaction.followup.send(
                "This challenge action is not available to you.",
                ephemeral=True,
            )
            return
        binding = (
            row["status"] in {"accepted", "scheduled", "live", "awaiting_review"}
            and bool(row["proposed_times"])
        )
        if not binding:
            await interaction.followup.send(
                "There are no binding offered times to answer on this challenge.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Challenge **#{challenge_id}** is binding because the Defender accepted "
            "and submitted three match times. Choose one offered time. It can now "
            "close only through a played result or a staff-reviewed failure to appear.",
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
            """SELECT c.*,d.proposed_times,d.scheduled_at FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (challenge_id,),
        )
        if (
            not row
            or row["status"] != "accepted"
            or interaction.user.id != row["challenger_id"]
        ):
            await interaction.followup.send(
                "Only the challenger may lock the final time for an accepted challenge.",
                ephemeral=True,
            )
            return
        if row["scheduled_at"]:
            scheduled = datetime.fromisoformat(row["scheduled_at"])
            await interaction.followup.send(
                "This challenge already has a locked time.\n"
                f"🕒 {self._discord_time_pair(row['scheduled_at'])}\n"
                "🌐 Shown in your local timezone.",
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
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details SET scheduled_at=?
               WHERE challenge_id=?""",
            (selected["scheduled_at"], challenge_id),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads SET server_region=?,
               updated_by=?,updated_at=? WHERE challenge_id=?""",
            (region, interaction.user.id, utc_now(), challenge_id),
        )
        await self.bot.db.audit(
            int(row["guild_id"]),
            interaction.user.id,
            "top25.time_selected_before_squads",
            (
                f"challenge={challenge_id};"
                f"time={selected['scheduled_at']};server={region}"
            ),
        )
        await self.post_case_update(
            int(row["guild_id"]),
            challenge_id,
            "🕒 Match Time Locked — Confirm Squads",
            (
                f"🕒 **Time:** {self._discord_time_pair(selected['scheduled_at'])}\n"
                "🌐 **Timezone:** Automatically localized by Discord\n"
                f"🌎 **Server:** {region}\n"
                "👥 Captains pick or keep their teammates. Accepted starters remain confirmed; only pending starters receive a private reminder."
            ),
            discord.Color.green(),
        )
        await self.send_captain_squad_prompt_dms(
            interaction.guild or self.bot.get_guild(int(row["guild_id"])),
            challenge_id,
            int(row["challenger_id"]),
            int(row["defender_id"]),
        )
        await self.send_locked_time_reconfirmation_dms(
            interaction.guild or self.bot.get_guild(int(row["guild_id"])),
            challenge_id,
        )
        await self.refresh_public_challenge_card(int(row["guild_id"]), challenge_id)
        await interaction.followup.send(
            f"✅ Challenge **#{challenge_id}** time locked.\n"
            f"🕒 {self._discord_time_pair(selected['scheduled_at'])}\n"
            "🌐 **Shown in your local timezone**\n"
            f"🌎 **{region} server**\n"
            "Globo Bot sent captains the squad link and sent selected teammates the locked time/date. If anyone declines, captains replace that spot until all 6 starters are confirmed.",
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

    async def refresh_public_challenge_card(
        self,
        guild_id: int,
        challenge_id: int,
        destination: discord.abc.Messageable | None = None,
    ) -> None:
        """Create or edit the visible public live card for a ladder challenge.

        For Globo's current setup, challenge lifecycle messages live inside the
        main Challenge Center thread. Those messages are edited into full live
        Challenge Cards so players do not need slash commands.
        """
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return
        challenge = await self.bot.db.fetchone(
            "SELECT status FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, guild_id),
        )
        if not challenge:
            return
        if challenge["status"] not in ACTIVE_STATUSES:
            await self.archive_public_challenge_card(guild_id, challenge_id)
            return
        details = await self.bot.db.fetchone(
            """SELECT announcement_thread_id,announcement_message_id,
                      public_card_channel_id,public_card_message_id
               FROM ladder_challenge_details
               WHERE challenge_id=?""",
            (challenge_id,),
        )
        if not details:
            return
        settings = await self.bot.db.fetchone(
            """SELECT channel_id,panel_thread_id,panel_message_id,live_card_channel_id
               FROM ladder_settings WHERE guild_id=?""",
            (guild_id,),
        )
        center_url = channel_url("challenge_center")
        if settings:
            center_channel_id = settings["panel_thread_id"] or settings["channel_id"]
            if center_channel_id:
                center_url = f"https://discord.com/channels/{guild_id}/{int(center_channel_id)}"
                if settings["panel_message_id"]:
                    center_url = f"{center_url}/{int(settings['panel_message_id'])}"

        embed = await self.challenge_card_embed(guild, challenge_id)
        embed.set_author(name="Globo Sports • Public Live Challenge View")
        view = LiveChallengeCardActionView(self, challenge_id)
        view.add_item(
            discord.ui.Button(
                label="⚔️ Open Challenge Hub",
                style=discord.ButtonStyle.link,
                url=center_url,
            )
        )

        async def resolve_channel(channel_id_value):
            if not channel_id_value:
                return None
            resolved = guild.get_channel(int(channel_id_value))
            if resolved is None:
                try:
                    resolved = await guild.fetch_channel(int(channel_id_value))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    return None
            return resolved

        # Preferred edit targets:
        # 1. already-created public live-card message in the configured live-card channel
        # 2. legacy public-card message only when no separate live-card channel is configured
        # Challenge lifecycle messages are intentionally not edited anymore; the command center
        # stays clean, while live challenge status cards live in their own section.
        center_thread_id = settings["panel_thread_id"] if settings else None
        live_card_channel_id = (
            int(settings["live_card_channel_id"])
            if settings and settings["live_card_channel_id"]
            else None
        )
        target_pairs = []
        if details["public_card_channel_id"] and details["public_card_message_id"]:
            public_channel_id = int(details["public_card_channel_id"])
            if live_card_channel_id is None or public_channel_id == live_card_channel_id:
                target_pairs.append(
                    (details["public_card_channel_id"], details["public_card_message_id"])
                )

        seen_targets = set()
        for channel_id_value, message_id_value in target_pairs:
            key = (int(channel_id_value), int(message_id_value))
            if key in seen_targets:
                continue
            seen_targets.add(key)
            target_channel = await resolve_channel(channel_id_value)
            if target_channel is None or not hasattr(target_channel, "fetch_message"):
                continue
            try:
                message = await target_channel.fetch_message(int(message_id_value))
                await message.edit(
                    embed=embed,
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                await self.bot.db.execute(
                    """UPDATE ladder_challenge_details
                       SET public_card_channel_id=?, public_card_message_id=?
                       WHERE challenge_id=?""",
                    (message.channel.id, message.id, challenge_id),
                )
                return
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
                AttributeError,
            ):
                continue

        # Fallback: send a new card into the configured live-card channel.
        # If no separate channel has been configured yet, keep the old Challenge Center fallback.
        if destination is None and live_card_channel_id is not None:
            destination = await resolve_channel(live_card_channel_id)
        if destination is None:
            destination = await resolve_channel(center_thread_id if settings else None)
        if destination is None:
            fallback_id = (
                int(settings["channel_id"])
                if settings and settings["channel_id"]
                else DEFAULT_CHALLENGE_CHANNEL_ID
            )
            destination = await resolve_channel(fallback_id)
        if destination is None or not hasattr(destination, "send"):
            return
        try:
            message = await destination.send(
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self.bot.db.execute(
                """UPDATE ladder_challenge_details
                   SET public_card_channel_id=?, public_card_message_id=?
                   WHERE challenge_id=?""",
                (message.channel.id, message.id, challenge_id),
            )
        except (discord.Forbidden, discord.HTTPException, AttributeError):
            return

    async def archive_public_challenge_card(
        self,
        guild_id: int,
        challenge_id: int,
        *,
        reason: str | None = None,
    ) -> None:
        """Archive one terminal challenge once, then remove its public live card.

        The archive receipt is written before the live card is deleted. If the
        delete fails, the stored receipt prevents a duplicate archive post and
        the minute monitor can safely retry only the cleanup step.
        """
        async with self._archive_lock:
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                return

            row = await self.bot.db.fetchone(
                """SELECT c.id,c.status,c.challenger_id,c.defender_id,
                          c.challenger_rank,c.defender_rank,c.completed_at,
                          d.public_card_channel_id,d.public_card_message_id,
                          d.challenger_score,d.defender_score,d.review_note,
                          dc.reason AS decline_reason,
                          (SELECT COUNT(*)
                             FROM ladder_evidence_packages p
                             JOIN ladder_evidence_items i ON i.package_id=p.id
                            WHERE p.challenge_id=c.id) AS evidence_count
                   FROM challenges c
                   JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   LEFT JOIN ladder_challenge_declines dc
                     ON dc.challenge_id=c.id
                   WHERE c.id=? AND c.guild_id=?""",
                (challenge_id, guild_id),
            )
            if not row or row["status"] in ACTIVE_STATUSES:
                return

            source_channel_id = (
                int(row["public_card_channel_id"])
                if row["public_card_channel_id"]
                else None
            )
            source_message_id = (
                int(row["public_card_message_id"])
                if row["public_card_message_id"]
                else None
            )
            archived = await self.bot.db.fetchone(
                """SELECT archive_channel_id,archive_message_id
                   FROM ladder_challenge_card_archives
                   WHERE challenge_id=?""",
                (challenge_id,),
            )

            close_reason = (
                reason
                or row["review_note"]
                or row["decline_reason"]
                or f"Challenge closed with status {row['status']}."
            )
            if not archived:
                configured = await self.bot.db.get_setting(
                    guild_id,
                    "evidence_archive_channel_id",
                )
                archive_channel_id = (
                    int(configured)
                    if configured and str(configured).isdigit()
                    else FALLBACK_EVIDENCE_ARCHIVE_CHANNEL_ID
                )
                archive_channel = guild.get_channel(archive_channel_id)
                if archive_channel is None:
                    try:
                        archive_channel = await guild.fetch_channel(archive_channel_id)
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        archive_channel = None
                if not isinstance(archive_channel, discord.abc.Messageable):
                    logging.error(
                        "Challenge #%s could not be archived: channel %s is unavailable.",
                        challenge_id,
                        archive_channel_id,
                    )
                    return

                status_label = str(row["status"]).replace("_", " ").title()
                rank_line = (
                    f"🏆 Rank #{int(row['challenger_rank']):02d} "
                    f"<@{int(row['challenger_id'])}> challenged "
                    f"🏆 Rank #{int(row['defender_rank']):02d} "
                    f"<@{int(row['defender_id'])}>"
                )
                result_line = "**Rank movement:** None"
                if row["status"] == "completed":
                    if (
                        row["challenger_score"] is not None
                        and row["defender_score"] is not None
                    ):
                        result_line = (
                            "**Certified series:** "
                            f"{int(row['challenger_score'])}–"
                            f"{int(row['defender_score'])}"
                        )
                    else:
                        result_line = "**Result:** Completed and staff certified"
                source_line = ""
                if source_channel_id and source_message_id:
                    source_line = (
                        "\n**Original live card:** "
                        f"https://discord.com/channels/{guild_id}/"
                        f"{source_channel_id}/{source_message_id}"
                    )
                archive_embed = discord.Embed(
                    title=f"📁 Challenge #{challenge_id} — {status_label}",
                    description=(
                        f"{rank_line}\n\n"
                        f"**Closure reason:** {close_reason}\n"
                        f"{result_line}\n"
                        f"**Evidence received:** {int(row['evidence_count'] or 0)}"
                        f"{source_line}"
                    ),
                    color=(
                        discord.Color.red()
                        if row["status"] == "void"
                        else discord.Color.green()
                    ),
                    timestamp=discord.utils.utcnow(),
                )
                archive_embed.set_footer(
                    text="Globo Sports • Permanent Ladder Match Archive"
                )
                try:
                    archive_message = await archive_channel.send(
                        embed=archive_embed,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    logging.exception(
                        "Challenge #%s archive delivery failed; live card retained.",
                        challenge_id,
                    )
                    return

                try:
                    await self.bot.db.execute(
                        """INSERT INTO ladder_challenge_card_archives(
                               challenge_id,guild_id,source_channel_id,
                               source_message_id,archive_channel_id,
                               archive_message_id,terminal_status,close_reason,
                               archived_at
                           ) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            challenge_id,
                            guild_id,
                            source_channel_id,
                            source_message_id,
                            archive_message.channel.id,
                            archive_message.id,
                            str(row["status"]),
                            str(close_reason)[:1000],
                            utc_now(),
                        ),
                    )
                except Exception:
                    try:
                        await archive_message.delete()
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        pass
                    raise

            removed = not (source_channel_id and source_message_id)
            if source_channel_id and source_message_id:
                source_channel = guild.get_channel(source_channel_id)
                if source_channel is None:
                    try:
                        source_channel = await guild.fetch_channel(source_channel_id)
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        source_channel = None
                if source_channel is not None and hasattr(
                    source_channel,
                    "fetch_message",
                ):
                    try:
                        source_message = await source_channel.fetch_message(
                            source_message_id
                        )
                        await source_message.delete()
                        removed = True
                    except discord.NotFound:
                        removed = True
                    except (discord.Forbidden, discord.HTTPException):
                        logging.exception(
                            "Challenge #%s was archived but its live card could "
                            "not be removed; cleanup will retry.",
                            challenge_id,
                        )
                else:
                    logging.error(
                        "Challenge #%s was archived but source channel %s is "
                        "unavailable; cleanup will retry.",
                        challenge_id,
                        source_channel_id,
                    )
            if removed:
                await self.bot.db.execute(
                    """UPDATE ladder_challenge_details
                       SET public_card_channel_id=NULL,
                           public_card_message_id=NULL
                       WHERE challenge_id=?""",
                    (challenge_id,),
                )

    async def reconcile_terminal_challenge_cards(self) -> None:
        """Retry archive/cleanup for terminal cards without creating duplicates."""
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,
                      COALESCE(d.review_note,dc.reason) AS close_reason
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               LEFT JOIN ladder_challenge_declines dc ON dc.challenge_id=c.id
               WHERE c.status NOT IN (
                   'pending','accepted','scheduled','live',
                   'awaiting_review','overdue'
               )
                 AND d.public_card_channel_id IS NOT NULL
                 AND d.public_card_message_id IS NOT NULL
               ORDER BY COALESCE(c.completed_at,c.created_at),c.id
               LIMIT 20"""
        )
        for row in rows:
            await self.archive_public_challenge_card(
                int(row["guild_id"]),
                int(row["id"]),
                reason=(
                    str(row["close_reason"])
                    if row["close_reason"]
                    else None
                ),
            )

    async def notify_voided_challenge(
        self,
        guild_id: int,
        challenge_id: int,
        *,
        reason: str,
        decline_used: bool,
    ) -> None:
        """Close the public card and explain the outcome to everyone involved."""
        row = await self.bot.db.fetchone(
            """SELECT challenger_id,defender_id FROM challenges
               WHERE id=? AND guild_id=?""",
            (challenge_id, guild_id),
        )
        if not row:
            return
        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?",
            (guild_id,),
        )
        timezone_name = (
            settings["timezone"]
            if settings and settings["timezone"]
            else "America/New_York"
        )
        window_key = self.challenge_window_key(timezone_name)
        window_text = window_key or "the window in which this challenge was issued"

        evidence = await self.bot.db.fetchone(
            """SELECT COUNT(*) AS count
               FROM ladder_evidence_packages p
               JOIN ladder_evidence_items i ON i.package_id=p.id
               WHERE p.challenge_id=?""",
            (challenge_id,),
        )
        challenger_may_retry = int(evidence["count"] if evidence else 0) == 0
        if challenger_may_retry:
            await self.bot.db.execute(
                """DELETE FROM ladder_window_participation
                   WHERE guild_id=? AND challenge_id=? AND role='challenger'""",
                (guild_id, challenge_id),
            )

        await self.archive_public_challenge_card(
            guild_id,
            challenge_id,
            reason=reason,
        )
        notice_key = f"ladder_void_notice:{challenge_id}"
        if await self.bot.db.get_setting(guild_id, notice_key):
            return

        challenger_window_text = (
            f"**Window rule:** Because this challenge ended before any game evidence was "
            f"submitted, it does **not** consume your attempt for `{window_text}`. You may "
            "issue another eligible challenge before the window closes."
            if challenger_may_retry
            else (
                f"**Window rule:** Game evidence was already submitted, so this played "
                f"challenge consumes your attempt for `{window_text}`."
            )
        )
        challenger_text = (
            f"Challenge **#{challenge_id}** was voided.\n\n"
            f"**Why:** {reason}\n"
            "**Rank change:** None\n"
            f"{challenger_window_text}"
        )
        defender_obligation = (
            "\n\n**Your next obligation:** This used your one monthly decline. You are protected "
            "from another challenge during this same window. If challenged in the second monthly "
            "window, you must accept, schedule, and appear unless staff grants an emergency exception. "
            "Ignoring that challenge can forfeit the challenged rank."
            if decline_used
            else ""
        )
        defender_text = (
            f"Challenge **#{challenge_id}** was voided.\n\n"
            f"**Why:** {reason}\n"
            "**Rank change:** None\n"
            f"**Window rule:** This challenge used your defender involvement for "
            f"`{window_text}`. You cannot be challenged again in that same window."
            f"{defender_obligation}"
        )
        for user_id, body in (
            (int(row["challenger_id"]), challenger_text),
            (int(row["defender_id"]), defender_text),
        ):
            try:
                user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                await self.send_player_dm(user,
                    embed=discord.Embed(
                        title=f"🚫 Challenge #{challenge_id} Closed",
                        description=body,
                        color=discord.Color.red(),
                        timestamp=datetime.now(timezone.utc),
                    )
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                await self.bot.db.audit(
                    guild_id,
                    self.bot.user.id if self.bot.user else 0,
                    "top25.void_notification_blocked",
                    f"challenge={challenge_id};user={user_id}",
                )

        teammate_rows = await self.bot.db.fetchall(
            """SELECT DISTINCT user_id
               FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1 AND squad_role='starter'
                 AND user_id NOT IN (?,?)""",
            (
                challenge_id,
                int(row["challenger_id"]),
                int(row["defender_id"]),
            ),
        )
        for teammate_row in teammate_rows:
            user_id = int(teammate_row["user_id"])
            try:
                user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                await self.send_player_dm(
                    user,
                    embed=discord.Embed(
                        title=f"🚫 Challenge #{challenge_id} Closed",
                        description=(
                            f"**Why:** {reason}\n"
                            "**Match status:** Cancelled\n"
                            "**Rank change:** None\n\n"
                            "You are no longer committed to this squad."
                        ),
                        color=discord.Color.red(),
                        timestamp=datetime.now(timezone.utc),
                    ),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                await self.bot.db.audit(
                    guild_id,
                    self.bot.user.id if self.bot.user else 0,
                    "top25.void_notification_blocked",
                    f"challenge={challenge_id};user={user_id};role=teammate",
                )
        await self.bot.db.set_setting(guild_id, notice_key, utc_now())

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
            await self.refresh_public_challenge_card(guild_id, challenge_id, destination)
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

    async def _post_challenge_recap_legacy(
        self,
        row,
        outcome: str,
        rank_movement: str,
    ) -> bool:
        """Publish the final visual recap to the public Clubhouse."""
        public_channel_id = DEFAULT_CLUBHOUSE_CHANNEL_ID
        if not public_channel_id:
            await self.post_case_update(
                row["guild_id"], row["id"], "⚠️ Public Recap Not Delivered",
                "Configure the Clubhouse route to publish public recaps.",
                discord.Color.orange(),
            )
            return False
        channel = self.bot.get_channel(int(public_channel_id))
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
                f"**Scheduled:** {self._discord_time_pair(details['scheduled_at']) if details['scheduled_at'] else 'Time arranged privately'}\n"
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

    async def _ladder_only_profile_snapshot(
        self,
        guild_id: int,
        user_id: int,
    ) -> str:
        """Render a compact Challenge Ladder profile without event statistics."""
        rank = await self.bot.db.fetchone(
            """SELECT p.rank_number
               FROM placement_rankings p
               JOIN tournaments tournament ON tournament.id=p.tournament_id
               WHERE tournament.guild_id=? AND p.user_id=?
                 AND p.rank_number IS NOT NULL
               ORDER BY p.generated_at DESC,p.tournament_id DESC
               LIMIT 1""",
            (guild_id, user_id),
        )
        stats = await self.bot.db.fetchone(
            """SELECT matches,wins,losses,games_won,games_lost,
                      current_streak,best_streak,ranks_climbed,
                      goals,assists,interceptions,saves,mvps
               FROM challenge_player_stats
               WHERE guild_id=? AND user_id=?""",
            (guild_id, user_id),
        )
        values = {
            key: int(stats[key] or 0) if stats else 0
            for key in (
                "matches",
                "wins",
                "losses",
                "games_won",
                "games_lost",
                "current_streak",
                "best_streak",
                "ranks_climbed",
                "goals",
                "assists",
                "interceptions",
                "saves",
                "mvps",
            )
        }
        win_rate = (
            round(values["wins"] / values["matches"] * 100)
            if values["matches"]
            else 0
        )
        rank_text = (
            f"#{int(rank['rank_number']):02d}"
            if rank and rank["rank_number"] is not None
            else "Unranked"
        )
        return (
            f"\U0001f3c6 **Current Rank:** {rank_text}\n"
            f"\u2694\ufe0f **Challenge Record:** "
            f"{values['wins']}-{values['losses']} ({win_rate}%)\n"
            f"\U0001f3ae **Game Record:** "
            f"{values['games_won']}-{values['games_lost']}\n"
            f"\U0001f525 **Streak:** {values['current_streak']} current "
            f"\u00b7 {values['best_streak']} best\n"
            f"\U0001f4c8 **Ranks Climbed:** {values['ranks_climbed']}\n"
            f"\u26bd {values['goals']} \u00b7 "
            f"\U0001f3af {values['assists']} \u00b7 "
            f"\U0001f6e1\ufe0f {values['interceptions']} \u00b7 "
            f"\U0001f9e4 {values['saves']} \u00b7 "
            f"\u2b50 {values['mvps']}"
        )

    async def _challenge_player_name(self, guild_id: int, user_id: int) -> str:
        """Return readable challenge identity text without relying on mentions."""
        get_guild = getattr(self.bot, "get_guild", None)
        guild = get_guild(guild_id) if callable(get_guild) else None
        member = guild.get_member(user_id) if guild is not None else None
        if member is not None:
            return discord.utils.escape_markdown(member.display_name)
        get_user = getattr(self.bot, "get_user", None)
        user = get_user(user_id) if callable(get_user) else None
        if user is not None:
            return discord.utils.escape_markdown(user.display_name)
        row = await self.bot.db.fetchone(
            """SELECT p.display_name
               FROM placement_rankings p
               JOIN tournaments tournament ON tournament.id=p.tournament_id
               WHERE tournament.guild_id=?
                 AND p.user_id=?
                 AND p.display_name IS NOT NULL
                 AND TRIM(p.display_name)<>''
               ORDER BY p.generated_at DESC,p.tournament_id DESC
               LIMIT 1""",
            (guild_id, user_id),
        )
        if row and row.keys() and "display_name" in row.keys():
            return discord.utils.escape_markdown(str(row["display_name"]))
        return f"Player {user_id}"

    async def post_challenge_recap(
        self,
        row,
        outcome: str,
        rank_movement: str,
    ) -> bool:
        """Publish an idempotent winner recap with Ladder-only profiles."""
        channel = self.bot.get_channel(DEFAULT_CLUBHOUSE_CHANNEL_ID)
        if not channel or not hasattr(channel, "send"):
            await self.post_case_update(
                int(row["guild_id"]),
                int(row["id"]),
                "\u26a0\ufe0f Public Recap Not Delivered",
                "The Clubhouse route is unavailable.",
                discord.Color.orange(),
            )
            return False
        details = await self.bot.db.fetchone(
            "SELECT * FROM ladder_challenge_details WHERE challenge_id=?",
            (int(row["id"]),),
        )
        if not details:
            return False
        challenger_snapshot = await self._ladder_only_profile_snapshot(
            int(row["guild_id"]),
            int(row["challenger_id"]),
        )
        defender_snapshot = await self._ladder_only_profile_snapshot(
            int(row["guild_id"]),
            int(row["defender_id"]),
        )
        challenger_name = await self._challenge_player_name(
            int(row["guild_id"]),
            int(row["challenger_id"]),
        )
        defender_name = await self._challenge_player_name(
            int(row["guild_id"]),
            int(row["defender_id"]),
        )
        winner_id = (
            int(row["challenger_id"])
            if int(details["challenger_score"]) > int(details["defender_score"])
            else int(row["defender_id"])
        )
        embed = discord.Embed(
            title="\U0001f3c6 LADDER CHALLENGE - OFFICIAL RESULT",
            description=(
                f"## \U0001f947 WINNER: <@{winner_id}>\n"
                f"<@{row['challenger_id']}> "
                f"**{details['challenger_score']}-"
                f"{details['defender_score']}** "
                f"<@{row['defender_id']}>\n\n"
                "\u2705 Best-of-3 evidence approved\n"
                "\U0001f4ca Ladder records and ranks updated"
            ),
            color=discord.Color.gold(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(
            name="\U0001f4c8 Official Rank Movement",
            value=rank_movement,
            inline=False,
        )
        embed.add_field(
            name=f"\u2694\ufe0f Challenger \u00b7 {challenger_name}",
            value=f"<@{row['challenger_id']}>\n{challenger_snapshot}",
            inline=True,
        )
        embed.add_field(
            name=f"\U0001f6e1\ufe0f Defender \u00b7 {defender_name}",
            value=f"<@{row['defender_id']}>\n{defender_snapshot}",
            inline=True,
        )
        if details["evidence_url"]:
            embed.add_field(
                name="\U0001f4f8 Approved Evidence",
                value=self.evidence_links(details["evidence_url"]),
                inline=False,
            )
        marker = (
            f"Globo Sports | Official Challenge #{int(row['id'])} "
            "| Ladder updated"
        )
        embed.set_footer(text=marker)
        try:
            existing = None
            if hasattr(channel, "history"):
                async for message in channel.history(limit=75):
                    if message.author.id != self.bot.user.id:
                        continue
                    if any(
                        candidate.footer
                        and candidate.footer.text
                        and f"Official Challenge #{row['id']}"
                        in candidate.footer.text
                        for candidate in message.embeds
                    ):
                        existing = message
                        break
            if existing:
                await existing.edit(embed=embed)
            else:
                await channel.send(embed=embed)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    async def refresh_latest_completed_recap_profiles(self) -> None:
        """Upgrade each server's latest completed recap once, without reposting."""
        rows = await self.bot.db.fetchall(
            """SELECT c.*
               FROM challenges c
               JOIN ladder_challenge_details details
                 ON details.challenge_id=c.id
               WHERE c.status='completed'
                 AND details.challenger_score IS NOT NULL
                 AND details.defender_score IS NOT NULL
               ORDER BY c.guild_id,c.id DESC"""
        )
        latest_by_guild = {}
        for row in rows:
            latest_by_guild.setdefault(int(row["guild_id"]), row)
        for guild_id, row in latest_by_guild.items():
            setting_key = f"ladder_profile_recap_v2_{int(row['id'])}"
            if await self.bot.db.get_setting(guild_id, setting_key):
                continue
            details = await self.bot.db.fetchone(
                """SELECT challenger_score,defender_score
                   FROM ladder_challenge_details WHERE challenge_id=?""",
                (int(row["id"]),),
            )
            if not details:
                continue
            challenger_won = (
                int(details["challenger_score"])
                > int(details["defender_score"])
            )
            if challenger_won:
                outcome = "Challenger won; rankings shifted."
                movement = (
                    f"<@{row['challenger_id']}> claimed "
                    f"**#{int(row['defender_rank']):02d}**. "
                    f"<@{row['defender_id']}> and affected ranks shifted down."
                )
            else:
                outcome = "Defender won; rankings remain unchanged."
                movement = (
                    f"<@{row['defender_id']}> defended "
                    f"**#{int(row['defender_rank']):02d}**. "
                    "No rank movement."
                )
            if await self.post_challenge_recap(row, outcome, movement):
                await self.bot.db.set_setting(
                    guild_id,
                    setting_key,
                    utc_now(),
                )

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
        window_key = self.challenge_window_key(timezone_name)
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
        if not rehearsal_active and window_key:
            challenger_window = await self.window_participation(
                interaction.guild_id,
                interaction.user.id,
                window_key,
            )
            defender_window = await self.window_participation(
                interaction.guild_id,
                defender.id,
                window_key,
            )
            if challenger_window or defender_window:
                blocked = []
                if challenger_window:
                    blocked.append(
                        f"You already used this window in Challenge #{challenger_window['challenge_id']}."
                    )
                if defender_window:
                    blocked.append(
                        f"{defender.mention} already used this window in Challenge "
                        f"#{defender_window['challenge_id']}."
                    )
                await interaction.response.send_message(
                    "❌ **One challenge involvement per window.**\n"
                    + "\n".join(blocked)
                    + (
                        "\nAn unplayed decline or void releases the challenger's attempt, "
                        "but the defender remains protected for that window."
                    ),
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
        if window_key:
            await self.bot.db.execute(
                """INSERT INTO ladder_window_participation(
                       guild_id,window_key,user_id,challenge_id,role,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (
                    interaction.guild_id,
                    window_key,
                    interaction.user.id,
                    challenge_id,
                    "challenger",
                    utc_now(),
                ),
            )
            await self.bot.db.execute(
                """INSERT INTO ladder_window_participation(
                       guild_id,window_key,user_id,challenge_id,role,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (
                    interaction.guild_id,
                    window_key,
                    defender.id,
                    challenge_id,
                    "defender",
                    utc_now(),
                ),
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
                f"**Deadline:** {self._discord_time_pair(deadline.isoformat())}\n"
                f"**Window:** {window}"
            ),
            discord.Color.from_rgb(186, 56, 255),
        )
        embed = discord.Embed(
            title="⚔️ Challenge Issued",
            description=(
                f"{interaction.user.mention} challenged {defender.mention} for **#{target['rank_number']}**.\n\n"
                f"⏳ Hard deadline: {self._discord_time_pair(deadline.isoformat())}\n"
                "⚡ Preferred pace: accept in 30m, offer times in 1h, lock kickoff within 24h.\n"
                "👑 Defender: accept the challenge.\n"
                "👥 Both captains: pick your 2 teammates.\n"
                "🕒 Challenged player offers 3 times; challenger locks 1 certified 6/6 time.\n"
                "🏟️ All 6 starters check in before playing.\n"
                "📸 Upload every individual-game scoreboard."
            ),
            color=discord.Color.from_rgb(186, 56, 255),
        )
        posted_to = None
        clubhouse = interaction.guild.get_channel(DEFAULT_CLUBHOUSE_CHANNEL_ID)
        if clubhouse is None:
            try:
                clubhouse = await interaction.guild.fetch_channel(
                    DEFAULT_CLUBHOUSE_CHANNEL_ID,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                clubhouse = None
        if hasattr(clubhouse, "send"):
            try:
                posted_to = await clubhouse.send(embed=embed)
            except (discord.Forbidden, discord.HTTPException):
                posted_to = None
        if posted_to is not None:
            await interaction.response.send_message(
                f"✅ Challenge issued and posted in {posted_to.channel.mention}.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(embed=embed)
        try:
            dm_embed = discord.Embed(
                title=f"⚔️ Globo Sports Challenge #{challenge_id}",
                description=(
                    f"**{interaction.user.display_name}** challenged you for **#{target['rank_number']}**.\n\n"
                    "Press **Accept Challenge** only if you are ready to offer match times now.\n"
                    "If you cannot offer reasonable times, use **Decline Challenge** instead."
                ),
                color=discord.Color.from_rgb(186, 56, 255),
                timestamp=datetime.now(timezone.utc),
            )
            dm_embed.add_field(
                name="⏳ Deadline",
                value=self._discord_time_pair(deadline.isoformat()),
                inline=False,
            )
            dm_embed.set_footer(text="Globo Sports • Private challenge invite")
            await self.send_player_dm(defender,
                embed=dm_embed,
                view=DefenderActionDMView(self),
            )
        except discord.HTTPException:
            pass

    @top25.command(name="challenge", description="Challenge an eligible ladder opponent.")
    async def challenge(self, interaction: discord.Interaction, defender: discord.Member):
        await self.create_challenge(interaction, defender)

    async def send_defender_time_prompt_dm(
        self,
        guild: discord.Guild,
        challenge_id: int,
        defender_id: int,
    ) -> None:
        member = guild.get_member(defender_id)
        if member is None:
            try:
                member = await guild.fetch_member(defender_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                return
        embed = discord.Embed(
            title=f"🕒 Set Match Times — Challenge #{challenge_id}",
            description=(
                "You accepted the challenge. Now offer **3 reasonable match times**.\n\n"
                "The defender controls the official time options. Once the challenger locks "
                "one time, both captains pick teammates who can actually make it.\n\n"
                "If something came up and you can no longer play, press "
                "**Withdraw Challenge**. This uses your one monthly decline."
            ),
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Globo Sports • Defender offers times, Challenger locks one, teammates confirm")
        try:
            await self.send_player_dm(
                member,
                embed=embed,
                view=DefenderTimesDMView(self),
            )
        except discord.HTTPException:
            pass

    async def send_locked_time_reconfirmation_dms(
        self,
        guild: discord.Guild | None,
        challenge_id: int,
    ) -> None:
        """After kickoff locks, notify only teammates who have not accepted yet."""
        if guild is None:
            return
        rows = await self.bot.db.fetchall(
            """SELECT side,squad_role,user_id,response_status
               FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND active=1 AND squad_role='starter'
               ORDER BY side,user_id""",
            (challenge_id,),
        )
        if not rows:
            return
        challenge = await self.bot.db.fetchone(
            "SELECT challenger_id,defender_id FROM challenges WHERE id=?",
            (challenge_id,),
        )
        if not challenge:
            return
        grouped: dict[str, list[discord.Member]] = {"challenger": [], "defender": []}
        for row in rows:
            if row["response_status"] == "accepted":
                continue
            member = guild.get_member(int(row["user_id"]))
            if member is None:
                try:
                    member = await guild.fetch_member(int(row["user_id"]))
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    continue
            grouped.setdefault(row["side"], []).append(member)
        for side, members in grouped.items():
            if not members:
                continue
            captain_id = int(challenge["challenger_id"] if side == "challenger" else challenge["defender_id"])
            captain = guild.get_member(captain_id)
            if captain is None:
                try:
                    captain = await guild.fetch_member(captain_id)
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    continue
            await self.send_teammate_consent_dms(
                guild,
                challenge_id,
                side,
                captain,
                members,
            )

    async def send_captain_squad_prompt_dms(
        self,
        guild: discord.Guild | None,
        challenge_id: int,
        challenger_id: int,
        defender_id: int,
    ) -> None:
        if guild is None:
            return
        time_row = await self.bot.db.fetchone(
            "SELECT scheduled_at FROM ladder_challenge_details WHERE challenge_id=?",
            (challenge_id,),
        )
        locked_time_text = "Not locked yet"
        if time_row and time_row["scheduled_at"]:
            locked_time_text = self._discord_time_pair(time_row["scheduled_at"])

        view = CaptainSquadDMView(self, challenge_id)
        for user_id in (challenger_id, defender_id):
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    continue
            embed = discord.Embed(
                title=f"👥 Pick Your 3v3 Squad — Challenge #{challenge_id}",
                description=(
                    f"**Locked time:** {locked_time_text}\n\n"
                    "Pick your **two teammates** using the buttons below. You do **not** "
                    "need to open the Challenge Center link to finish this step.\n\n"
                    "After you pick them, Globo Bot privately DMs each teammate with the "
                    "match time/date. They press **Accept Spot** or **Decline Spot**. "
                    "If someone declines, pick a replacement until all 6 starters are confirmed."
                ),
                color=discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_footer(text="Globo Sports • Captains pick, teammates approve")
            try:
                await self.send_player_dm(member, embed=embed, view=view)
            except discord.HTTPException:
                continue

    async def show_withdrawal_confirmation(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        """Explain the consequence before consuming the monthly decline."""

        async def reply(*, content=None, embed=None, view=None) -> None:
            kwargs: dict[str, object] = {}
            if content is not None:
                kwargs["content"] = content
            if embed is not None:
                kwargs["embed"] = embed
            if view is not None:
                kwargs["view"] = view
            if interaction.guild is not None:
                kwargs["ephemeral"] = True
            if interaction.response.is_done():
                await interaction.followup.send(**kwargs)
            else:
                await interaction.response.send_message(**kwargs)

        row = await self.bot.db.fetchone(
            """SELECT c.*,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (challenge_id,),
        )
        if (
            not row
            or int(row["defender_id"]) != interaction.user.id
            or row["status"] not in ("pending", "accepted", "scheduled")
            or (
                interaction.guild_id is not None
                and int(row["guild_id"]) != interaction.guild_id
            )
        ):
            await reply(
                content=(
                    "That challenge can no longer be declined. Once gameplay "
                    "or screenshot evidence begins, only staff can resolve it."
                )
            )
            return

        evidence = await self.bot.db.fetchone(
            """SELECT COUNT(*) AS count
               FROM ladder_evidence_packages p
               JOIN ladder_evidence_items i ON i.package_id=p.id
               WHERE p.challenge_id=?""",
            (challenge_id,),
        )
        if int(evidence["count"] if evidence else 0) > 0:
            await reply(
                content=(
                    "Screenshot evidence already exists for this challenge. "
                    "It cannot be withdrawn; staff must review the match."
                )
            )
            return

        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?",
            (int(row["guild_id"]),),
        )
        timezone_name = (
            settings["timezone"]
            if settings and settings["timezone"]
            else "America/New_York"
        )
        month_key = self.monthly_ladder_key(timezone_name)
        used = await self.monthly_defender_declines(
            int(row["guild_id"]),
            int(row["defender_id"]),
            month_key,
        )
        if used >= 1:
            await reply(
                content=(
                    "❌ You already used your monthly challenge decline. "
                    "Contact staff if a genuine emergency prevents you from playing."
                )
            )
            return

        accepted_text = (
            "\n\n**This challenge was already accepted.** Its locked time, squad "
            "invitations, and public Live Card will be closed."
            if row["status"] != "pending"
            else ""
        )
        embed = discord.Embed(
            title=f"⚠️ Withdraw Challenge #{challenge_id}?",
            description=(
                "This will use your **one monthly decline**.\n"
                "• No rank will change.\n"
                "• The Challenger may issue another eligible challenge.\n"
                "• Both captains and all selected teammates will be notified.\n"
                "• The Live Card will move to the permanent archive."
                f"{accepted_text}\n\n"
                "Press the red confirmation button only if you cannot play."
            ),
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )
        await reply(
            embed=embed,
            view=ConfirmDefenderWithdrawalView(
                self,
                challenge_id,
                int(row["defender_id"]),
            ),
        )

    async def decline_challenge(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        *,
        reason: str = "Defender declined the challenge.",
    ) -> None:
        async def reply(content: str) -> None:
            kwargs: dict[str, object] = {"content": content}
            if interaction.guild is not None:
                kwargs["ephemeral"] = True
            if interaction.response.is_done():
                await interaction.followup.send(**kwargs)
            else:
                await interaction.response.send_message(**kwargs)

        row = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=?",
            (challenge_id,),
        )
        if (
            not row
            or row["defender_id"] != interaction.user.id
            or row["status"] not in ("pending", "accepted", "scheduled")
            or (
                interaction.guild_id is not None
                and int(row["guild_id"]) != interaction.guild_id
            )
        ):
            await reply(
                "That challenge can no longer be declined. Once gameplay or "
                "screenshot evidence begins, only staff can resolve it."
            )
            return
        guild_id = int(row["guild_id"])
        evidence = await self.bot.db.fetchone(
            """SELECT COUNT(*) AS count
               FROM ladder_evidence_packages p
               JOIN ladder_evidence_items i ON i.package_id=p.id
               WHERE p.challenge_id=?""",
            (challenge_id,),
        )
        if int(evidence["count"] if evidence else 0) > 0:
            await reply(
                "Screenshot evidence already exists for this challenge. "
                "It cannot be withdrawn; staff must review the match."
            )
            return
        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?",
            (guild_id,),
        )
        timezone_name = settings["timezone"] if settings and settings["timezone"] else "America/New_York"
        month_key = self.monthly_ladder_key(timezone_name)
        used = await self.monthly_defender_declines(
            guild_id,
            int(row["defender_id"]),
            month_key,
        )
        if used >= 1:
            await reply(
                "❌ You already used your monthly challenge decline. "
                "If you are challenged again this month, you must accept and offer reasonable times. "
                "If there is an emergency, contact staff."
            )
            return
        await self.bot.db.execute(
            "UPDATE challenges SET status='void',completed_at=? WHERE id=?",
            (utc_now(), challenge_id),
        )
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO ladder_challenge_declines(
                   guild_id,challenge_id,defender_id,challenger_id,month_key,reason,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                guild_id,
                challenge_id,
                int(row["defender_id"]),
                int(row["challenger_id"]),
                month_key,
                reason[:500],
                utc_now(),
            ),
        )
        await self.bot.db.audit(
            guild_id,
            interaction.user.id,
            "top25.challenge_declined",
            (
                f"challenge={challenge_id};month={month_key};"
                f"used={used + 1};previous_status={row['status']}"
            ),
        )
        await self.post_case_update(
            guild_id,
            challenge_id,
            "❌ Challenge Declined — Monthly Decline Used",
            (
                f"**Defender:** <@{row['defender_id']}>\n"
                f"**Challenger:** <@{row['challenger_id']}>\n"
                f"**Month:** `{month_key}`\n\n"
                "This player used their one allowed challenge decline for the "
                "month. The challenge, selected squads, and locked time are closed. "
                "If challenged again this month, they must accept and offer reasonable times."
            ),
            discord.Color.red(),
        )
        await self.notify_voided_challenge(
            guild_id,
            challenge_id,
            reason=reason,
            decline_used=True,
        )
        await reply(
            f"❌ Challenge **#{challenge_id}** closed. Your monthly decline was used, "
            "everyone involved was notified, and the Challenger may try another "
            "eligible opponent."
        )

    async def accept_challenge(self, interaction: discord.Interaction, challenge_id: int) -> None:
        async def reply(content: str) -> None:
            kwargs: dict[str, object] = {"content": content}
            if interaction.guild is not None:
                kwargs["ephemeral"] = True
            if interaction.response.is_done():
                await interaction.followup.send(**kwargs)
            else:
                await interaction.response.send_message(**kwargs)

        row = await self.bot.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        if (
            not row
            or row["defender_id"] != interaction.user.id
            or row["status"] != "pending"
            or (
                interaction.guild_id is not None
                and int(row["guild_id"]) != interaction.guild_id
            )
        ):
            await reply("That pending challenge is not available to you.")
            return

        guild_id = int(row["guild_id"])
        guild = interaction.guild or self.bot.get_guild(guild_id)
        if guild is None:
            await reply(
                "I found this challenge, but I cannot load the Globo Sports server right now. "
                "Try again from inside the server."
            )
            return

        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if onboarding:
            if interaction.guild is not None:
                if not await onboarding.require_competition_eligibility(interaction):
                    return
            else:
                member = guild.get_member(interaction.user.id)
                if member is None:
                    try:
                        member = await guild.fetch_member(interaction.user.id)
                    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                        member = None
                if member is None:
                    await reply("I could not verify your Globo Sports membership. Try again inside the server.")
                    return
                status = await onboarding.competition_eligibility(member)
                if not status["eligible"]:
                    await reply(
                        "Your five-step Player Card eligibility is incomplete, so this challenge cannot be accepted yet."
                    )
                    return

        if not interaction.response.is_done():
            await self.show_defender_time_presets(interaction, challenge_id)
            # The response is acknowledged first to stay inside Discord's
            # interaction deadline. Acceptance is then stored even if the
            # defender closes the preset picker without submitting times.
            await self.bot.db.execute(
                "UPDATE challenges SET status='accepted' WHERE id=? AND status='pending'",
                (challenge_id,),
            )
            await self.bot.db.audit(
                guild_id,
                interaction.user.id,
                "top25.challenge_accepted_awaiting_times",
                f"challenge={challenge_id}",
            )
            await self.refresh_public_challenge_card(guild_id, challenge_id)
            return

        await self.bot.db.execute(
            "UPDATE challenges SET status='accepted' WHERE id=? AND status='pending'",
            (challenge_id,),
        )
        await self.bot.db.audit(
            guild_id,
            interaction.user.id,
            "top25.challenge_accepted_awaiting_times",
            f"challenge={challenge_id}",
        )
        await self.send_defender_time_prompt_dm(
            guild,
            challenge_id,
            int(row["defender_id"]),
        )
        await reply(
            f"🕒 Challenge **#{challenge_id}** is waiting on your 3 offered match times.\n"
            "Press **4. Set Match Time** and submit the times to accept fully, or use your monthly decline."
        )
        await self.refresh_public_challenge_card(guild_id, challenge_id)

    @top25.command(name="accept", description="Accept a pending challenge.")
    async def accept(self, interaction: discord.Interaction, challenge_id: int):
        await self.accept_challenge(interaction, challenge_id)

    @top25.command(
        name="decline",
        description="Decline or withdraw before gameplay using your monthly decline.",
    )
    async def decline(self, interaction: discord.Interaction, challenge_id: int):
        await self.show_withdrawal_confirmation(
            interaction,
            challenge_id,
        )

    async def propose_time(self, interaction: discord.Interaction, challenge_id: int, when: str):
        await interaction.response.send_message(
            "Use **4. Set Match Time** in the Challenge Center. "
            "It collects the required three choices across two dates and "
            "prevents incomplete scheduling.",
            ephemeral=True,
        )

    async def confirm_time(self, interaction: discord.Interaction, challenge_id: int):
        await interaction.response.send_message(
            "Use **4. Set Match Time** in the Challenge Center "
            "and select one of the Defender’s three options.",
            ephemeral=True,
        )

    async def invoke_check_in(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
    ) -> None:
        """Invoke the slash-command implementation safely from Discord buttons."""
        await self.check_in.callback(self, interaction, challenge_id)

    @top25.command(name="check-in", description="Check in for your active ladder match.")
    async def check_in(self, interaction: discord.Interaction, challenge_id: int):
        row = await self.bot.db.fetchone(
            """SELECT c.*,d.scheduled_at FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (challenge_id,),
        )
        guild = (
            interaction.guild
            if interaction.guild is not None
            else self.bot.get_guild(int(row["guild_id"])) if row else None
        )
        if guild is None:
            await interaction.response.send_message(
                "I could not access the Globo Sports server. Please try again "
                "from your Live Challenge Card."
            )
            return
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            interaction.guild is not None
            and onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return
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
        member_status = await self.bot.db.fetchone(
            """SELECT response_status FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (challenge_id, interaction.user.id),
        )
        if not member_status or member_status["response_status"] != "accepted":
            await interaction.response.send_message(
                "Press **Accept Spot** before match check-in.",
                ephemeral=True,
            )
            return
        security_error = await self.validate_ladder_squad_security(
            guild, challenge_id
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
        opens = scheduled.astimezone(timezone.utc) - timedelta(hours=2)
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
            guild.id,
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
        if all(item["archive_hash"] and item["archive_url"] for item in items):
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
        payload_hashes: list[str] = []
        payload_visuals: list[str | None] = []
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for item in items:
                try:
                    async with session.get(item["source_url"]) as response:
                        payload = await response.read() if response.status == 200 else b""
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    payload = b""
                digest = hashlib.sha256(payload).hexdigest()
                current_visual = ladder_evidence_visual_hash(payload)
                if digest != item["content_hash"]:
                    stored_visual = item["perceptual_hash"]
                    if (
                        not current_visual
                        or not stored_visual
                        or ladder_evidence_visual_distance(
                            current_visual, stored_visual
                        ) > 36
                    ):
                        raise ValueError(
                            f"Game {item['game_number']} could not be verified."
                        )
                payloads.append(payload)
                payload_hashes.append(digest)
                payload_visuals.append(current_visual)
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
        for expected_hash, expected_visual, attachment in zip(
            payload_hashes, payload_visuals, archived.attachments
        ):
            copied = await attachment.read(use_cached=True)
            digest = hashlib.sha256(copied).hexdigest()
            if digest != expected_hash:
                archived_visual = ladder_evidence_visual_hash(copied)
                if (
                    not expected_visual
                    or not archived_visual
                    or ladder_evidence_visual_distance(
                        expected_visual, archived_visual
                    ) > 36
                ):
                    raise ValueError(
                        "An archived file does not match its source."
                    )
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

    async def _remove_archived_ladder_source_submission(
        self,
        package_id: int,
    ) -> bool:
        """Remove a Results post only after every screenshot is safely archived."""
        package = await self.bot.db.fetchone(
            """SELECT id,guild_id,challenge_id,status,reviewed_by,
                      source_channel_id,source_message_id
               FROM ladder_evidence_packages
               WHERE id=?""",
            (package_id,),
        )
        if (
            not package
            or str(package["status"]) != "approved"
            or not package["source_channel_id"]
            or not package["source_message_id"]
        ):
            return False
        counts = await self.bot.db.fetchone(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN archive_channel_id IS NOT NULL
                                    AND archive_message_id IS NOT NULL
                                    AND archive_url IS NOT NULL
                                    AND archive_hash IS NOT NULL
                               THEN 1 ELSE 0 END) AS archived
               FROM ladder_evidence_items
               WHERE package_id=?""",
            (package_id,),
        )
        total = int(counts["total"] or 0) if counts else 0
        archived = int(counts["archived"] or 0) if counts else 0
        if total not in (2, 3) or archived != total:
            return False

        channel_id_value = int(package["source_channel_id"])
        message_id = int(package["source_message_id"])
        channel = self.bot.get_channel(channel_id_value)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id_value)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False
        if not hasattr(channel, "fetch_message"):
            return False
        try:
            message = await channel.fetch_message(message_id)
            await message.delete()
        except discord.NotFound:
            # The post was already removed by staff or a previous interrupted pass.
            pass
        except (discord.Forbidden, discord.HTTPException):
            return False

        actor_id = int(
            package["reviewed_by"]
            or getattr(getattr(self.bot, "user", None), "id", 0)
        )
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO ladder_evidence_events(
                   guild_id,challenge_id,package_id,event_type,actor_id,
                   details,request_key,created_at)
               VALUES(?,?,?,'source_removed',?,?,?,?)""",
            (
                int(package["guild_id"]),
                int(package["challenge_id"]),
                int(package["id"]),
                actor_id,
                json.dumps(
                    {
                        "source_channel_id": channel_id_value,
                        "source_message_id": message_id,
                    }
                ),
                f"ladder-source-removed:{int(package['id'])}",
                utc_now(),
            ),
        )
        return True

    async def reconcile_approved_ladder_submissions(self) -> None:
        """Retry cleanup for approved packages without touching pending evidence."""
        rows = await self.bot.db.fetchall(
            """SELECT p.id
               FROM ladder_evidence_packages AS p
               WHERE p.status='approved'
                 AND p.source_channel_id IS NOT NULL
                 AND p.source_message_id IS NOT NULL
                 AND NOT EXISTS (
                     SELECT 1
                     FROM ladder_evidence_events AS e
                     WHERE e.package_id=p.id
                       AND e.event_type='source_removed'
                 )
                 AND EXISTS (
                     SELECT 1
                     FROM ladder_evidence_items AS i
                     WHERE i.package_id=p.id
                 )
                 AND NOT EXISTS (
                     SELECT 1
                     FROM ladder_evidence_items AS i
                     WHERE i.package_id=p.id
                       AND (
                           i.archive_channel_id IS NULL
                           OR i.archive_message_id IS NULL
                           OR i.archive_url IS NULL
                           OR i.archive_hash IS NULL
                       )
                 )
               ORDER BY p.reviewed_at,p.id
               LIMIT 20"""
        )
        for row in rows:
            removed = await self._remove_archived_ladder_source_submission(
                int(row["id"])
            )
            if not removed:
                logging.warning(
                    "Approved Ladder package P%s remains in Results; "
                    "cleanup will retry.",
                    row["id"],
                )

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
            if not await self._remove_archived_ladder_source_submission(
                int(package["id"])
            ):
                logging.warning(
                    "Approved Ladder package P%s remains in Results; "
                    "the cleanup worker will retry.",
                    package["id"],
                )
            await self.bot.db.audit(
                interaction.guild_id,
                interaction.user.id,
                "top25.evidence_approved",
                f"challenge={challenge_id};package={package_id}",
            )
            badge_cog = self.bot.get_cog("ChallengeBadgeCog")
            if badge_cog:
                try:
                    await badge_cog.dispatch_pending_announcements(
                        interaction.guild_id
                    )
                    await badge_cog.dispatch_pending_private_badges(
                        interaction.guild_id,
                        challenge_id,
                    )
                except Exception:
                    # Badge delivery is retryable presentation work;
                    # it must never roll back an approved Ladder result.
                    pass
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

    async def refresh_ladder_board(self, guild_id: int, *, force: bool = False) -> None:
        now = datetime.now(timezone.utc)
        last = self._ladder_refresh_last.get(guild_id)
        if (
            not force
            and last
            and (now - last).total_seconds() < self._ladder_refresh_min_seconds
        ):
            task = self._ladder_refresh_tasks.get(guild_id)
            if not task or task.done():
                delay = max(
                    1,
                    self._ladder_refresh_min_seconds
                    - int((now - last).total_seconds()),
                )
                self._ladder_refresh_tasks[guild_id] = self.bot.loop.create_task(
                    self._refresh_ladder_board_after_delay(guild_id, delay)
                )
            return
        self._ladder_refresh_last[guild_id] = now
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

    async def _refresh_ladder_board_after_delay(self, guild_id: int, delay: int) -> None:
        await asyncio.sleep(delay)
        await self.refresh_ladder_board(guild_id, force=True)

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
        badge_cog = self.bot.get_cog("ChallengeBadgeCog")
        if badge_cog:
            try:
                await badge_cog.dispatch_pending_announcements(
                    interaction.guild_id
                )
                await badge_cog.dispatch_pending_private_badges(
                    interaction.guild_id,
                    challenge_id,
                )
            except Exception:
                # Result approval is authoritative. Presentation retries from
                # the background worker without rolling competitive state back.
                pass
        await interaction.followup.send(
            f"🏆 Challenge **#{challenge_id}** approved. {outcome}",
            ephemeral=True,
        )

    @top25.command(name="void", description="Void a challenge without changing ranks.")
    async def void_challenge(self, interaction: discord.Interaction, challenge_id: int, reason: str):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone(
            """SELECT status,challenger_id,defender_id
               FROM challenges WHERE id=? AND guild_id=?""",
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
        decline_row = await self.bot.db.fetchone(
            "SELECT 1 FROM ladder_challenge_declines WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.notify_voided_challenge(
            interaction.guild_id,
            challenge_id,
            reason=reason,
            decline_used=bool(decline_row),
        )
        await interaction.response.send_message(f"🚫 Challenge **#{challenge_id}** voided.", ephemeral=True)

    @top25.command(name="release-teammate", description="Captain/staff: release a 3v3 teammate spot for replacement.")
    @app_commands.describe(
        challenge_id="Challenge number",
        player="Selected teammate to release",
        reason="Short reason shown in the audit log",
    )
    async def release_teammate(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        player: discord.Member,
        reason: str = "Unavailable",
    ):
        if interaction.guild is None or interaction.guild_id is None:
            await interaction.response.send_message(
                "Use this command inside the Globo Sports server.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = await self.bot.db.fetchone(
            """SELECT c.id,c.guild_id,c.status,c.challenger_id,c.defender_id,
                      r.side,r.squad_role,r.response_status,r.active,
                      d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.user_id=? AND r.active=1
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (player.id, challenge_id, interaction.guild_id),
        )
        if not row:
            await interaction.followup.send(
                "That player is not an active selected teammate on this challenge.",
                ephemeral=True,
            )
            return
        if row["squad_role"] == "captain":
            await interaction.followup.send(
                "Captains cannot be released from their own challenge squad. Staff should void the challenge if a captain cannot play.",
                ephemeral=True,
            )
            return
        if row["status"] != "accepted":
            await interaction.followup.send(
                f"Challenge #{challenge_id} is **{row['status']}**. Release is only available before the match goes live.",
                ephemeral=True,
            )
            return
        captain_id = (
            int(row["challenger_id"])
            if row["side"] == "challenger"
            else int(row["defender_id"])
        )
        is_captain = interaction.user.id == captain_id
        is_staff = await require_staff(interaction, silent=True)
        if not is_captain and not is_staff:
            await interaction.followup.send(
                "Only that squad captain or staff can release this teammate spot.",
                ephemeral=True,
            )
            return
        now = utc_now()
        await self.bot.db.execute(
            """UPDATE ladder_challenge_roster_members
               SET response_status='declined',
                   response_reason='released',
                   responded_at=?,
                   active=0
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (now, challenge_id, player.id),
        )
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_checkins WHERE challenge_id=? AND user_id=?",
            (challenge_id, player.id),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads
               SET locked_at=NULL,updated_by=?,updated_at=?
               WHERE challenge_id=? AND side=?""",
            (interaction.user.id, now, challenge_id, row["side"]),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.teammate_released",
            f"challenge={challenge_id};player={player.id};side={row['side']};reason={reason[:300]}",
        )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "\U0001f501 Teammate Released - Replacement Needed",
            (
                f"**Released player:** {player.mention}\n"
                f"**Squad:** {row['side']}\n"
                f"**By:** {interaction.user.mention}\n"
                f"**Reason:** {reason[:300] or 'Unavailable'}\n\n"
                f"<@{captain_id}> should press **Pick Squad** and choose a replacement. "
                "The locked match time remains unchanged."
            ),
            discord.Color.orange(),
        )
        await self.notify_squad_captain_of_teammate_response(
            interaction.guild,
            challenge_id,
            captain_id,
            player,
            row["side"],
            "released",
        )
        await self.refresh_public_challenge_card(interaction.guild_id, challenge_id)
        await interaction.followup.send(
            f"? {player.mention} was released from Challenge **#{challenge_id}**. Press **Pick Squad** to choose the replacement.",
            ephemeral=True,
        )

    @top25.command(name="schedule-reset", description="Staff: reopen 3v3 scheduling and clear stale availability/check-ins.")
    async def schedule_reset(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        reason: str,
    ):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, interaction.guild_id),
        )
        if not row:
            await interaction.followup.send("Challenge not found in this server.", ephemeral=True)
            return
        if row["status"] not in ("accepted", "scheduled", "live", "overdue"):
            await interaction.followup.send(
                f"Challenge is **{row['status']}** and cannot be reopened for scheduling.",
                ephemeral=True,
            )
            return
        now = utc_now()
        await self.bot.db.execute(
            "UPDATE challenges SET status='accepted',completed_at=NULL WHERE id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details
               SET proposed_times='',scheduled_at=NULL,
                   challenger_checked_in_at=NULL,defender_checked_in_at=NULL,
                   review_note=?,reviewed_by=?,reviewed_at=?
               WHERE challenge_id=?""",
            (f"Scheduling reset: {reason}"[:500], interaction.user.id, now, challenge_id),
        )
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_availability WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_checkins WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            "DELETE FROM ladder_challenge_notifications WHERE challenge_id=?",
            (challenge_id,),
        )
        await self.bot.db.execute(
            "DELETE FROM guild_settings WHERE guild_id=? AND setting_key LIKE ?",
            (guild_id, f"ladder_nudge:{challenge_id}:%"),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_squads
               SET locked_at=NULL,updated_by=?,updated_at=?
               WHERE challenge_id=?""",
            (interaction.user.id, now, challenge_id),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.schedule_reset",
            f"challenge={challenge_id};reason={reason[:300]}",
        )
        await self.post_case_update(
            interaction.guild_id,
            challenge_id,
            "🕒 Scheduling Reopened",
            (
                f"**Staff:** {interaction.user.mention}\n"
                f"**Reason:** {reason}\n\n"
                "Previous time options, availability, check-ins, and reminders were cleared. "
                "Both squads remain registered, but unlocked. challenged player should offer new times."
            ),
            discord.Color.orange(),
        )
        await interaction.followup.send(
            f"✅ Challenge **#{challenge_id}** scheduling reset. challenged player can offer new times.",
            ephemeral=True,
        )

    @top25.command(name="forfeit", description="Record failure-to-show and automatically swap/award the challenged rank.")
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
        badges = await self.bot.db.fetchall(
            """SELECT a.badge_code,a.rarity,MIN(a.created_at) earned_at
               FROM badge_award_events a
               WHERE a.guild_id=? AND a.user_id=? AND a.event_type='APPLY'
                 AND NOT EXISTS(
                   SELECT 1 FROM badge_award_events r
                   WHERE r.reverses_event_id=a.id AND r.event_type='REVERSE'
                 )
               GROUP BY a.badge_code,a.rarity""",
            (interaction.guild_id, member.id),
        )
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
        unlocked = sorted(
            (
                BADGES_BY_CODE[row["badge_code"]]
                for row in badges
                if row["badge_code"] in BADGES_BY_CODE
            ),
            key=lambda badge: (
                RARITY_ORDER[badge.rarity],
                badge.name.casefold(),
            ),
            reverse=True,
        )
        embed.add_field(
            name=f"🏅 Hidden Badges · {len(unlocked)}",
            value=(
                "\n".join(
                    f"{RARITY_STYLE[badge.rarity][0]} {badge.emoji} "
                    f"**{badge.name}**"
                    for badge in unlocked[:5]
                )
                + (
                    f"\n✨ +{len(unlocked) - 5} more · `/badge showcase`"
                    if len(unlocked) > 5
                    else ""
                )
            )
            or "🔒 None discovered yet.",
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
                "Use the buttons in order. The bot will only show actions "
                "that match your role in the challenge.\n\n"
                f"📘 **Rules:** {channel_mention('competition_rules')}\n"
                "Read the official rules before issuing or accepting a challenge."
            ),
            color=color,
        )
        embed.add_field(
            name="🎮 Player Flow",
            value=(
                "**1. Start Challenge** — challenge an eligible opponent\n"
                "**2. Respond** — accept a challenge or use your monthly decline\n"
                "**3. My Live Card** — see exactly what your challenge needs next\n"
                "**4. Match Time** — defender offers three times; challenger locks one\n"
                "**5. Pick Squad** — captains choose two teammates for that time"
            ),
            inline=False,
        )
        embed.add_field(
            name="🏟️ Match Day",
            value=(
                "**6. Teammates Confirm** — private accept/decline buttons expire after 60 minutes\n"
                "**7. Check In** — all six starters confirm before play\n"
                "**8. Send Screenshots** — upload every Best-of-3 scoreboard\n"
                "**Then staff approves** — only approved evidence moves ranks"
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Quick Links",
            value=(
                "Use **Official Top 25** for the live rankings. "
                "Use **Official Rules** if you are unsure what is allowed."
            ),
            inline=False,
        )
        if CHALLENGE_CENTER_COVER.is_file():
            embed.set_image(url="attachment://ladder-challenge-center.png")
        embed.set_footer(
            text="Globo Sports • Simple challenge flow • Staff-approved rank movement"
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
        live_cards_channel: discord.TextChannel | None = None,
        force_new: bool = False,
    ):
        if not await require_staff(interaction):
            return
        previous_settings = await self.bot.db.fetchone(
            """SELECT channel_id,panel_thread_id,leaderboard_channel_id,live_card_channel_id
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
               guild_id,channel_id,staff_channel_id,leaderboard_channel_id,
               live_card_channel_id,timezone,updated_at)
               VALUES(?,?,?,?,?,'America/New_York',?)
               ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,
               staff_channel_id=excluded.staff_channel_id,
               leaderboard_channel_id=excluded.leaderboard_channel_id,
               live_card_channel_id=excluded.live_card_channel_id,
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
                (
                    live_cards_channel.id
                    if live_cards_channel
                    else (
                        int(previous_settings["live_card_channel_id"])
                        if previous_settings
                        and previous_settings["live_card_channel_id"]
                        else None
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
        live_card_label = (
            f"\n🪪 Live challenge cards: <#{live_cards_channel.id}>"
            if live_cards_channel
            else (
                f"\n🪪 Live challenge cards: <#{int(previous_settings['live_card_channel_id'])}>"
                if previous_settings and previous_settings["live_card_channel_id"]
                else "\n🪪 Live challenge cards: using Challenge Center fallback"
            )
        )
        await interaction.followup.send(
            (
                f"✅ Challenge Center ready: {message.jump_url}\n"
                f"📋 Visual staff updates: <#{staff_channel.id if staff_channel else DEFAULT_STAFF_TICKET_CHANNEL_ID}>\n"
                f"🏆 Live rankings: [Open Live Top 25]({live_rankings_url})"
                f"{live_card_label}"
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
                "Player version: simple on purpose. The bot handles the workflow; "
                "staff enforcement notes stay behind the scenes."
            ),
            color=discord.Color.from_rgb(122, 90, 248),
        )
        embed.add_field(
            name="⚔️ How Ladder Challenges Work",
            value=(
                "1. Challenge someone up to **3 ranks above** you.\n"
                "2. Defender accepts and offers **3 match times**.\n"
                "3. Challenger locks one time.\n"
                "4. Each captain picks **2 teammates** for that time.\n"
                "5. Teammates accept or decline privately.\n"
                "6. All 6 players check in, then play **Best of 3**.\n"
                "7. Upload every final scoreboard screenshot.\n"
                "8. Staff approves; stats and ranks update automatically."
            ),
            inline=False,
        )
        embed.add_field(
            name="👥 Squad Rules",
            value=(
                "• Captains must play every game.\n"
                "• Challenger teammates must rank below the Challenger or be Unranked.\n"
                "• Defender may bring any eligible Verified Cardholder.\n"
                "• Nobody can be on both squads.\n"
                "• Teammate invitations expire after **60 minutes**.\n"
                "• A decline, expiry, or captain release returns that spot for replacement.\n"
                "• A defender may be challenged only once in each window.\n"
                "• A challenger may retry after an **unplayed** decline or void while the window is open.\n"
                "• Once a challenge is played, that challenger has used the window attempt.\n"
                "• Teammates may play in multiple matches."
            ),
            inline=False,
        )
        embed.add_field(
            name="🕒 Deadlines & Responsibility",
            value=(
                "• The full challenge must be completed within **7 days**.\n"
                "• A defender may decline **once per month**; that also protects them for the rest of that window.\n"
                "• If challenged in the second monthly window after using the decline, they must accept and appear.\n"
                "• Before acceptance, 24 hours without a response uses the monthly decline.\n"
                "• If that decline was already used, no-response forfeits the challenged rank.\n"
                "• A defender may use that monthly decline after accepting if availability changes.\n"
                "• Withdrawal closes the time and squads with no rank change.\n"
                "• Once gameplay or screenshot evidence begins, withdrawal is locked and staff reviews the outcome."
            ),
            inline=False,
        )
        embed.add_field(
            name="📸 Screenshots & Approval",
            value=(
                "• **2–0 series:** upload 2 screenshots.\n"
                "• **2–1 series:** upload 3 screenshots.\n"
                "• Each screenshot must show the final scoreboard.\n"
                "• The bot blocks duplicate evidence and creates one staff review package.\n"
                "• Challenger win: rank swap and affected ranks shift automatically.\n"
                "• Defender win: ranks do not change.\n"
                "• Nothing changes until staff approves."
            ),
            inline=False,
        )
        embed.add_field(
            name="🏅 Player Rewards",
            value=(
                "Approved games update profiles, ladder stats, trophies, and hidden badges. "
                "Rare badge unlocks may be announced publicly; common badges quietly live on profiles."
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

    @top25.command(
        name="refresh-live-cards",
        description="Staff: publish/update public live Challenge Cards for active challenges.",
    )
    async def refresh_live_cards(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.bot.db.fetchall(
            """SELECT id FROM challenges
               WHERE guild_id=? AND status IN (
                   'pending','accepted','scheduled','live','awaiting_review','overdue'
               )
               ORDER BY id""",
            (interaction.guild_id,),
        )
        updated = 0
        for row in rows:
            await self.refresh_public_challenge_card(
                interaction.guild_id,
                int(row["id"]),
            )
            updated += 1
        await interaction.followup.send(
            f"✅ Public live Challenge Cards refreshed: **{updated}** active challenge(s).",
            ephemeral=True,
        )

    @top25.command(name="card", description="Show your live Challenge Card and next required step.")
    async def card(self, interaction: discord.Interaction):
        await self.show_active_challenge_card(interaction)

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
        name="notify-defenders",
        description="Staff: privately remind challenged players who owe a ladder response.",
    )
    async def notify_defenders(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,c.challenger_id,c.defender_id,
                      c.defender_rank,c.status,d.proposed_times,d.scheduled_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=?
                 AND (
                    c.status='pending'
                    OR (
                        c.status='accepted'
                        AND c.defender_id IS NOT NULL
                        AND d.proposed_times IS NULL
                        AND d.scheduled_at IS NULL
                    )
                 )
               ORDER BY c.id""",
            (interaction.guild_id,),
        )
        if not rows:
            await interaction.followup.send(
                "✅ No challenged players currently need a private response/time-slot reminder.",
                ephemeral=True,
            )
            return

        delivered = 0
        blocked: list[str] = []
        for row in rows:
            sent = await self._send_pending_defender_action_dm(row, force=True)
            if sent:
                delivered += 1
            else:
                blocked.append(f"Challenge #{row['id']} → <@{row['defender_id']}>")

        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.notify_defenders",
            f"delivered={delivered};blocked={len(blocked)}",
        )
        description = [
            f"📬 Private challenge reminder DMs sent: **{delivered}/{len(rows)}**",
            "",
            "These DMs tell challenged players to press **Accept Challenge** and immediately enter 3 time slots, or use their monthly decline.",
        ]
        if blocked:
            description.extend(
                [
                    "",
                    "⚠️ Could not confirm DM delivery for:",
                    *blocked[:10],
                    "They must use **📍 My Next Step** in the Challenge Center.",
                ]
            )
        await interaction.followup.send(
            embed=discord.Embed(
                title="📬 Challenged Players Notified",
                description="\n".join(description),
                color=discord.Color.green() if not blocked else discord.Color.orange(),
            ),
            ephemeral=True,
        )

    @top25.command(
        name="notify-captains",
        description="Staff: resend private squad-pick buttons to active ladder captains.",
    )
    async def notify_captains(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send(
                "Run this inside the Globo Sports server.",
                ephemeral=True,
            )
            return
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.challenger_id,c.defender_id
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=?
                 AND c.status IN ('accepted','scheduled','live')
                 AND d.scheduled_at IS NOT NULL
               ORDER BY c.id""",
            (interaction.guild_id,),
        )
        if not rows:
            await interaction.followup.send(
                "No active locked-time challenges need captain squad prompts.",
                ephemeral=True,
            )
            return
        delivered = 0
        for row in rows:
            await self.send_captain_squad_prompt_dms(
                guild,
                int(row["id"]),
                int(row["challenger_id"]),
                int(row["defender_id"]),
            )
            delivered += 2
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.notify_captains",
            f"challenges={len(rows)};captain_dms_attempted={delivered}",
        )
        await interaction.followup.send(
            f"✅ Sent fixed squad-pick DM buttons for **{len(rows)}** active challenge(s).",
            ephemeral=True,
        )

    def _challenge_concierge_view(self) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Open Challenge Center",
                emoji="⚔️",
                style=discord.ButtonStyle.link,
                url=channel_url("challenge_center"),
            )
        )
        view.add_item(
            discord.ui.Button(
                label="Official Top 25",
                emoji="🏆",
                style=discord.ButtonStyle.link,
                url=channel_url("rankings_library"),
            )
        )
        return view

    async def _send_challenge_concierge_dm(
        self,
        guild_id: int,
        challenge_id: int,
        user_id: int,
        stage_key: str,
        title: str,
        description: str,
        *,
        force: bool = False,
        action_view: discord.ui.View | None = None,
    ) -> bool:
        setting_key = f"ladder_concierge:{challenge_id}:{user_id}:{stage_key}"
        if not force and await self.bot.db.get_setting(guild_id, setting_key):
            return True
        if not force:
            await self.bot.db.set_setting(guild_id, setting_key, utc_now())
        try:
            user = self.bot.get_user(int(user_id))
            if user is None:
                user = await self.bot.fetch_user(int(user_id))
        except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
            return False
        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.from_rgb(122, 90, 248),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Globo Sports • Challenge Concierge • one clear next step")
        try:
            await self.send_player_dm(user,
                embed=embed,
                view=action_view or self._challenge_concierge_view(),
            )
            return True
        except discord.HTTPException:
            return False

    async def send_pending_replacement_picker_dms(self) -> int:
        """Send one actionable replacement picker to captains with an open spot."""
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,c.challenger_id,c.defender_id,
                      s.side,d.scheduled_at,
                      SUM(
                          CASE WHEN r.squad_role='starter' AND r.active=1
                               THEN 1 ELSE 0 END
                      ) AS active_starters
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               JOIN ladder_challenge_squads s ON s.challenge_id=c.id
               LEFT JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.side=s.side
               WHERE c.status='accepted' AND d.scheduled_at IS NOT NULL
               GROUP BY c.id,c.guild_id,c.challenger_id,c.defender_id,
                        s.side,d.scheduled_at
               HAVING active_starters<2
               ORDER BY c.id,s.side"""
        )
        sent = 0
        for row in rows:
            challenge_id = int(row["id"])
            guild_id = int(row["guild_id"])
            side = str(row["side"])
            captain_id = (
                int(row["challenger_id"])
                if side == "challenger"
                else int(row["defender_id"])
            )
            prior = await self.bot.db.fetchone(
                """SELECT 1 FROM audit_log
                   WHERE guild_id=?
                     AND action IN (
                         'top25.replacement_picker_dm_sent',
                         'top25.replacement_picker_dm_failed'
                     )
                     AND details LIKE ?
                   LIMIT 1""",
                (
                    guild_id,
                    f"challenge={challenge_id};side={side};captain={captain_id}%",
                ),
            )
            if prior:
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            captain = guild.get_member(captain_id)
            if captain is None:
                try:
                    captain = await guild.fetch_member(captain_id)
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    captain = None
            if captain is None:
                continue
            scheduled = datetime.fromisoformat(row["scheduled_at"])
            embed = discord.Embed(
                title=f"👥 Challenge #{challenge_id} — Pick a Replacement",
                description=(
                    f"Your **{side.title()}** squad has an open starter spot.\n\n"
                    f"🕒 **Locked match time:** {self._discord_time_pair(row['scheduled_at'])}\n"
                    "🌐 Shown in your local timezone.\n\n"
                    "Press **Pick Replacement** below. The bot will show eligible "
                    "players, preserve the teammate who already accepted, invite your "
                    "selection privately, and update the public Live Card."
                ),
                color=discord.Color.orange(),
                timestamp=datetime.now(timezone.utc),
            )
            try:
                await self.send_player_dm(captain,
                    embed=embed,
                    view=CaptainReplacementDMView(self),
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                await self.bot.db.audit(
                    guild_id,
                    captain_id,
                    "top25.replacement_picker_dm_failed",
                    (
                        f"challenge={challenge_id};side={side};captain={captain_id};"
                        f"error={exc.__class__.__name__}"
                    ),
                )
                continue
            await self.bot.db.audit(
                guild_id,
                captain_id,
                "top25.replacement_picker_dm_sent",
                f"challenge={challenge_id};side={side};captain={captain_id}",
            )
            sent += 1
        return sent

    async def send_staged_replacement_picker_dms(self) -> int:
        """Send challenge-specific replacement reminders at useful kickoff stages."""
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,c.challenger_id,c.defender_id,
                      s.side,d.scheduled_at,
                      SUM(
                          CASE WHEN r.squad_role='starter' AND r.active=1
                               THEN 1 ELSE 0 END
                      ) AS active_starters
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               JOIN ladder_challenge_squads s ON s.challenge_id=c.id
               LEFT JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=c.id AND r.side=s.side
               WHERE c.status='accepted' AND d.scheduled_at IS NOT NULL
               GROUP BY c.id,c.guild_id,c.challenger_id,c.defender_id,
                        s.side,d.scheduled_at
               HAVING active_starters<2
               ORDER BY c.id,s.side"""
        )
        sent = 0
        now = datetime.now(timezone.utc)
        for row in rows:
            challenge_id = int(row["id"])
            guild_id = int(row["guild_id"])
            side = str(row["side"])
            captain_id = (
                int(row["challenger_id"])
                if side == "challenger"
                else int(row["defender_id"])
            )
            try:
                scheduled = datetime.fromisoformat(row["scheduled_at"]).astimezone(
                    timezone.utc
                )
            except (TypeError, ValueError):
                continue
            seconds_to_kickoff = (scheduled - now).total_seconds()
            if seconds_to_kickoff <= 0:
                continue
            if seconds_to_kickoff <= 30 * 60:
                reminder_stage = "critical_30m"
                urgency = (
                    "Kickoff is less than **30 minutes away**. Choose the replacement "
                    "now so the invite can be accepted before check-in."
                )
                color = discord.Color.red()
            elif seconds_to_kickoff <= 90 * 60:
                reminder_stage = "final_90m"
                urgency = (
                    "Kickoff is less than **90 minutes away**. This is the final "
                    "scheduled replacement reminder."
                )
                color = discord.Color.orange()
            elif seconds_to_kickoff <= 6 * 60 * 60:
                reminder_stage = "urgent_6h"
                urgency = (
                    "Your match is **tonight**. Fill the open spot now so the selected "
                    "player has enough time to accept."
                )
                color = discord.Color.orange()
            else:
                reminder_stage = "initial"
                urgency = (
                    "Fill the open spot early so the selected player has time to accept."
                )
                color = discord.Color.blurple()

            action_sent = f"top25.replacement_picker_{reminder_stage}_dm_sent"
            action_failed = f"top25.replacement_picker_{reminder_stage}_dm_failed"
            prior = await self.bot.db.fetchone(
                """SELECT 1 FROM audit_log
                   WHERE guild_id=?
                     AND action IN (?,?)
                     AND details LIKE ?
                   LIMIT 1""",
                (
                    guild_id,
                    action_sent,
                    action_failed,
                    f"challenge={challenge_id};side={side};captain={captain_id}%",
                ),
            )
            if prior:
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            captain = guild.get_member(captain_id)
            if captain is None:
                try:
                    captain = await guild.fetch_member(captain_id)
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    captain = None
            if captain is None:
                continue
            embed = discord.Embed(
                title=f"Challenge #{challenge_id} - Pick a Replacement",
                description=(
                    f"Your **{side.title()}** squad has an open starter spot.\n\n"
                    f"**Locked match time:** {self._discord_time_pair(row['scheduled_at'])}\n"
                    "🌐 Shown in your local timezone.\n\n"
                    f"{urgency}\n\n"
                    "Press **Pick Replacement** below. The bot preserves the teammate "
                    "who already accepted, privately invites the new selection, and "
                    "updates the public Live Card."
                ),
                color=color,
                timestamp=now,
            )
            try:
                await self.send_player_dm(captain,
                    embed=embed,
                    view=CaptainReplacementDMView(self, challenge_id),
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                await self.bot.db.audit(
                    guild_id,
                    captain_id,
                    action_failed,
                    (
                        f"challenge={challenge_id};side={side};captain={captain_id};"
                        f"error={exc.__class__.__name__}"
                    ),
                )
                continue
            await self.bot.db.audit(
                guild_id,
                captain_id,
                action_sent,
                (
                    f"challenge={challenge_id};side={side};captain={captain_id};"
                    f"kickoff={scheduled.isoformat()}"
                ),
            )
            sent += 1
        return sent

    async def reconcile_club_support_openings(self) -> int:
        """Close stale public requests when the spot or challenge is no longer open."""
        rows = await self.bot.db.fetchall(
            """SELECT o.challenge_id,o.side,o.guild_id,c.status,d.scheduled_at,
                      SUM(
                          CASE WHEN r.squad_role='starter' AND r.active=1
                               THEN 1 ELSE 0 END
                      ) AS active_starters
               FROM ladder_support_openings o
               JOIN challenges c ON c.id=o.challenge_id
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               LEFT JOIN ladder_challenge_roster_members r
                 ON r.challenge_id=o.challenge_id AND r.side=o.side
               WHERE o.status='open'
               GROUP BY o.challenge_id,o.side,o.guild_id,c.status,d.scheduled_at"""
        )
        closed = 0
        now = datetime.now(timezone.utc)
        for row in rows:
            try:
                scheduled = (
                    datetime.fromisoformat(row["scheduled_at"]).astimezone(timezone.utc)
                    if row["scheduled_at"]
                    else None
                )
            except (TypeError, ValueError):
                scheduled = None
            reason = None
            if row["status"] != "accepted":
                reason = "The challenge is no longer accepting roster changes."
            elif int(row["active_starters"] or 0) >= 2:
                reason = "The captain filled the starter position."
            elif scheduled is None or scheduled <= now:
                reason = "The locked kickoff time has arrived."
            if reason is None:
                continue
            guild = self.bot.get_guild(int(row["guild_id"]))
            if guild is None:
                continue
            await self.close_club_support_opening(
                guild,
                int(row["challenge_id"]),
                str(row["side"]),
                reason=reason,
            )
            closed += 1

        cleanup_cutoff = (
            datetime.now(timezone.utc)
            - timedelta(minutes=CLUB_SUPPORT_CARD_CLEANUP_MINUTES)
        ).isoformat()
        finished = await self.bot.db.fetchall(
            """SELECT challenge_id,side,guild_id,status
               FROM ladder_support_openings
               WHERE status IN ('claimed','closed')
                 AND closed_at IS NOT NULL
                 AND closed_at<=?
                 AND channel_id>0 AND message_id>0""",
            (cleanup_cutoff,),
        )
        for row in finished:
            guild = self.bot.get_guild(int(row["guild_id"]))
            if guild is None:
                continue
            await self._delete_club_support_card(
                guild,
                int(row["challenge_id"]),
                str(row["side"]),
            )
            closed += 1
        return closed

    async def expire_stale_teammate_invites(self) -> int:
        """Release teammate spots that sit unanswered too long."""
        cutoff = (
            datetime.now(timezone.utc)
            - timedelta(minutes=TEAMMATE_INVITE_EXPIRY_MINUTES)
        ).isoformat()
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,c.challenger_id,c.defender_id,
                      r.user_id,r.side,r.added_at
               FROM challenges c
               JOIN ladder_challenge_roster_members r ON r.challenge_id=c.id
               WHERE c.status IN ('accepted','scheduled')
                 AND r.active=1
                 AND r.squad_role='starter'
                 AND COALESCE(r.response_status,'pending')='pending'
                 AND r.added_at<=?
               ORDER BY c.id,r.side,r.added_at""",
            (cutoff,),
        )
        expired = 0
        now = utc_now()
        for row in rows:
            guild_id = int(row["guild_id"])
            challenge_id = int(row["id"])
            user_id = int(row["user_id"])
            side = row["side"]
            captain_id = (
                int(row["challenger_id"])
                if side == "challenger"
                else int(row["defender_id"])
            )
            await self.bot.db.execute(
                """UPDATE ladder_challenge_roster_members
                   SET response_status='declined',
                       response_reason='expired',
                       responded_at=?,
                       active=0
                   WHERE challenge_id=? AND user_id=? AND active=1
                     AND COALESCE(response_status,'pending')='pending'""",
                (now, challenge_id, user_id),
            )
            expired += 1
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    member = self.bot.get_user(user_id)
                    if member is None:
                        try:
                            member = await self.bot.fetch_user(user_id)
                        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                            member = None
            await self.bot.db.audit(
                guild_id,
                user_id,
                "top25.teammate_invite_expired",
                f"challenge={challenge_id};side={side};captain={captain_id}",
            )
            await self.post_case_update(
                guild_id,
                challenge_id,
                "Teammate Invite Expired - Replacement Needed",
                (
                    f"<@{user_id}> did not answer their {side} squad invite within "
                    f"**{TEAMMATE_INVITE_EXPIRY_MINUTES} minutes**. "
                    f"<@{captain_id}> must press **Pick Squad** and choose a replacement. "
                    "The locked match time stays in place."
                ),
                discord.Color.orange(),
            )
            if member is not None:
                await self.notify_squad_captain_of_teammate_response(
                    guild,
                    challenge_id,
                    captain_id,
                    member,
                    side,
                    "expired",
                )
            await self.refresh_public_challenge_card(guild_id, challenge_id)
        return expired

    async def send_challenge_concierge_reminders(
        self,
        guild_id: int | None = None,
        *,
        force: bool = False,
    ) -> tuple[int, int]:
        query = """SELECT c.id,c.guild_id,c.status,c.challenger_id,c.defender_id,
                          c.challenger_rank,c.defender_rank,
                          d.proposed_times,d.scheduled_at,d.deadline_at
                   FROM challenges c
                   JOIN ladder_challenge_details d ON d.challenge_id=c.id
                   WHERE c.status IN ('pending','accepted','scheduled','live','overdue')"""
        params: tuple = ()
        if guild_id is not None:
            query += " AND c.guild_id=?"
            params = (guild_id,)
        query += " ORDER BY c.id DESC LIMIT 75"
        rows = await self.bot.db.fetchall(query, params)
        delivered = 0
        blocked = 0
        for row in rows:
            challenge_id = int(row["id"])
            row_guild_id = int(row["guild_id"])
            challenger_id = int(row["challenger_id"])
            defender_id = int(row["defender_id"])
            status = str(row["status"])
            deadline = "the challenge deadline"
            try:
                if row["deadline_at"]:
                    parsed_deadline = datetime.fromisoformat(row["deadline_at"]).astimezone(timezone.utc)
                    deadline = f"<t:{int(parsed_deadline.timestamp())}:R>"
            except (TypeError, ValueError):
                pass

            if status == "pending":
                sent = await self._send_pending_defender_action_dm(row, force=force)
                delivered += int(sent)
                blocked += int(not sent)
                continue

            if status == "accepted" and not row["proposed_times"] and not row["scheduled_at"]:
                sent = await self._send_challenge_concierge_dm(
                    row_guild_id,
                    challenge_id,
                    defender_id,
                    "offer_times_presets_v3",
                    f"Challenge #{challenge_id} - Offer Match Times",
                    (
                        f"<@{challenger_id}> is waiting on you.\n\n"
                        "**Your one job:** press **Offer Times** below, then pick "
                        "one preset package.\n\n"
                        "Recommended: **Fastest: next 2 nights**\n"
                        "The bot creates three clean choices automatically and "
                        "shows every player the time in their local timezone.\n\n"
                        "Only use **Custom Times** if the preset packages do not work.\n\n"
                        f"Deadline: {deadline}"
                    ),
                    force=force,
                    action_view=DefenderTimesDMView(self),
                )
                delivered += int(sent)
                blocked += int(not sent)
                continue

            if status == "accepted" and row["proposed_times"] and not row["scheduled_at"]:
                sent = await self._send_challenge_concierge_dm(
                    row_guild_id,
                    challenge_id,
                    challenger_id,
                    "choose_time",
                    f"✅ Challenge #{challenge_id} — Pick the Match Time",
                    (
                        "<@{defender_id}> offered times.\n\n"
                        "**Your one job:** open the Challenge Center, press **My Next Step**, "
                        "and choose the time your squad can play.\n\n"
                        "Each selected teammate accepts once; accepted players remain confirmed."
                    ).format(defender_id=defender_id),
                    force=force,
                    action_view=ChallengerTimeDMView(self),
                )
                delivered += int(sent)
                blocked += int(not sent)

            pending_spots = await self.bot.db.fetchall(
                """SELECT user_id,side FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND active=1
                     AND squad_role='starter'
                     AND COALESCE(response_status,'pending')='pending'""",
                (challenge_id,),
            )
            for spot in pending_spots:
                user_id = int(spot["user_id"])
                sent = await self._send_challenge_concierge_dm(
                    row_guild_id,
                    challenge_id,
                    user_id,
                    f"confirm_spot:{spot['side']}",
                    f"👥 Challenge #{challenge_id} — Confirm Your Spot",
                    (
                        "You were selected for a 3v3 Ladder Challenge squad.\n\n"
                        "**Your one job:** open the Challenge Center, press **My Next Step**, "
                        "then confirm or decline your spot. If you decline, your captain can replace you."
                    ),
                    force=force,
                    action_view=TeammateConsentDMView(self),
                )
                delivered += int(sent)
                blocked += int(not sent)

        return delivered, blocked

    @top25.command(
        name="concierge",
        description="Staff: DM active ladder players their exact next step.",
    )
    async def concierge(
        self,
        interaction: discord.Interaction,
        force: bool = False,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        delivered, blocked = await self.send_challenge_concierge_reminders(
            interaction.guild_id,
            force=force,
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "top25.concierge",
            f"force={force};delivered={delivered};blocked={blocked}",
        )
        await interaction.followup.send(
            embed=discord.Embed(
                title="🧭 Challenge Concierge Sent",
                description=(
                    f"Private next-step DMs delivered/confirmed: **{delivered}**\n"
                    f"DMs blocked or unavailable: **{blocked}**\n\n"
                    "Use `force: true` only when you intentionally want to resend."
                ),
                color=discord.Color.green() if not blocked else discord.Color.orange(),
            ),
            ephemeral=True,
        )

    @top25.command(name="scheduling-health", description="Staff: diagnose active 3v3 Ladder scheduling.")
    async def scheduling_health(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.status,c.challenger_id,c.defender_id,
                      d.deadline_at,d.proposed_times,d.scheduled_at,
                      d.challenger_checked_in_at,d.defender_checked_in_at
               FROM challenges c
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.guild_id=?
                 AND c.status IN (
                    'pending','accepted','scheduled','live',
                    'awaiting_review','overdue'
                 )
               ORDER BY c.id DESC
               LIMIT 15""",
            (interaction.guild_id,),
        )
        if not rows:
            await interaction.followup.send(
                embed=discord.Embed(
                    title="🧭 Ladder Scheduling Health",
                    description=(
                        "No active challenges are currently waiting on scheduling, "
                        "check-in, evidence, or staff review."
                    ),
                    color=discord.Color.green(),
                ),
                ephemeral=True,
            )
            return

        lines: list[str] = []
        urgent = 0
        for row in rows:
            challenge_id = int(row["id"])
            status = str(row["status"])
            challenger = f"<@{int(row['challenger_id'])}>"
            defender = f"<@{int(row['defender_id'])}>"
            deadline_text = "No deadline"
            deadline_warning = ""
            try:
                if row["deadline_at"]:
                    deadline = datetime.fromisoformat(row["deadline_at"])
                    deadline_text = f"<t:{int(deadline.timestamp())}:R>"
                    if deadline.astimezone(timezone.utc) <= datetime.now(timezone.utc):
                        deadline_warning = " • OVERDUE"
                        urgent += 1
            except (TypeError, ValueError):
                deadline_text = "Damaged deadline"
                deadline_warning = " • STAFF FIX"
                urgent += 1

            starters = await self.bot.db.fetchone(
                """SELECT COUNT(*) total
                   FROM ladder_challenge_roster_members
                   WHERE challenge_id=? AND active=1
                     AND squad_role IN ('captain','starter')""",
                (challenge_id,),
            )
            starter_total = int(starters["total"] or 0) if starters else 0
            locked = await self.bot.db.fetchone(
                """SELECT COUNT(*) total
                   FROM ladder_challenge_squads
                   WHERE challenge_id=? AND locked_at IS NOT NULL""",
                (challenge_id,),
            )
            locked_total = int(locked["total"] or 0) if locked else 0

            action = "Monitor"
            detail = ""
            color_icon = "🟢"
            if status == "pending":
                action = "Defender must accept"
                color_icon = "🟡"
            elif status == "accepted":
                payload = self._availability_payload(row)
                if payload is None:
                    action = "Defender must offer 3 times"
                    detail = "No valid time choices found."
                    color_icon = "🟡"
                else:
                    quality = await self.availability_quality_report(guild, challenge_id)
                    best = max(quality["counts"].values()) if quality["counts"] else 0
                    certified = [
                        str(index + 1)
                        for index, count in quality["counts"].items()
                        if count == 6
                    ]
                    if certified:
                        action = "Challenger choose certified time"
                        detail = f"Certified option(s): {', '.join(certified)}"
                        color_icon = "🟢"
                    else:
                        action = "Waiting on availability"
                        missing = ", ".join(quality["missing"][:6]) or "unknown"
                        detail = (
                            f"Best option {best}/6 • "
                            f"responses {quality['responded']}/{quality['expected']} • "
                            f"missing {missing}"
                        )
                        color_icon = "🟠"
            elif status == "scheduled":
                scheduled_text = "Unknown time"
                try:
                    if row["scheduled_at"]:
                        scheduled = datetime.fromisoformat(row["scheduled_at"])
                        scheduled_text = self._discord_time_pair(row["scheduled_at"])
                except (TypeError, ValueError):
                    scheduled_text = "Damaged scheduled time"
                    urgent += 1
                checkins = int(bool(row["challenger_checked_in_at"])) + int(
                    bool(row["defender_checked_in_at"])
                )
                action = "Waiting on check-ins / kickoff"
                detail = f"{scheduled_text} • captains checked in {checkins}/2"
                color_icon = "🔵"
            elif status == "live":
                action = "Match live; wait for screenshots"
                detail = "Best-of-3 evidence should be uploaded after the set."
                color_icon = "🟣"
            elif status == "awaiting_review":
                action = "Staff approve / reject result"
                detail = "Evidence package is waiting for staff."
                color_icon = "🟤"
            elif status == "overdue":
                action = "Staff apply void / forfeit decision"
                color_icon = "🔴"
                urgent += 1

            if starter_total != 6 and status in {"accepted", "scheduled", "live"}:
                detail = (detail + " • " if detail else "") + f"starter count {starter_total}/6"
                color_icon = "🔴"
                urgent += 1
            if status in {"scheduled", "live"} and locked_total < 2:
                detail = (detail + " • " if detail else "") + f"squad locks {locked_total}/2"
                color_icon = "🔴"
                urgent += 1

            lines.append(
                f"{color_icon} **Challenge #{challenge_id}** — **{status.upper()}**\n"
                f"{challenger} vs {defender}\n"
                f"**Next:** {action}\n"
                f"**Due:** {deadline_text}{deadline_warning}\n"
                f"{detail or 'No issues detected.'}"
            )

        embed = discord.Embed(
            title="🧭 Globo Sports — Ladder Scheduling Health",
            description="\n\n".join(lines)[:4000],
            color=discord.Color.red() if urgent else discord.Color.green(),
        )
        embed.set_footer(
            text=(
                f"{len(rows)} active challenge(s) scanned • "
                f"{urgent} urgent scheduling issue(s)"
            )
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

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
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.challenger_id,c.defender_id,d.challenger_score,
               d.defender_score,p.id package_id,p.revision,p.submitted_by,
               p.source_channel_id,p.source_message_id
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               JOIN ladder_evidence_packages p
                 ON p.challenge_id=c.id AND p.active=1 AND p.status='pending'
               WHERE c.guild_id=? AND c.status='awaiting_review'
               ORDER BY c.id""",
            (interaction.guild_id,),
        )
        if not rows:
            await interaction.followup.send(
                embed=discord.Embed(
                    title="📋 Ladder Result Review Queue",
                    description="✅ Nothing is waiting for review.",
                    color=discord.Color.green(),
                ),
                ephemeral=True,
            )
            return
        for row in rows:
            items = await self.bot.db.fetchall(
                """SELECT game_number,source_url FROM ladder_evidence_items
                   WHERE package_id=? ORDER BY game_number""",
                (row["package_id"],),
            )
            stats = await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM ladder_game_stat_rows
                   WHERE package_id=?""",
                (row["package_id"],),
            )
            source_url = (
                f"https://discord.com/channels/{interaction.guild_id}/"
                f"{row['source_channel_id']}/{row['source_message_id']}"
            )
            evidence_links = " · ".join(
                f"[Game {item['game_number']}]({item['source_url']})"
                for item in items
            )
            embed = discord.Embed(
                title=f"📋 Challenge #{row['id']} — Staff Approval",
                description=(
                    f"**Challenger:** <@{row['challenger_id']}> — "
                    f"**{row['challenger_score']}**\n"
                    f"**Defender:** <@{row['defender_id']}> — "
                    f"**{row['defender_score']}**\n"
                    f"**Package:** `P{row['package_id']} · Revision "
                    f"{row['revision']}`\n"
                    f"**Screenshots:** {len(items)} · "
                    f"**Extracted player rows:** {int(stats['total'] or 0)}\n"
                    f"**Submitted by:** <@{row['submitted_by']}>\n\n"
                    f"{evidence_links}\n"
                    f"[Open original submission]({source_url})\n\n"
                    "No rank or statistic changes occur until **Approve** succeeds."
                ),
                color=discord.Color.orange(),
            )
            await interaction.followup.send(
                embed=embed,
                view=self.ladder_review_view(int(row["id"])),
                ephemeral=True,
            )

    async def _ladder_nudge_already_sent(
        self,
        guild_id: int,
        challenge_id: int,
        nudge_type: str,
    ) -> bool:
        key = f"ladder_nudge:{challenge_id}:{nudge_type}"
        return bool(await self.bot.db.get_setting(guild_id, key))

    async def _mark_ladder_nudge_sent(
        self,
        guild_id: int,
        challenge_id: int,
        nudge_type: str,
    ) -> None:
        key = f"ladder_nudge:{challenge_id}:{nudge_type}"
        await self.bot.db.set_setting(guild_id, key, utc_now())

    async def _dm_ladder_nudge(
        self,
        user_id: int,
        message: str,
    ) -> None:
        try:
            user = self.bot.get_user(int(user_id))
            if user is None:
                user = await self.bot.fetch_user(int(user_id))
            await self.send_player_dm(user, message)
        except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
            return

    async def _send_pending_defender_action_dm(self, row, *, force: bool = False) -> bool:
        """Privately remind the challenged player to respond and offer times.

        Returns True when Discord accepted the DM. Returns False when DMs are
        blocked or the user cannot be fetched. The public case timeline remains
        the fallback audit trail.
        """
        try:
            guild_id = int(row["guild_id"])
            challenge_id = int(row["id"])
            challenger_id = int(row["challenger_id"])
            defender_id = int(row["defender_id"])
        except (KeyError, TypeError, ValueError):
            return False

        defender_rank = None
        try:
            defender_rank = int(row["defender_rank"])
        except (IndexError, KeyError, TypeError, ValueError):
            full_row = await self.bot.db.fetchone(
                "SELECT defender_rank FROM challenges WHERE id=? AND guild_id=?",
                (challenge_id, guild_id),
            )
            if full_row and full_row["defender_rank"] is not None:
                try:
                    defender_rank = int(full_row["defender_rank"])
                except (TypeError, ValueError):
                    defender_rank = None
        defender_rank_label = (
            f"Rank #{defender_rank}"
            if defender_rank is not None
            else "your challenged rank"
        )

        if not force:
            if await self._ladder_nudge_already_sent(
                guild_id,
                challenge_id,
                "pending_private_defender_time_prompt_v2",
            ):
                return True
            await self._mark_ladder_nudge_sent(
                guild_id,
                challenge_id,
                "pending_private_defender_time_prompt_v2",
            )
        try:
            user = self.bot.get_user(defender_id)
            if user is None:
                user = await self.bot.fetch_user(defender_id)
        except (discord.Forbidden, discord.HTTPException, TypeError, ValueError):
            return False

        embed = discord.Embed(
            title=f"🕒 Action Needed — Challenge #{challenge_id}",
            description=(
                f"<@{challenger_id}> challenged you for **{defender_rank_label}**.\n\n"
                "**Your next step:** press **Accept Challenge** below. "
                "The accept button opens the time-slot form immediately.\n\n"
                "Enter **3 reasonable match times**. After that, the challenger "
                "chooses one, both captains pick teammates, and selected players "
                "confirm whether they can make it.\n\n"
                "If you cannot play this challenge, press **Decline Challenge**. "
                "No response counts as your monthly decline; if your decline is "
                "already used, no response can forfeit the challenged rank."
            ),
            color=discord.Color.orange(),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(
            text="Globo Sports • Defender responds first • Times before squads"
        )
        try:
            await self.send_player_dm(user,
                embed=embed,
                view=DefenderActionDMView(self),
            )
            return True
        except discord.HTTPException:
            return False

    async def _send_ladder_stage_nudge(
        self,
        row,
        nudge_type: str,
        title: str,
        body: str,
        *,
        dm_user_ids: list[int] | None = None,
    ) -> None:
        guild_id = int(row["guild_id"])
        challenge_id = int(row["id"])
        if await self._ladder_nudge_already_sent(guild_id, challenge_id, nudge_type):
            return
        await self._mark_ladder_nudge_sent(guild_id, challenge_id, nudge_type)
        await self.post_case_update(
            guild_id,
            challenge_id,
            title,
            body,
            discord.Color.orange(),
        )
        for user_id in dm_user_ids or []:
            await self._dm_ladder_nudge(user_id, body)

    async def enforce_pending_no_response(
        self,
        row,
        *,
        now: datetime,
        age_seconds: float,
    ) -> bool:
        """Resolve ignored pending challenges after the warning window."""
        if row["status"] != "pending" or age_seconds < 24 * 3600:
            return False
        guild_id = int(row["guild_id"])
        challenge_id = int(row["id"])
        challenger_id = int(row["challenger_id"])
        defender_id = int(row["defender_id"])
        settings = await self.bot.db.fetchone(
            "SELECT timezone FROM ladder_settings WHERE guild_id=?",
            (guild_id,),
        )
        timezone_name = (
            settings["timezone"]
            if settings and settings["timezone"]
            else "America/New_York"
        )
        month_key = self.monthly_ladder_key(
            timezone_name,
            now.astimezone(ZoneInfo(timezone_name)),
        )
        used = await self.monthly_defender_declines(
            guild_id,
            defender_id,
            month_key,
        )
        actor_id = self.bot.user.id if self.bot.user else 0
        if used < 1:
            await self.bot.db.execute(
                "UPDATE challenges SET status='void',completed_at=? WHERE id=?",
                (utc_now(), challenge_id),
            )
            await self.bot.db.execute(
                """INSERT OR IGNORE INTO ladder_challenge_declines(
                       guild_id,challenge_id,defender_id,challenger_id,month_key,reason,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    guild_id,
                    challenge_id,
                    defender_id,
                    challenger_id,
                    month_key,
                    "No response within 24 hours; monthly decline automatically used.",
                    utc_now(),
                ),
            )
            await self.bot.db.audit(
                guild_id,
                actor_id,
                "top25.no_response_monthly_decline",
                f"challenge={challenge_id};defender={defender_id};month={month_key}",
            )
            await self.post_case_update(
                guild_id,
                challenge_id,
                "⏳ No Response — Monthly Decline Used",
                (
                    f"<@{defender_id}> did not respond to Challenge **#{challenge_id}** within **24 hours**.\n"
                    f"That silence used their one monthly challenge decline for `{month_key}`.\n\n"
                    f"If <@{defender_id}> is challenged again this month and does not respond, "
                    "the challenged rank will be forfeited."
                ),
                discord.Color.orange(),
            )
            await self.notify_voided_challenge(
                guild_id,
                challenge_id,
                reason=(
                    "The challenged player did not reply or begin scheduling "
                    "within 24 hours."
                ),
                decline_used=True,
            )
            return True

        challenge = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE id=? AND guild_id=?",
            (challenge_id, guild_id),
        )
        if not challenge or challenge["status"] != "pending":
            return True
        summary, climbed = await self._apply_challenger_win(challenge)
        await self.bot.db.execute(
            "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
            (utc_now(), challenge_id),
        )
        await self.bot.db.execute(
            """UPDATE ladder_challenge_details
               SET challenger_score=2,defender_score=0,
                   review_note=?,reviewed_by=?,reviewed_at=?
               WHERE challenge_id=?""",
            (
                "Automatic no-response forfeit: defender had already used their monthly decline.",
                actor_id,
                utc_now(),
                challenge_id,
            ),
        )
        await self.bot.db.audit(
            guild_id,
            actor_id,
            "top25.no_response_forfeit_rank_swap",
            f"challenge={challenge_id};defender={defender_id};month={month_key};climbed={climbed}",
        )
        await self.record_challenge_outcome(challenge, 2, 0, climbed)
        await self.refresh_ladder_board(guild_id)
        await self.post_case_update(
            guild_id,
            challenge_id,
            "📉 No Response Forfeit — Rank Swapped",
            (
                f"<@{defender_id}> did not respond to Challenge **#{challenge_id}** within **24 hours** "
                "after already using their monthly decline.\n\n"
                f"**Result:** Challenger wins by administrative forfeit, **2–0**.\n"
                f"**Rank movement:** {summary}"
            ),
            discord.Color.red(),
        )
        await self.post_challenge_recap(
            challenge,
            "Challenger won by no-response forfeit; rankings shifted.",
            summary,
        )
        return True

    async def send_scheduling_nudges(self) -> None:
        """One-time anti-stall nudges for the pre-match ladder workflow."""
        now = datetime.now(timezone.utc)
        rows = await self.bot.db.fetchall(
            """SELECT c.id,c.guild_id,c.status,c.challenger_id,c.defender_id,
                      c.created_at,d.proposed_times,d.scheduled_at,d.deadline_at
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.status IN ('pending','accepted','scheduled','live')
               ORDER BY c.id DESC
               LIMIT 50"""
        )
        for row in rows:
            try:
                created = datetime.fromisoformat(row["created_at"]).astimezone(timezone.utc)
            except (TypeError, ValueError):
                created = now
            age_seconds = (now - created).total_seconds()
            challenge_id = int(row["id"])
            challenger_id = int(row["challenger_id"])
            defender_id = int(row["defender_id"])
            status = row["status"]

            try:
                deadline = (
                    datetime.fromisoformat(row["deadline_at"]).astimezone(timezone.utc)
                    if row["deadline_at"]
                    else None
                )
            except (TypeError, ValueError):
                deadline = None
            deadline_text = (
                f"<t:{int(deadline.timestamp())}:R>"
                if deadline
                else "the seven-day deadline"
            )

            if status == "pending":
                resolved = await self.enforce_pending_no_response(
                    row,
                    now=now,
                    age_seconds=age_seconds,
                )
                if resolved:
                    continue
                if age_seconds >= 30 * 60:
                    await self._send_ladder_stage_nudge(
                        row,
                        "pending_accept_30m",
                        "⏳ Defender Action Needed",
                        (
                            f"Challenge **#{challenge_id}** is waiting on <@{defender_id}>.\n"
                            "Fast-flow target: accept within **30 minutes** so scheduling can start.\n"
                            "No-response rule: silence after **24 hours** uses the monthly decline; "
                            "if that decline is already used, silence forfeits the challenged rank.\n"
                            "Next step: press **Accept Challenge** in the private DM or Challenge Center.\n"
                            f"Hard deadline: {deadline_text}."
                        ),
                        dm_user_ids=[],
                    )
                    dm_sent = await self._send_pending_defender_action_dm(row)
                    if not dm_sent:
                        await self._send_ladder_stage_nudge(
                            row,
                            "pending_accept_dm_blocked",
                            "⚠️ Defender DM Blocked",
                            (
                                f"Challenge **#{challenge_id}** still needs <@{defender_id}> to respond.\n"
                                "Globo Sports could not confirm a private DM was delivered, so the public "
                                "Challenge Center remains the official action point.\n"
                                "Next step: defender presses **Respond** / **Accept Challenge** and enters 3 times."
                            ),
                            dm_user_ids=[],
                        )
                continue

            if status != "accepted":
                continue

            payload = self._availability_payload(row)
            if payload is None:
                if age_seconds >= 60 * 60:
                    await self._send_ladder_stage_nudge(
                        row,
                        "accepted_offer_times_60m",
                        "🕒 Defender Must Offer Times",
                        (
                            f"Challenge **#{challenge_id}** is accepted but has no valid match-time options.\n"
                            "Fast-flow target: offer times within **1 hour** of the challenge being issued.\n"
                            f"<@{defender_id}> should press **4. Set Match Time** and submit three feasible windows.\n"
                            f"Hard deadline: {deadline_text}."
                        ),
                        dm_user_ids=[defender_id],
                    )
                continue

            guild = self.bot.get_guild(int(row["guild_id"]))
            if guild is None:
                continue
            quality = await self.availability_quality_report(guild, challenge_id)
            certified = [
                str(index + 1)
                for index, count in quality["counts"].items()
                if count == 6
            ]
            if certified:
                await self._send_ladder_stage_nudge(
                    row,
                    "certified_choose_time",
                    "✅ Certified Time Ready",
                    (
                        f"Challenge **#{challenge_id}** has a fully available option: **{', '.join(certified)}**.\n"
                        f"<@{challenger_id}> should press **4. Set Match Time** and lock the official kickoff.\n"
                        "Locking the time preserves accepted players and reminds only pending teammates."
                    ),
                    dm_user_ids=[challenger_id],
                )
                continue

            if age_seconds >= 2 * 3600:
                missing = ", ".join(quality["missing"][:6]) or "unknown starters"
                best = max(quality["counts"].values()) if quality["counts"] else 0
                await self._send_ladder_stage_nudge(
                    row,
                    "availability_missing_2h",
                    "📅 Availability Still Needed",
                    (
                        f"Challenge **#{challenge_id}** is waiting on availability.\n"
                        "Fast-flow target: all six starters respond within **2 hours**.\n"
                        f"Best option: **{best}/6** available.\n"
                        f"Still needed: {missing}.\n"
                        "Use the clearest available option; accepted teammates remain confirmed after kickoff locks."
                    ),
                    dm_user_ids=[],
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
            if 0 < seconds <= 30 * 60:
                reminder_type, label = "30m", "30 minutes"
            elif 0 < seconds <= 2 * 3600:
                reminder_type, label = "2h", "2 hours"
            elif 23 * 3600 <= seconds <= 24 * 3600:
                reminder_type, label = "24h", "24 hours"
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
                """SELECT r.user_id
                   FROM ladder_challenge_roster_members r
                   LEFT JOIN ladder_challenge_checkins ci
                     ON ci.challenge_id=r.challenge_id
                    AND ci.user_id=r.user_id
                   WHERE r.challenge_id=? AND r.active=1
                     AND r.squad_role IN ('captain','starter')
                     AND r.response_status='accepted'
                     AND ci.user_id IS NULL""",
                (row["id"],),
            )
            timestamp = int(scheduled.timestamp())
            delivered = 0
            failed = 0
            for starter in starters:
                try:
                    user = self.bot.get_user(starter["user_id"])
                    if user is None:
                        user = await self.bot.fetch_user(starter["user_id"])
                    if reminder_type in ("2h", "30m"):
                        urgent = reminder_type == "30m"
                        embed = discord.Embed(
                            title=(
                                f"\u26a0\ufe0f Challenge #{row['id']} — Final Check-In"
                                if urgent
                                else f"\u23f0 Challenge #{row['id']} — Match Check-In"
                            ),
                            description=(
                                (
                                    "Your confirmed 3v3 match begins in "
                                    "**30 minutes**.\n\n"
                                    if urgent
                                    else
                                    "Your confirmed 3v3 match begins in "
                                    "**2 hours**.\n\n"
                                )
                                +
                                f"**Kickoff:** <t:{timestamp}:F> • <t:{timestamp}:R>\n"
                                "Press **Check In Now** below. Players who already "
                                "checked in are not messaged again."
                            ),
                            color=(
                                discord.Color.orange()
                                if urgent
                                else discord.Color.green()
                            ),
                        )
                        embed.set_footer(
                            text=(
                                "Globo Sports • Private match reminder • "
                                "Deletes after 48 hours"
                            )
                        )
                        await self.send_player_dm(
                            user,
                            embed=embed,
                            view=TwoHourCheckInDMView(self),
                        )
                        delivered += 1
                        continue
                    await self.send_player_dm(user,
                        f"⏰ Globo Sports challenge **#{row['id']}** begins "
                        f"in **{label}**: <t:{timestamp}:F>.\n"
                        + (
                            "Match check-in is now open in the Challenge Center."
                            if reminder_type == "30m"
                            else "Your confirmed 3v3 squad is locked."
                        )
                    )
                    delivered += 1
                except (discord.Forbidden, discord.HTTPException):
                    failed += 1
                    continue
            if reminder_type == "2h":
                await self.bot.db.audit(
                    int(row["guild_id"]),
                    int(self.bot.user.id) if self.bot.user else 0,
                    "top25.two_hour_checkin_reminder",
                    (
                        f"challenge={int(row['id'])};"
                        f"delivered={delivered};failed={failed}"
                    ),
                )
                if failed:
                    logging.warning(
                        "Challenge %s two-hour check-in reminder delivery: "
                        "%s delivered, %s failed.",
                        row["id"],
                        delivered,
                        failed,
                    )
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
        challenge = await self.bot.db.fetchone(
            """SELECT c.*,d.scheduled_at FROM challenges c
               LEFT JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=?""",
            (row["id"],),
        )
        if not challenge or challenge["status"] not in ACTIVE_STATUSES:
            return

        ready_rows = await self.bot.db.fetchall(
            """SELECT r.side,COUNT(ci.user_id) ready
               FROM ladder_challenge_roster_members r
               LEFT JOIN ladder_challenge_checkins ci
                 ON ci.challenge_id=r.challenge_id AND ci.user_id=r.user_id
               WHERE r.challenge_id=? AND r.active=1
                 AND r.squad_role IN ('captain','starter')
               GROUP BY r.side""",
            (row["id"],),
        )
        ready = {item["side"]: int(item["ready"]) for item in ready_rows}
        scheduled_at = challenge["scheduled_at"]
        if scheduled_at:
            try:
                scheduled = datetime.fromisoformat(scheduled_at).astimezone(timezone.utc)
            except ValueError:
                scheduled = None
            if (
                scheduled
                and datetime.now(timezone.utc) > scheduled + timedelta(minutes=10)
                and ready.get("challenger", 0) == 3
                and ready.get("defender", 0) < 3
            ):
                rank_movement, climbed = await self._apply_challenger_win(challenge)
                await self.bot.db.execute(
                    "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
                    (utc_now(), row["id"]),
                )
                await self.bot.db.execute(
                    """UPDATE ladder_challenge_details
                       SET challenger_score=2,defender_score=0,
                           review_note=?,reviewed_at=?
                       WHERE challenge_id=?""",
                    (
                        "Automatic defender failure-to-show: challenger squad checked in; defender squad did not.",
                        utc_now(),
                        row["id"],
                    ),
                )
                await self.record_challenge_outcome(challenge, 2, 0, climbed)
                await self.refresh_ladder_board(row["guild_id"])
                await self.post_case_update(
                    row["guild_id"],
                    row["id"],
                    "📉 Automatic No-Show — Rank Swapped",
                    (
                        f"**Challenger squad check-in:** {ready.get('challenger', 0)}/3\n"
                        f"**Defender squad check-in:** {ready.get('defender', 0)}/3\n\n"
                        "The defender side failed to appear inside the grace period. "
                        "The challenger is awarded the rank automatically."
                    ),
                    discord.Color.red(),
                )
                await self.post_challenge_recap(
                    dict(challenge),
                    "Automatic failure-to-show: defender side did not complete check-in inside the grace period.",
                    rank_movement,
                )
                return
            if (
                scheduled
                and datetime.now(timezone.utc) > scheduled + timedelta(minutes=10)
                and ready.get("defender", 0) == 3
                and ready.get("challenger", 0) < 3
            ):
                await self.bot.db.execute(
                    "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
                    (utc_now(), row["id"]),
                )
                await self.bot.db.execute(
                    """UPDATE ladder_challenge_details
                       SET challenger_score=0,defender_score=2,
                           review_note=?,reviewed_at=?
                       WHERE challenge_id=?""",
                    (
                        "Automatic challenger failure-to-show: defender squad checked in; challenger squad did not.",
                        utc_now(),
                        row["id"],
                    ),
                )
                await self.record_challenge_outcome(challenge, 0, 2, 0)
                await self.refresh_ladder_board(row["guild_id"])
                await self.post_case_update(
                    row["guild_id"],
                    row["id"],
                    "🛡️ Automatic No-Show — Defender Retains Rank",
                    (
                        f"**Challenger squad check-in:** {ready.get('challenger', 0)}/3\n"
                        f"**Defender squad check-in:** {ready.get('defender', 0)}/3\n\n"
                        "The challenger side failed to appear inside the grace period. "
                        "The defender wins by administrative forfeit and retains the rank."
                    ),
                    discord.Color.red(),
                )
                await self.post_challenge_recap(
                    dict(challenge),
                    "Automatic failure-to-show: challenger side did not complete check-in inside the grace period.",
                    "Defender retained the challenged rank.",
                )
                return

        await self.bot.db.execute(
            "UPDATE challenges SET status='overdue' WHERE id=?", (row["id"],)
        )
        guild = self.bot.get_guild(row["guild_id"])
        settings = await self.bot.db.fetchone(
            "SELECT * FROM ladder_settings WHERE guild_id=?", (row["guild_id"],)
        )
        channel = None
        if guild and settings:
            target_id = settings["panel_thread_id"] or settings["channel_id"]
            channel = guild.get_channel(target_id)
            if channel is None:
                try:
                    channel = await guild.fetch_channel(target_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    channel = None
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
            # Re-render every active public card once after a restart. This
            # repairs stale presentation state (for example, an accepted
            # replacement beside an inactive declined player) without changing
            # any competitive records.
            active_cards = await self.bot.db.fetchall(
                """SELECT id FROM challenges
                   WHERE guild_id=? AND status IN (
                       'pending','accepted','scheduled','live',
                       'awaiting_review','overdue'
                   )
                   ORDER BY id""",
                (guild.id,),
            )
            for card in active_cards:
                await self.refresh_public_challenge_card(
                    guild.id,
                    int(card["id"]),
                )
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
        clubhouse_id = DEFAULT_CLUBHOUSE_CHANNEL_ID
        channel = guild.get_channel(clubhouse_id)
        if channel is None:
            try:
                channel = await guild.fetch_channel(clubhouse_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if channel is None or not hasattr(channel, "send"):
            raise RuntimeError(
                f"Clubhouse Ladder announcement route {clubhouse_id} "
                "is unavailable or cannot receive messages."
            )
        embed = discord.Embed(
            title=(
                "🟢 LADDER CHALLENGES ARE NOW OPEN"
                if open_now
                else "🔒 LADDER CHALLENGES ARE NOW CLOSED"
            ),
            description=(
                f"{state}\n\n"
                "Existing accepted matches may still be completed within their "
                "seven-day deadline."
            ),
            color=discord.Color.green() if open_now else discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="⚔️ Challenge Center",
            value=channel_mention("challenge_center"),
            inline=True,
        )
        embed.add_field(
            name="📘 Rules",
            value=channel_mention("competition_rules"),
            inline=True,
        )
        embed.set_footer(text="Globo Sports • Top 25 Ladder Window")
        await channel.send(embed=embed)
        await self.bot.db.execute(
            "UPDATE ladder_settings SET last_window_state=?,updated_at=? WHERE guild_id=?",
            (state_key, utc_now(), guild.id),
        )

    @tasks.loop(minutes=1)
    async def window_monitor(self):
        try:
            await self.cleanup_expired_player_dms()
        except Exception:
            # Privacy cleanup is retried on the next pass and must never stop
            # challenge deadlines or live ladder processing.
            logging.exception("Expired player DM cleanup failed.")
        try:
            await self.reconcile_terminal_challenge_cards()
        except Exception:
            # Archive delivery and live-card cleanup are idempotent. A failed
            # pass is retried without duplicating the permanent archive record.
            logging.exception("Terminal Ladder card reconciliation failed.")
        try:
            await self.reconcile_approved_ladder_submissions()
        except Exception:
            # Results cleanup runs only after archive verification and retries
            # independently from rank, deadline, and challenge-window logic.
            logging.exception("Approved Ladder submission cleanup failed.")
        try:
            await self.reconcile_club_support_openings()
        except Exception:
            logging.exception("Ladder Club Support reconciliation failed.")
        try:
            await self.expire_stale_teammate_invites()
        except Exception:
            # Invite expiry must never stop deadline enforcement or window updates.
            logging.exception("Ladder teammate invite expiry processing failed.")
        try:
            await self.send_staged_replacement_picker_dms()
        except Exception:
            # Replacement assistance is recoverable and must not stop core ladder work.
            logging.exception("Ladder captain replacement picker delivery failed.")
        try:
            await self.send_scheduling_nudges()
        except Exception:
            # Pre-match nudge delivery must never stop deadline enforcement or
            # automatic challenge-window processing.
            logging.exception("Ladder scheduling nudge processing failed.")
        try:
            await self.send_scheduled_reminders()
        except Exception:
            # Reminder delivery must never stop deadline enforcement or
            # automatic challenge-window processing.
            logging.exception("Ladder reminder processing failed.")
        try:
            await self.send_challenge_concierge_reminders()
        except Exception:
            # Concierge DMs are presentation/assistive work. They must never
            # stop rank deadlines, screenshots, or challenge window handling.
            logging.exception("Ladder concierge processing failed.")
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
