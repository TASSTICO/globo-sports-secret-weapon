from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import csv
import hashlib
import io
import json
import re

import discord
from PIL import Image
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_match_participant, require_staff, serialized
from config import settings
from database import utc_now
from server_architecture import channel_id

DEFAULT_STAT_REVIEW_CHANNEL_ID = channel_id("staff_feed")
MATCH_RESULTS_CHANNEL_ID = channel_id("submit_results")
SUPPORTED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
MAX_SCREENSHOT_BYTES = 20 * 1024 * 1024


def normalized(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def json_object(text: str) -> dict:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    return json.loads(text)


class DiscordPlayerSearch(discord.ui.UserSelect):
    def __init__(
        self, cog: "StatScannerCog", batch_id: int, row_number: int,
        detected_name: str,
    ):
        super().__init__(
            placeholder=f"Search Discord for {detected_name}"[:150],
            min_values=1,
            max_values=1,
        )
        self.cog = cog
        self.batch_id = batch_id
        self.row_number = row_number
        self.detected_name = detected_name

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        selected = self.values[0]
        if not await self.cog.is_tournament_rostered(
            self.batch_id, selected.id
        ):
            teams = await self.cog.batch_match_teams(self.batch_id)
            await interaction.response.edit_message(
                content=(
                    f"🧩 <@{selected.id}> is a tournament fill-in.\n"
                    f"Choose the team **{self.detected_name}** played for."
                ),
                view=FillInTeamView(
                    self.cog, self.batch_id, self.row_number,
                    selected.id, teams,
                ),
            )
            return
        _, text = await self.cog.pair_player(
            interaction.guild_id, self.batch_id, self.row_number, selected.id
        )
        await interaction.response.edit_message(
            content=(
                f"{text}\n\n"
                "All names can now be checked on the ticket. "
                "Approve only after the displayed totals match the screenshots."
            ),
            view=StatBatchReviewView(self.cog, self.batch_id),
        )


class FillInTeamSelect(discord.ui.Select):
    def __init__(
        self, cog: "StatScannerCog", batch_id: int, row_number: int,
        user_id: int, teams: list,
    ):
        super().__init__(
            placeholder="Choose the fill-in player's team",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=str(team["name"])[:100],
                    value=str(team["id"]),
                    emoji=str(team["emoji"]) if team["emoji"] else "⚽",
                )
                for team in teams
            ],
        )
        self.cog = cog
        self.batch_id = batch_id
        self.row_number = row_number
        self.user_id = user_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        _, text = await self.cog.add_fill_in_and_pair(
            interaction.guild_id, self.batch_id, self.row_number,
            self.user_id, int(self.values[0]),
        )
        await interaction.response.edit_message(
            content=(
                f"{text}\n\n"
                "All names can now be checked on the ticket. "
                "Approve only after the displayed totals match the screenshots."
            ),
            view=StatBatchReviewView(self.cog, self.batch_id),
        )


class FillInTeamView(discord.ui.View):
    def __init__(
        self, cog: "StatScannerCog", batch_id: int, row_number: int,
        user_id: int, teams: list,
    ):
        super().__init__(timeout=180)
        self.add_item(
            FillInTeamSelect(cog, batch_id, row_number, user_id, teams)
        )


class DiscordPlayerSearchView(discord.ui.View):
    def __init__(
        self, cog: "StatScannerCog", batch_id: int, row_number: int,
        detected_name: str,
    ):
        super().__init__(timeout=180)
        self.add_item(
            DiscordPlayerSearch(
                cog, batch_id, row_number, detected_name
            )
        )


class UnknownPlayerSelect(discord.ui.Select):
    def __init__(
        self, cog: "StatScannerCog", batch_id: int, rows: list,
    ):
        options = [
            discord.SelectOption(
                label=str(row["detected_name"])[:100],
                value=str(row["row_number"]),
                description=f"Screenshot row {row['row_number']}",
                emoji="❓",
            )
            for row in rows[:25]
        ]
        super().__init__(
            placeholder="Choose the unidentified screenshot player",
            min_values=1,
            max_values=1,
            options=options,
        )
        self.cog = cog
        self.batch_id = batch_id
        self.rows = {
            int(row["row_number"]): str(row["detected_name"]) for row in rows
        }

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        row_number = int(self.values[0])
        detected_name = self.rows[row_number]
        await interaction.response.edit_message(
            content=(
                f"🔎 **Screenshot player:** `{detected_name}`\n"
                "Search for and select the matching Discord player below."
            ),
            view=DiscordPlayerSearchView(
                self.cog, self.batch_id, row_number, detected_name
            ),
        )


class UnknownPlayerSelectView(discord.ui.View):
    def __init__(
        self, cog: "StatScannerCog", batch_id: int, rows: list,
    ):
        super().__init__(timeout=180)
        self.add_item(UnknownPlayerSelect(cog, batch_id, rows))


class StatBatchReviewView(discord.ui.View):
    def __init__(self, cog: "StatScannerCog", batch_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.batch_id = batch_id
        pair = discord.ui.Button(
            label="Pair Unknown Player",
            emoji="🔗",
            style=discord.ButtonStyle.primary,
            custom_id=f"globo:stats:pair:{batch_id}",
        )
        pair.callback = self.open_pair
        self.add_item(pair)
        approve = discord.ui.Button(
            label="Approve Player Stats",
            style=discord.ButtonStyle.success,
            custom_id=f"globo:stats:approve:{batch_id}",
        )
        reject = discord.ui.Button(
            label="Reject Stats",
            style=discord.ButtonStyle.danger,
            custom_id=f"globo:stats:reject:{batch_id}",
        )
        approve.callback = self.approve_stats
        reject.callback = self.reject_stats
        self.add_item(approve)
        self.add_item(reject)

    async def open_pair(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        rows = await self.cog.bot.db.fetchall(
            """SELECT row_number,detected_name FROM stat_scan_rows
               WHERE batch_id=? AND user_id IS NULL ORDER BY row_number""",
            (self.batch_id,),
        )
        if not rows:
            await interaction.response.send_message(
                (
                    "✅ Every extracted player in this batch is already paired.\n\n"
                    "Use **Approve Player Stats** below to finalize this batch, "
                    "or **Reject Stats** if any displayed value is wrong."
                ),
                view=StatBatchReviewView(self.cog, self.batch_id),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "First choose the unidentified name shown in the screenshot.",
            view=UnknownPlayerSelectView(self.cog, self.batch_id, rows),
            ephemeral=True,
        )

    async def approve_stats(self, interaction: discord.Interaction) -> None:
        # Discord requires an acknowledgement within three seconds.  Defer
        # before entering the serialized approval path, which may be waiting
        # behind another staff approval.
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.approve.callback(
            self.cog, interaction, self.batch_id, "", False
        )

    async def reject_stats(self, interaction: discord.Interaction) -> None:
        await self.cog.reject.callback(
            self.cog, interaction, self.batch_id, "Rejected from review ticket"
        )


class FailedStatBatchView(discord.ui.View):
    """Failed extraction tickets must never expose an approval action."""

    def __init__(self, cog: "StatScannerCog", batch_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.batch_id = batch_id
        dismiss = discord.ui.Button(
            label="Dismiss Failed Scan",
            emoji="🗑️",
            style=discord.ButtonStyle.danger,
            custom_id=f"globo:stats:dismiss-failed:{batch_id}",
        )
        dismiss.callback = self.dismiss
        self.add_item(dismiss)

    async def dismiss(self, interaction: discord.Interaction) -> None:
        await self.cog.reject.callback(
            self.cog,
            interaction,
            self.batch_id,
            "Extraction returned zero player rows; dismissed by staff",
        )


class MatchUnknownPlayerSelect(discord.ui.Select):
    def __init__(self, cog: "StatScannerCog", match_id: int, rows: list):
        super().__init__(
            placeholder="Choose an unidentified screenshot name",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=str(row["detected_name"])[:100],
                    description=f"Batch {row['batch_id']} · row {row['row_number']}",
                    value=f"{row['batch_id']}:{row['row_number']}",
                )
                for row in rows[:25]
            ],
        )
        self.cog = cog
        self.match_id = match_id
        self.rows = {
            f"{row['batch_id']}:{row['row_number']}": row
            for row in rows
        }

    async def callback(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        row = self.rows[self.values[0]]
        await interaction.response.edit_message(
            content=(
                f"🔎 Screenshot player: **{row['detected_name']}**\n"
                "Search for the matching Discord player."
            ),
            view=DiscordPlayerSearchView(
                self.cog,
                row["batch_id"],
                row["row_number"],
                row["detected_name"],
            ),
        )


class MatchUnknownPlayerSelectView(discord.ui.View):
    def __init__(self, cog: "StatScannerCog", match_id: int, rows: list):
        super().__init__(timeout=180)
        self.add_item(MatchUnknownPlayerSelect(cog, match_id, rows))


class MatchStatReviewView(discord.ui.View):
    """One commissioner decision for every unique stat image in a match."""

    def __init__(self, cog: "StatScannerCog", match_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.match_id = match_id
        pair = discord.ui.Button(
            label="Pair Unknown Player",
            style=discord.ButtonStyle.primary,
            custom_id=f"globo:match-stats:pair:{match_id}",
        )
        approve = discord.ui.Button(
            label="Approve Match Stats",
            style=discord.ButtonStyle.success,
            custom_id=f"globo:match-stats:approve:{match_id}",
        )
        reject = discord.ui.Button(
            label="Reject Match Stats",
            style=discord.ButtonStyle.danger,
            custom_id=f"globo:match-stats:reject:{match_id}",
        )
        pair.callback = self.pair
        approve.callback = self.approve
        reject.callback = self.reject
        self.add_item(pair)
        self.add_item(approve)
        self.add_item(reject)

    async def pair(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        rows = await self.cog.bot.db.fetchall(
            """SELECT r.batch_id,r.row_number,r.detected_name
               FROM stat_scan_rows r
               JOIN stat_scan_batches b ON b.id=r.batch_id
               WHERE b.match_id=? AND b.status='pending'
               AND r.user_id IS NULL
               ORDER BY r.batch_id,r.row_number""",
            (self.match_id,),
        )
        if not rows:
            await interaction.response.send_message(
                "✅ Every screenshot player in this match is already paired.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "Choose the screenshot name that needs a Discord account.",
            view=MatchUnknownPlayerSelectView(
                self.cog, self.match_id, rows
            ),
            ephemeral=True,
        )

    async def approve(self, interaction: discord.Interaction) -> None:
        await self.cog.approve_match_stats(interaction, self.match_id)

    async def reject(self, interaction: discord.Interaction) -> None:
        await self.cog.reject_match_stats(interaction, self.match_id)


class StatScannerCog(commands.Cog):
    scan = app_commands.Group(name="stat-scan", description="Extract and approve player stats from screenshots.")
    key = app_commands.Group(name="stat-key", description="Configure performance-point scoring weights.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._approval_lock = asyncio.Lock()
        self._intake_lock = asyncio.Lock()
        self._intake_semaphore = asyncio.Semaphore(3)
        self._message_context: dict[int, str] = {}
        if hasattr(bot, "wait_until_ready"):
            self.backfill_results_channel.start()

    def cog_unload(self) -> None:
        self.backfill_results_channel.cancel()

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            "SELECT id FROM stat_scan_batches WHERE status='pending'"
        )
        for row in rows:
            count = await self.bot.db.fetchone(
                "SELECT COUNT(*) total FROM stat_scan_rows WHERE batch_id=?",
                (row["id"],),
            )
            view = (
                StatBatchReviewView(self, row["id"])
                if count and count["total"]
                else FailedStatBatchView(self, row["id"])
            )
            self.bot.add_view(view)
        matches = await self.bot.db.fetchall(
            """SELECT DISTINCT match_id FROM stat_scan_batches
               WHERE status='pending' AND EXISTS (
                   SELECT 1 FROM stat_scan_rows r
                   WHERE r.batch_id=stat_scan_batches.id
               )"""
        )
        for match in matches:
            self.bot.add_view(MatchStatReviewView(self, match["match_id"]))

    async def pair_player(
        self, guild_id: int, batch_id: int, row_number: int, user_id: int
    ) -> tuple[bool, str]:
        batch = await self.bot.db.fetchone(
            """SELECT * FROM stat_scan_batches
               WHERE id=? AND guild_id=? AND status='pending'""",
            (batch_id, guild_id),
        )
        row = await self.bot.db.fetchone(
            "SELECT detected_name FROM stat_scan_rows "
            "WHERE batch_id=? AND row_number=?",
            (batch_id, row_number),
        )
        roster = await self.bot.db.fetchone(
            """SELECT team_id FROM roster_members
               WHERE tournament_id=? AND user_id=?""",
            (batch["tournament_id"], user_id),
        ) if batch and user_id else None
        if not batch or not row or not roster:
            return False, (
                "That row or rostered Discord player could not be found. "
                "Use the row number shown on the ticket."
            )
        await self.bot.db.execute(
            """UPDATE stat_scan_rows SET user_id=?,team_id=?,resolution='staff',
               confidence=1 WHERE batch_id=? AND row_number=?""",
            (user_id, roster["team_id"], batch_id, row_number),
        )
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO player_aliases(
               guild_id,user_id,alias,created_at) VALUES(?,?,?,?)""",
            (guild_id, user_id, row["detected_name"], utc_now()),
        )
        await self.refresh_match_stat_ticket(batch["match_id"])
        return True, (
            f"✅ **{row['detected_name']}** is paired with <@{user_id}>. "
            "The bot will remember this Rematch name."
        )

    async def is_tournament_rostered(
        self, batch_id: int, user_id: int
    ) -> bool:
        row = await self.bot.db.fetchone(
            """SELECT 1 FROM roster_members r
               JOIN stat_scan_batches b ON b.tournament_id=r.tournament_id
               WHERE b.id=? AND r.user_id=?""",
            (batch_id, user_id),
        )
        return bool(row)

    async def batch_match_teams(self, batch_id: int) -> list:
        return await self.bot.db.fetchall(
            """SELECT t.id,t.name,t.emoji FROM teams t
               JOIN matches m ON t.id IN (m.team1_id,m.team2_id)
               JOIN stat_scan_batches b ON b.match_id=m.id
               WHERE b.id=? ORDER BY t.id""",
            (batch_id,),
        )

    async def add_fill_in_and_pair(
        self, guild_id: int, batch_id: int, row_number: int,
        user_id: int, team_id: int,
    ) -> tuple[bool, str]:
        batch = await self.bot.db.fetchone(
            """SELECT b.*,m.team1_id,m.team2_id FROM stat_scan_batches b
               JOIN matches m ON m.id=b.match_id
               WHERE b.id=? AND b.guild_id=? AND b.status='pending'""",
            (batch_id, guild_id),
        )
        row = await self.bot.db.fetchone(
            """SELECT detected_name FROM stat_scan_rows
               WHERE batch_id=? AND row_number=?""",
            (batch_id, row_number),
        )
        if (
            not batch or not row
            or team_id not in {batch["team1_id"], batch["team2_id"]}
        ):
            return False, "That pending row or match team could not be found."
        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is None and guild:
            try:
                member = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        if member is None:
            return False, "That Discord member is no longer in this server."
        position = "Unspecified"
        role_text = " ".join(role.name.casefold() for role in member.roles)
        for keyword, label in (
            ("goalkeeper", "Goalkeeper"),
            ("defender", "Defender"),
            ("midfielder", "Midfielder"),
            ("attacker", "Attacker"),
        ):
            if keyword in role_text:
                position = label
                break
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO roster_members(
               tournament_id,team_id,user_id,display_name,position,is_sub)
               VALUES(?,?,?,?,?,1)""",
            (
                batch["tournament_id"], team_id, user_id,
                member.display_name, position,
            ),
        )
        success, text = await self.pair_player(
            guild_id, batch_id, row_number, user_id
        )
        if success:
            text += (
                "\n📊 Added as a fill-in participant; event and lifetime "
                "statistics will be tracked."
            )
        return success, text

    @staticmethod
    def attachment_problem(attachment: discord.Attachment) -> str | None:
        content_type = (attachment.content_type or "").casefold().split(";", 1)[0]
        if content_type not in SUPPORTED_IMAGE_TYPES:
            return (
                f"`{attachment.filename}` uses unsupported type "
                f"`{content_type or 'unknown'}`"
            )
        if attachment.size <= 0:
            return f"`{attachment.filename}` is empty"
        if attachment.size > MAX_SCREENSHOT_BYTES:
            return f"`{attachment.filename}` is larger than 20 MB"
        if not attachment.width or not attachment.height:
            return (
                f"`{attachment.filename}` was not rendered by Discord as an image"
            )
        if attachment.width < 320 or attachment.height < 180:
            return (
                f"`{attachment.filename}` is too small to read reliably "
                f"({attachment.width}×{attachment.height})"
            )
        return None

    async def refresh_match_stat_ticket(self, match_id: int) -> str | None:
        match = await self._match(match_id)
        if not match:
            return None
        batches = await self.bot.db.fetchall(
            """SELECT * FROM stat_scan_batches
               WHERE match_id=? AND status='pending'
               AND EXISTS (
                   SELECT 1 FROM stat_scan_rows r
                   WHERE r.batch_id=stat_scan_batches.id
               )
               ORDER BY id""",
            (match_id,),
        )
        if not batches:
            return None
        configured = await self.bot.db.get_setting(
            match["guild_id"], "stat_review_channel_id"
        )
        channel_id = (
            int(configured) if configured else DEFAULT_STAT_REVIEW_CHANNEL_ID
        )
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None

        roster = await self.bot.db.fetchall(
            """SELECT user_id,display_name FROM roster_members
               WHERE tournament_id=?""",
            (match["tournament_id"],),
        )
        names = {
            row["user_id"]: row["display_name"]
            for row in roster
            if row["user_id"]
        }
        totals: dict[object, dict] = {}
        image_urls: list[str] = []
        seen_urls: set[str] = set()
        unresolved = 0
        for batch in batches:
            for url in json.loads(batch["image_urls"] or "[]"):
                stable = url.split("?", 1)[0]
                if stable not in seen_urls:
                    seen_urls.add(stable)
                    image_urls.append(url)
            rows = await self.bot.db.fetchall(
                """SELECT * FROM stat_scan_rows
                   WHERE batch_id=? ORDER BY row_number""",
                (batch["id"],),
            )
            for row in rows:
                if row["user_id"]:
                    key: object = row["user_id"]
                    label = names.get(row["user_id"], row["detected_name"])
                else:
                    unresolved += 1
                    key = f"{batch['id']}:{row['row_number']}"
                    label = f"⚠️ {row['detected_name']}"
                total = totals.setdefault(
                    key,
                    {
                        "label": label,
                        "goals": 0,
                        "assists": 0,
                        "interceptions": 0,
                        "saves": 0,
                        "mvps": 0,
                    },
                )
                for field in (
                    "goals", "assists", "interceptions", "saves", "mvps"
                ):
                    total[field] += row[field]

        lines = [
            (
                f"**{total['label']}** · ⚽ {total['goals']} · "
                f"🎯 {total['assists']} · 🛡️ {total['interceptions']} · "
                f"🧤 {total['saves']} · ⭐ {total['mvps']}"
            )
            for total in totals.values()
        ]
        ready = unresolved == 0
        summary = discord.Embed(
            title=(
                f"✅ MATCH {match_id} PLAYER STATS — READY"
                if ready
                else f"⚠️ MATCH {match_id} PLAYER STATS — PAIR NAMES"
            ),
            description=(
                f"**{match['team1_name']} vs {match['team2_name']}**\n"
                f"Unique screenshots: **{len(image_urls)}** · "
                f"Game batches: **{len(batches)}** · "
                f"Players: **{len(totals)}** · Unresolved: **{unresolved}**\n\n"
                "These are the **combined series totals**. Compare them with "
                "every screenshot below, then make one decision."
            ),
            color=discord.Color.green() if ready else discord.Color.orange(),
        )
        for page in range(0, len(lines), 5):
            summary.add_field(
                name=(
                    "Combined player totals"
                    if page == 0
                    else "Combined player totals — continued"
                ),
                value="\n".join(lines[page:page + 5])[:1024],
                inline=False,
            )
        summary.add_field(
            name="Commissioner action",
            value=(
                "Press **Approve Match Stats** once. Every unique game batch "
                "is applied exactly once, then profiles and the checklist update."
            ),
            inline=False,
        )
        summary.set_footer(
            text="One match • One stat ticket • Duplicate images excluded"
        )
        embeds = [summary]
        for number, url in enumerate(image_urls[:9], 1):
            image = discord.Embed(
                title=f"Game screenshot {number}/{len(image_urls)}",
                color=discord.Color.dark_grey(),
            )
            image.set_image(url=url)
            embeds.append(image)

        key = f"match_stat_review_message_{match_id}"
        message_id = await self.bot.db.get_setting(match["guild_id"], key)
        message = None
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        view = MatchStatReviewView(self, match_id)
        if message is None:
            message = await channel.send(embeds=embeds, view=view)
            await self.bot.db.set_setting(
                match["guild_id"], key, str(message.id)
            )
        else:
            await message.edit(embeds=embeds, view=view)
        self.bot.add_view(view)
        return message.jump_url

    async def approve_match_stats(
        self, interaction: discord.Interaction, match_id: int
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        batches = await self.bot.db.fetchall(
            """SELECT id FROM stat_scan_batches
               WHERE match_id=? AND status='pending'
               AND EXISTS (
                   SELECT 1 FROM stat_scan_rows r
                   WHERE r.batch_id=stat_scan_batches.id
               )
               ORDER BY id""",
            (match_id,),
        )
        if not batches:
            await interaction.followup.send(
                "This match has no pending unique stat batches.",
                ephemeral=True,
            )
            return
        for batch in batches:
            ready, reason, _, _, _ = await self.validate_batch_for_approval(
                batch["id"], interaction.guild_id
            )
            if not ready:
                await interaction.followup.send(
                    f"Batch `{batch['id']}` stopped approval: {reason}",
                    ephemeral=True,
                )
                return
        approved = 0
        tournament_id = None
        async with self._approval_lock:
            for batch in batches:
                success, reason, tournament_id = await self.approve_batch_data(
                    batch["id"],
                    interaction.guild_id,
                    interaction.user.id,
                    "Approved from combined match-stat ticket",
                )
                if not success:
                    await interaction.followup.send(
                        f"Stopped at batch `{batch['id']}`: {reason}",
                        ephemeral=True,
                    )
                    return
                approved += 1
        if interaction.message:
            embeds = interaction.message.embeds
            if embeds:
                embeds[0].title = f"✅ MATCH {match_id} PLAYER STATS — APPROVED"
                embeds[0].color = discord.Color.green()
            try:
                await interaction.message.edit(embeds=embeds, view=None)
            except discord.HTTPException:
                pass
        automation = self.bot.get_cog("AutomationCog")
        if automation and tournament_id:
            await automation.refresh_tournament_checklist(tournament_id)
        await interaction.followup.send(
            f"✅ Match `{match_id}` stats approved. Applied **{approved}** "
            "unique game batch(es); profiles and checklists were rebuilt.",
            ephemeral=True,
        )

    async def reject_match_stats(
        self, interaction: discord.Interaction, match_id: int
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        batches = await self.bot.db.fetchall(
            """SELECT id,tournament_id FROM stat_scan_batches
               WHERE match_id=? AND status='pending'""",
            (match_id,),
        )
        for batch in batches:
            await self.bot.db.execute(
                """UPDATE stat_scan_batches SET status='rejected',
                   reviewed_by=?,review_note=?,reviewed_at=?
                   WHERE id=? AND status='pending'""",
                (
                    interaction.user.id,
                    "Rejected from combined match-stat ticket",
                    utc_now(),
                    batch["id"],
                ),
            )
        automation = self.bot.get_cog("AutomationCog")
        if automation and batches:
            await automation.refresh_tournament_checklist(
                batches[0]["tournament_id"]
            )
        if interaction.message:
            embeds = interaction.message.embeds
            if embeds:
                embeds[0].title = f"❌ MATCH {match_id} PLAYER STATS — REJECTED"
                embeds[0].color = discord.Color.red()
            try:
                await interaction.message.edit(embeds=embeds, view=None)
            except discord.HTTPException:
                pass
        await interaction.followup.send(
            f"Rejected {len(batches)} pending stat batch(es). "
            "No player totals changed.",
            ephemeral=True,
        )

    async def post_batch_ticket(
        self, batch_id: int, *, warning: str | None = None
    ) -> str | None:
        batch = await self.bot.db.fetchone(
            "SELECT * FROM stat_scan_batches WHERE id=?", (batch_id,)
        )
        if not batch:
            return None
        configured = await self.bot.db.get_setting(
            batch["guild_id"], "stat_review_channel_id"
        )
        channel_id = (
            int(configured) if configured else DEFAULT_STAT_REVIEW_CHANNEL_ID
        )
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        urls = json.loads(batch["image_urls"] or "[]")
        rows = await self.bot.db.fetchall(
            "SELECT * FROM stat_scan_rows WHERE batch_id=? ORDER BY row_number",
            (batch_id,),
        )
        if rows:
            return await self.refresh_match_stat_ticket(batch["match_id"])
        unresolved = sum(1 for row in rows if not row["user_id"])
        failed = not rows
        embed = discord.Embed(
            title=(
                f"❌ Match {batch['match_id']} · Batch {batch_id} — FAILED SCAN"
                if failed
                else f"⚠️ Match {batch['match_id']} · Batch {batch_id} — NEEDS PAIRING"
                if warning
                else f"📊 Match {batch['match_id']} · Batch {batch_id} — READY TO CHECK"
            ),
            description=(
                f"**Screenshots:** {len(urls)} · **Players found:** {len(rows)} · "
                f"**Names needing a link:** {unresolved}\n"
                f"**Reader confidence:** {batch['extraction_confidence']:.0%}"
            ),
            color=(
                discord.Color.red()
                if failed
                else discord.Color.orange()
                if warning or unresolved
                else discord.Color.green()
            ),
        )
        if warning:
            embed.add_field(
                name="Why the reader stopped",
                value=warning[:1024],
                inline=False,
            )
        if urls and not warning:
            embed.set_image(url=urls[0])
        embed.add_field(
            name="Commissioner action",
            value=(
                "**Do not approve this ticket.** It contains no extracted player "
                "statistics. Press **Dismiss Failed Scan**. This removes only the "
                "failed review item and changes no player totals."
                if failed
                else
                "1. Compare every line below with the screenshot.\n"
                "2. Use **Pair Unknown Player** only if a name is unresolved.\n"
                "3. Press **Approve Player Stats** when every value is correct, "
                "or **Reject Stats** if this batch should not count."
            ),
            inline=False,
        )
        if rows:
            preview = []
            for row in rows[:10]:
                owner = f"<@{row['user_id']}>" if row["user_id"] else "⚠️ unresolved"
                preview.append(
                    f"**{row['detected_name']}** → {owner} | "
                    f"⚽{row['goals']} 🎯{row['assists']} "
                    f"🛡️{row['interceptions']} 🧤{row['saves']} ⭐{row['mvps']}"
                )
            embed.add_field(
                name="Extracted values — compare with image",
                value="\n".join(preview)[:1024],
                inline=False,
            )
        embed.set_footer(
            text=(
                "Globo Sports • One ticket = one stat batch • "
                "Nothing counts until commissioner approval"
            )
        )
        view = (
            FailedStatBatchView(self, batch_id)
            if failed
            else StatBatchReviewView(self, batch_id)
        )
        message = await channel.send(embed=embed, view=view)
        self.bot.add_view(view)
        return message.jump_url

    async def _match(self, match_id: int):
        return await self.bot.db.fetchone(
            """SELECT m.*,t.guild_id,a.name team1_name,b.name team2_name FROM matches m
               JOIN tournaments t ON t.id=m.tournament_id JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id WHERE m.id=?""", (match_id,))

    async def _extract(self, match, urls: list[str]) -> tuple[list[dict], float, str]:
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        from openai import AsyncOpenAI
        candidates = await self._candidates(match)
        team_rosters: dict[int, list[str]] = {
            match["team1_id"]: [],
            match["team2_id"]: [],
        }
        for candidate in candidates:
            team_rosters.setdefault(candidate["team_id"], []).append(
                candidate["display_name"]
            )
        roster_context = (
            f"{match['team1_name']} roster: "
            f"{', '.join(team_rosters.get(match['team1_id'], [])) or 'unknown'}.\n"
            f"{match['team2_name']} roster: "
            f"{', '.join(team_rosters.get(match['team2_id'], [])) or 'unknown'}."
        )
        content: list[dict] = [{
            "type": "input_text",
            "text": (
                f"Extract the complete player stat table for {match['team1_name']} "
                f"vs {match['team2_name']} from all supplied screenshots.\n"
                f"{roster_context}\n"
                "The screenshot may label sides HOME and AWAY instead of official "
                "team names. Match every visible player to the supplied roster and "
                "return that player's official team name; never return HOME or AWAY. "
                "Rematch columns are Goal, Assist, Pass, Interception, Save, and Score. "
                "Extract only Goal, Assist, Interception, Save, and the MVP marker. "
                "Ignore Pass, Score, the jersey-number box immediately after each "
                "player name, and both Total match rows. Set mvps to 1 only when the "
                "row visibly shows the MVP label/marker; otherwise set it to 0. "
                "Use the roster only to correct obvious OCR spelling; never add a player "
                "whose row is not visible. Read each number under its visible column "
                "header and consolidate duplicate rows across images. Never shift a "
                "number into an adjacent column and never invent a number. Every returned "
                "row must explicitly contain every requested numeric field. If any value "
                "cannot be read, omit that player row so staff review detects the missing player. "
                "Return only JSON with this shape: {\"players\":[{\"name\":string,\"team\":string,"
                "\"goals\":integer,\"assists\":integer,\"interceptions\":integer,\"saves\":integer,"
                "\"mvps\":integer,\"confidence\":0..1}],\"confidence\":0..1}."
            ),
        }]
        content.extend(
            {"type": "input_image", "image_url": url, "detail": "high"}
            for url in urls
        )
        client = AsyncOpenAI(
            api_key=settings.openai_api_key,
            timeout=90.0,
            max_retries=2,
        )
        response = await client.responses.create(
            model=settings.openai_vision_model,
            input=[{"role": "user", "content": content}],
        )
        raw = response.output_text
        data = json_object(raw)
        players = data.get("players", [])
        if not isinstance(players, list) or not players:
            raise ValueError("No player rows were detected")
        combined: dict[tuple[str, str], dict] = {}
        numeric_fields = (
            "goals", "assists", "interceptions", "saves", "mvps"
        )
        for item in players:
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            name_key = normalized(name)
            team = str(item.get("team", "")).strip()
            team_key = normalized(team)
            if any(field not in item or item[field] is None for field in numeric_fields):
                continue
            values = {field: int(item[field]) for field in numeric_fields}
            if any(value < 0 or value > 99 for value in values.values()):
                raise ValueError(f"Implausible extracted stat value for {name}")
            confidence = min(
                1.0, max(0.0, float(item.get("confidence", 0) or 0))
            )
            key = (name_key, team_key)
            existing = combined.get(key)
            if existing:
                for field in numeric_fields:
                    existing[field] += values[field]
                existing["confidence"] = min(
                    existing["confidence"], confidence
                )
            else:
                combined[key] = {
                    "name": name[:100],
                    "team": team[:100],
                    **values,
                    "confidence": confidence,
                }
        clean = list(combined.values())
        if not clean:
            raise ValueError("No usable player rows were detected")
        return clean, min(1.0, max(0.0, float(data.get("confidence", 0) or 0))), raw

    async def _candidates(self, match) -> list[dict]:
        roster = await self.bot.db.fetchall(
            """SELECT r.user_id,r.display_name,r.team_id FROM roster_members r
               WHERE r.tournament_id=? AND r.team_id IN (?,?) AND r.user_id IS NOT NULL""",
            (match["tournament_id"], match["team1_id"], match["team2_id"]),
        )
        aliases = await self.bot.db.fetchall(
            "SELECT user_id,alias FROM player_aliases WHERE guild_id=?", (match["guild_id"],))
        alias_map: dict[int, list[str]] = {}
        for row in aliases:
            alias_map.setdefault(row["user_id"], []).append(row["alias"])
        return [{**dict(row), "names": [row["display_name"], *alias_map.get(row["user_id"], [])]}
                for row in roster]

    def _resolve(self, detected: str, team_hint: str, match, candidates: list[dict]):
        target = normalized(detected)
        hint = normalized(team_hint)
        ranked = []
        for candidate in candidates:
            if hint and hint not in {"home", "away"}:
                expected = normalized(match["team1_name"] if candidate["team_id"] == match["team1_id"]
                                      else match["team2_name"])
                if SequenceMatcher(None, hint, expected).ratio() < .55:
                    continue
            score = max(SequenceMatcher(None, target, normalized(name)).ratio() for name in candidate["names"])
            ranked.append((score, candidate))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        if not ranked or ranked[0][0] < .82:
            return None, 0.0
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < .08:
            return None, ranked[0][0]
        return ranked[0][1], ranked[0][0]

    async def _nearby_caption(self, message: discord.Message) -> str:
        parts = [message.content or ""]
        nearby_parts: list[tuple[float, str]] = []
        try:
            async for nearby in message.channel.history(
                limit=24, around=message, oldest_first=True
            ):
                distance = abs(
                    (nearby.created_at - message.created_at).total_seconds()
                )
                if (
                    nearby.id == message.id
                    or nearby.author.bot
                    or not nearby.content
                    or distance > 480
                ):
                    continue
                nearby_parts.append((distance, nearby.content))
        except (discord.Forbidden, discord.HTTPException):
            pass
        parts.extend(text for _, text in sorted(nearby_parts))
        context = "\n".join(part for part in parts if part).strip()
        self._message_context[message.id] = context
        return context

    async def _identify_message_match(
        self, message: discord.Message, images: list[discord.Attachment]
    ):
        context = await self._nearby_caption(message)
        explicit = re.search(
            r"\b(?:match\s*#?|m\s*#?)\s*(\d{1,3})\b",
            context,
            re.I,
        )
        if explicit:
            match = await self._match(int(explicit.group(1)))
            if match and match["guild_id"] == message.guild.id:
                return match, 1.0, "match number in caption"

        matches = await self.bot.db.fetchall(
            """SELECT m.id,m.tournament_id,m.team1_id,m.team2_id,m.best_of,
                      a.name team1_name,b.name team2_name,t.guild_id
               FROM matches m
               JOIN tournaments t ON t.id=m.tournament_id
               JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id
               WHERE t.guild_id=? AND m.status IN (
                   'scheduled','live','reported','approved','completed'
               )
               ORDER BY CASE m.status WHEN 'live' THEN 0 WHEN 'reported' THEN 1 ELSE 2 END,
                        m.round_number,m.schedule_order,m.id""",
            (message.guild.id,),
        )
        if not matches:
            return None, 0.0, "no active schedule"
        context_key = normalized(context)
        deterministic = []
        for row in matches:
            first = normalized(row["team1_name"].split("—")[-1].split("-")[-1])
            second = normalized(row["team2_name"].split("—")[-1].split("-")[-1])
            if first and second and first in context_key and second in context_key:
                deterministic.append(row)
        if len(deterministic) == 1:
            return await self._match(deterministic[0]["id"]), 0.99, "nearby team caption"
        if not settings.openai_api_key:
            return None, 0.0, "image service unavailable"
        team_ids = sorted(
            {
                team_id
                for row in matches
                for team_id in (row["team1_id"], row["team2_id"])
            }
        )
        placeholders = ",".join("?" for _ in team_ids)
        roster_rows = await self.bot.db.fetchall(
            f"""SELECT r.team_id,r.display_name FROM roster_members r
                WHERE r.team_id IN ({placeholders})""",
            tuple(team_ids),
        )
        rosters: dict[int, list[str]] = {}
        for row in roster_rows:
            rosters.setdefault(row["team_id"], []).append(row["display_name"])
        choices = "\n".join(
            f"Match {row['id']}: {row['team1_name']} "
            f"({', '.join(rosters.get(row['team1_id'], []))}) vs "
            f"{row['team2_name']} "
            f"({', '.join(rosters.get(row['team2_id'], []))})"
            for row in matches
        )
        try:
            from openai import AsyncOpenAI
            content = [{
                "type": "input_text",
                "text": (
                    "Select which scheduled match these Rematch scoreboard images "
                    "belong to by comparing every visible player name with the official "
                    f"rosters. Nearby caption context: {context!r}\n{choices}\n"
                    "Return only JSON: {\"match_id\":integer|null,"
                    "\"confidence\":0..1,\"reason\":string}. Return null instead of "
                    "guessing when the teams cannot be identified."
                ),
            }]
            content.extend(
                {"type": "input_image", "image_url": item.url, "detail": "high"}
                for item in images
            )
            client = AsyncOpenAI(
                api_key=settings.openai_api_key, timeout=90.0, max_retries=2
            )
            response = await client.responses.create(
                model=settings.openai_vision_model,
                input=[{"role": "user", "content": content}],
            )
            data = json_object(response.output_text)
            confidence = float(data.get("confidence", 0) or 0)
            match_id = data.get("match_id")
            if match_id is None or confidence < 0.75:
                return None, confidence, str(data.get("reason", "uncertain"))
            match = await self._match(int(match_id))
            valid_ids = {row["id"] for row in matches}
            if not match or match["id"] not in valid_ids:
                return None, 0.0, "returned match is not active"
            return match, confidence, str(data.get("reason", "roster match"))
        except Exception as exc:
            return None, 0.0, f"{type(exc).__name__}: {exc}"

    async def _ingest_message_stats(
        self,
        message: discord.Message,
        match,
        images: list[discord.Attachment],
    ) -> tuple[int, int, int, float, str | None]:
        existing = await self.bot.db.fetchone(
            "SELECT id FROM stat_scan_batches WHERE source_message_id=?",
            (message.id,),
        )
        if existing:
            rows = await self.bot.db.fetchall(
                "SELECT user_id FROM stat_scan_rows WHERE batch_id=?",
                (existing["id"],),
            )
            return (
                existing["id"], len(rows),
                sum(1 for row in rows if row["user_id"]), 0.0, None,
            )
        problems = [
            problem for item in images
            if (problem := self.attachment_problem(item))
        ]
        warning = None
        players: list[dict] = []
        confidence = 0.0
        raw = ""
        if problems:
            warning = "\n".join(problems)
            raw = json.dumps({"render_validation_failed": problems})
        else:
            try:
                players, confidence, raw = await self._extract(
                    match, [item.url for item in images]
                )
            except Exception as exc:
                warning = f"{type(exc).__name__}: {exc}"
                raw = json.dumps({"extraction_failed": warning})
        batch_id = await self.bot.db.execute(
            """INSERT INTO stat_scan_batches(
               guild_id,tournament_id,match_id,submitted_by,image_urls,status,
               raw_result,extraction_confidence,created_at,source_message_id)
               VALUES(?,?,?,?,?,'pending',?,?,?,?)""",
            (
                message.guild.id, match["tournament_id"], match["id"],
                message.author.id, json.dumps([item.url for item in images]),
                raw[:12000], confidence, utc_now(), message.id,
            ),
        )
        candidates = await self._candidates(match)
        resolved = 0
        for number, player in enumerate(players, 1):
            candidate, name_score = self._resolve(
                player["name"], player["team"], match, candidates
            )
            if candidate:
                resolved += 1
            await self.bot.db.execute(
                """INSERT INTO stat_scan_rows(
                   batch_id,row_number,detected_name,user_id,team_id,goals,assists,
                   interceptions,saves,mvps,confidence,resolution)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    batch_id, number, player["name"],
                    candidate["user_id"] if candidate else None,
                    candidate["team_id"] if candidate else None,
                    player["goals"], player["assists"],
                    player["interceptions"], player["saves"], player["mvps"],
                    min(player["confidence"], name_score)
                    if candidate else player["confidence"],
                    "auto" if candidate else "unresolved",
                ),
            )
        ticket = await self.post_batch_ticket(batch_id, warning=warning)
        return batch_id, len(players), resolved, confidence, ticket

    async def _unique_images(
        self, message: discord.Message, images: list[discord.Attachment]
    ) -> list[tuple[discord.Attachment, str, str | None]]:
        unique: list[tuple[discord.Attachment, str, str | None]] = []
        local_hashes: set[str] = set()
        local_visual_hashes: list[str] = []
        known_visual_hashes = [
            row["perceptual_hash"]
            for row in await self.bot.db.fetchall(
                """SELECT perceptual_hash FROM processed_match_images
                   WHERE guild_id=? AND perceptual_hash IS NOT NULL""",
                (message.guild.id,),
            )
        ]

        def visually_same(first: str, second: str) -> bool:
            if len(first) != len(second):
                return False
            distance = sum(
                (int(a, 16) ^ int(b, 16)).bit_count()
                for a, b in zip(first, second)
            )
            # 576-bit average hash. This tolerates ordinary PNG/WebP/JPEG
            # conversion and resizing, without collapsing different scoreboards.
            return distance <= 36

        def visual_hash(payload: bytes) -> str | None:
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

        for item in images:
            try:
                payload = await item.read()
                digest = hashlib.sha256(payload).hexdigest()
                perceptual = visual_hash(payload)
            except (discord.HTTPException, OSError):
                digest = hashlib.sha256(
                    f"{item.filename}:{item.size}:{item.url}".encode()
                ).hexdigest()
                perceptual = None
            if digest in local_hashes:
                continue
            if perceptual and any(
                visually_same(perceptual, known)
                for known in (*known_visual_hashes, *local_visual_hashes)
            ):
                continue
            local_hashes.add(digest)
            if perceptual:
                local_visual_hashes.append(perceptual)
            exists = await self.bot.db.fetchone(
                "SELECT 1 FROM processed_match_images WHERE content_hash=?",
                (digest,),
            )
            if not exists:
                unique.append((item, digest, perceptual))
        return unique

    async def _post_unmatched_ticket(
        self, message: discord.Message, images: list[discord.Attachment], reason: str
    ) -> None:
        configured = await self.bot.db.get_setting(
            message.guild.id, "stat_review_channel_id"
        )
        channel_id = int(configured) if configured else DEFAULT_STAT_REVIEW_CHANNEL_ID
        channel = self.bot.get_channel(channel_id)
        if not channel:
            return
        embed = discord.Embed(
            title="⚠️ Evidence needs matchup review",
            description=(
                f"[Open original post]({message.jump_url})\n"
                f"Submitted by: {message.author.mention}\n"
                f"Reader note: `{reason[:400]}`\n\n"
                "The bot did not guess or alter any standings."
            ),
            color=discord.Color.orange(),
        )
        embed.set_image(url=images[0].url)
        await channel.send(embed=embed)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        async with self._intake_semaphore:
            await self._process_result_message(message)

    async def _process_result_message(
        self, message: discord.Message
    ) -> None:
        if (
            not message.guild
            or message.author.bot
            or message.channel.id != MATCH_RESULTS_CHANNEL_ID
        ):
            return
        images = [
            item for item in message.attachments
            if (item.content_type or "").casefold().startswith("image/")
        ][:4]
        if not images:
            return
        unique_images = await self._unique_images(message, images)
        if not unique_images:
            return
        images = [item for item, _, _ in unique_images]
        if await self.bot.db.fetchone(
            "SELECT 1 FROM stat_scan_batches WHERE source_message_id=?",
            (message.id,),
        ):
            return
        match, match_confidence, reason = await self._identify_message_match(
            message, images
        )
        if not match:
            await self._post_unmatched_ticket(message, images, reason)
            return
            await message.reply(
                "⚠️ I could not safely match these images to the schedule. "
                "Please repost them with `Match NUMBER` in the message, for example "
                "`Match 3`.",
                mention_author=False,
            )
            return
        batch_id, players, resolved, stat_confidence, _ = (
            await self._ingest_message_stats(message, match, images)
        )
        for item, digest, perceptual in unique_images:
            await self.bot.db.execute(
                """INSERT OR IGNORE INTO processed_match_images(
                   content_hash,guild_id,channel_id,message_id,attachment_url,
                   match_id,batch_id,processed_at,perceptual_hash)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    digest, message.guild.id, message.channel.id, message.id,
                    item.url, match["id"], batch_id, utc_now(), perceptual,
                ),
            )
        result_text = "result queued for manual comparison"
        live = self.bot.get_cog("LiveCenterCog")
        if live:
            submission_id, first, second, result_confidence = (
                await live.ingest_result_images(
                    match, message.author.id,
                    [item.url for item in images], message.id,
                    self._message_context.get(message.id, message.content or ""),
                )
            )
            score = (
                f"{first}–{second}"
                if first is not None and second is not None
                else "needs staff correction"
            )
            result_text = (
                f"result submission `{submission_id}`: **{score}** "
                f"({result_confidence:.0%})"
            )
        return
        await message.reply(
            f"✅ Connected to **Match {match['id']} — "
            f"{match['team1_name']} vs {match['team2_name']}**\n"
            f"📊 Stat batch `{batch_id}`: **{players}** players, "
            f"**{resolved}** linked ({stat_confidence:.0%})\n"
            f"🧾 {result_text}\n"
            "Staff approval is required before standings or career totals change.",
            mention_author=False,
        )

    @tasks.loop(count=1)
    async def backfill_results_channel(self) -> None:
        channel = self.bot.get_channel(MATCH_RESULTS_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(MATCH_RESULTS_CHANNEL_ID)
            except Exception:
                return
        failed = await self.bot.db.fetchall(
            """SELECT b.id,b.source_message_id FROM stat_scan_batches b
               WHERE b.status='pending' AND b.source_message_id IS NOT NULL
               AND NOT EXISTS (
                   SELECT 1 FROM stat_scan_rows r WHERE r.batch_id=b.id
               )"""
        )
        for row in failed:
            await self.bot.db.execute(
                "DELETE FROM processed_match_images WHERE batch_id=?", (row["id"],)
            )
            await self.bot.db.execute(
                """DELETE FROM scoreboard_submissions
                   WHERE source_message_id=? AND status='pending'""",
                (row["source_message_id"],),
            )
            await self.bot.db.execute(
                "DELETE FROM stat_scan_batches WHERE id=?", (row["id"],)
            )
        async for message in channel.history(limit=None, oldest_first=True):
            await self.on_message(message)
            await asyncio.sleep(1)
        guild_id = channel.guild.id
        await self.bot.db.set_setting(
            guild_id, "screenshot_backfill_complete", utc_now()
        )

    @backfill_results_channel.before_loop
    async def before_backfill_results_channel(self) -> None:
        await self.bot.wait_until_ready()

    @scan.command(name="submit", description="Extract a full player-stat batch from up to four screenshots.")
    async def submit(self, interaction: discord.Interaction, match_id: int, screenshot1: discord.Attachment,
                     screenshot2: discord.Attachment | None = None,
                     screenshot3: discord.Attachment | None = None,
                     screenshot4: discord.Attachment | None = None):
        if not await require_match_participant(interaction, match_id):
            return
        match = await self._match(match_id)
        images = [item for item in (screenshot1, screenshot2, screenshot3, screenshot4) if item]
        if not match:
            await interaction.response.send_message("Match is invalid.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        problems = [
            problem for item in images
            if (problem := self.attachment_problem(item))
        ]
        if problems:
            warning = "\n".join(f"• {problem}" for problem in problems)
            batch_id = await self.bot.db.execute(
                """INSERT INTO stat_scan_batches(
                   guild_id,tournament_id,match_id,submitted_by,image_urls,status,
                   raw_result,extraction_confidence,created_at)
                   VALUES(?,?,?,?,?,'pending',?,0,?)""",
                (
                    interaction.guild_id, match["tournament_id"], match_id,
                    interaction.user.id,
                    json.dumps([item.url for item in images]),
                    json.dumps({"render_validation_failed": problems}),
                    utc_now(),
                ),
            )
            ticket = await self.post_batch_ticket(batch_id, warning=warning)
            await interaction.followup.send(
                f"⚠️ Batch `{batch_id}` could not be rendered safely and was "
                f"quarantined for staff review."
                f"{f' Ticket: {ticket}' if ticket else ''}",
                ephemeral=True,
            )
            return
        try:
            players, confidence, raw = await self._extract(match, [item.url for item in images])
        except Exception as exc:
            warning = f"{type(exc).__name__}: {exc}"
            batch_id = await self.bot.db.execute(
                """INSERT INTO stat_scan_batches(
                   guild_id,tournament_id,match_id,submitted_by,image_urls,status,
                   raw_result,extraction_confidence,created_at)
                   VALUES(?,?,?,?,?,'pending',?,0,?)""",
                (
                    interaction.guild_id, match["tournament_id"], match_id,
                    interaction.user.id,
                    json.dumps([item.url for item in images]),
                    json.dumps({"extraction_failed": warning}),
                    utc_now(),
                ),
            )
            ticket = await self.post_batch_ticket(batch_id, warning=warning)
            await interaction.followup.send(
                f"⚠️ Extraction failed, so batch `{batch_id}` was quarantined "
                f"for staff review.{f' Ticket: {ticket}' if ticket else ''}",
                ephemeral=True,
            )
            return
        batch_id = await self.bot.db.execute(
            """INSERT INTO stat_scan_batches(guild_id,tournament_id,match_id,submitted_by,image_urls,
               status,raw_result,extraction_confidence,created_at) VALUES(?,?,?,?,?,'pending',?,?,?)""",
            (interaction.guild_id, match["tournament_id"], match_id, interaction.user.id,
             json.dumps([item.url for item in images]), raw[:12000], confidence, utc_now()),
        )
        candidates = await self._candidates(match)
        resolved = 0
        for number, player in enumerate(players, 1):
            candidate, name_score = self._resolve(player["name"], player["team"], match, candidates)
            if candidate:
                resolved += 1
            await self.bot.db.execute(
                """INSERT INTO stat_scan_rows(batch_id,row_number,detected_name,user_id,team_id,goals,assists,
                   interceptions,saves,mvps,confidence,resolution) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (batch_id, number, player["name"], candidate["user_id"] if candidate else None,
                 candidate["team_id"] if candidate else None, player["goals"], player["assists"],
                 player["interceptions"], player["saves"], player["mvps"],
                 min(player["confidence"], name_score) if candidate else player["confidence"],
                 "auto" if candidate else "unresolved"),
            )
        ticket = await self.post_batch_ticket(batch_id)
        await interaction.followup.send(
            f"Batch `{batch_id}` extracted **{len(players)}** players; **{resolved}** names auto-linked. "
            f"Run `/stat-scan review batch_id:{batch_id}`. Staff approval is required."
            f"{f' Ticket: {ticket}' if ticket else ''}",
            ephemeral=True,
        )

    @scan.command(name="review", description="Review extracted rows and name resolution for a stat batch.")
    async def review(self, interaction: discord.Interaction, batch_id: int):
        batch = await self.bot.db.fetchone(
            "SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=?", (batch_id, interaction.guild_id))
        if not batch:
            await interaction.response.send_message("Batch not found.", ephemeral=True)
            return
        rows = await self.bot.db.fetchall(
            "SELECT * FROM stat_scan_rows WHERE batch_id=? ORDER BY row_number", (batch_id,))
        lines = []
        for row in rows:
            owner = f"<@{row['user_id']}>" if row["user_id"] else "⚠️ unresolved"
            lines.append(f"`{row['row_number']:02}` **{row['detected_name']}** → {owner} | "
                         f"G{row['goals']} A{row['assists']} I{row['interceptions']} "
                         f"S{row['saves']} M{row['mvps']} · {row['confidence']:.0%}")
        embed = discord.Embed(title=f"Screenshot Stat Batch {batch_id} · {batch['status'].upper()}",
                              description="\n".join(lines)[:4000], color=discord.Color.gold())
        embed.set_footer(text="Resolve warnings with /stat-scan assign, then approve once.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @scan.command(name="assign", description="Assign an unresolved extracted row to the correct Discord member.")
    async def assign(self, interaction: discord.Interaction, batch_id: int, row_number: int,
                     member: discord.Member):
        if not await require_staff(interaction):
            return
        batch = await self.bot.db.fetchone(
            "SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=? AND status='pending'",
            (batch_id, interaction.guild_id))
        roster = await self.bot.db.fetchone(
            "SELECT team_id FROM roster_members WHERE tournament_id=? AND user_id=?",
            (batch["tournament_id"], member.id)) if batch else None
        if not batch or not roster:
            await interaction.response.send_message("Pending batch or rostered player not found.", ephemeral=True)
            return
        await self.bot.db.execute(
            "UPDATE stat_scan_rows SET user_id=?,team_id=?,resolution='staff',confidence=1 WHERE batch_id=? AND row_number=?",
            (member.id, roster["team_id"], batch_id, row_number))
        await interaction.response.send_message("Extracted row assigned.", ephemeral=True)

    async def _weights(self, guild_id: int, tournament_id: int):
        row = await self.bot.db.fetchone(
            "SELECT * FROM stat_scoring_keys WHERE guild_id=? AND tournament_id=?", (guild_id, tournament_id))
        return dict(row) if row else {"goals_weight": 3, "assists_weight": 2, "interceptions_weight": 1,
                                     "saves_weight": 1, "wins_weight": 2, "mvps_weight": 2}

    async def _batch_warnings(self, batch, rows: list) -> list[str]:
        match = await self._match(batch["match_id"])
        if not match:
            return ["Match no longer exists"]
        roster = await self.bot.db.fetchall(
            """SELECT user_id,display_name FROM roster_members WHERE tournament_id=?
               AND team_id IN (?,?) AND is_sub=0 AND user_id IS NOT NULL""",
            (batch["tournament_id"], match["team1_id"], match["team2_id"]),
        )
        expected = {row["user_id"]: row["display_name"] for row in roster}
        seen = {row["user_id"] for row in rows if row["user_id"]}
        warnings = []
        # A resolved Discord user must still match that user's known Rematch
        # identity. This prevents a visually valid row from being credited to
        # the wrong person when staff selects a nearby roster member.
        identity_rows = await self.bot.db.fetchall(
            """SELECT r.user_id,r.display_name,p.rematch_name
               FROM roster_members r
               LEFT JOIN player_profiles p
                 ON p.guild_id=? AND p.user_id=r.user_id
               WHERE r.tournament_id=? AND r.user_id IS NOT NULL""",
            (batch["guild_id"], batch["tournament_id"]),
        )
        alias_rows = await self.bot.db.fetchall(
            "SELECT user_id,alias FROM player_aliases WHERE guild_id=?",
            (batch["guild_id"],),
        )
        known_names: dict[int, set[str]] = {}
        for identity in identity_rows:
            values = known_names.setdefault(int(identity["user_id"]), set())
            values.add(normalized(identity["display_name"]))
            if identity["rematch_name"]:
                values.add(normalized(identity["rematch_name"]))
        for alias in alias_rows:
            known_names.setdefault(int(alias["user_id"]), set()).add(
                normalized(alias["alias"])
            )
        identity_mismatches = [
            f"{row['row_number']} ({row['detected_name']})"
            for row in rows
            if row["user_id"]
            and normalized(row["detected_name"])
            not in known_names.get(int(row["user_id"]), set())
        ]
        if identity_mismatches:
            warnings.append(
                "Screenshot names do not match the paired Discord players: "
                + ", ".join(identity_mismatches)
            )
        if batch["extraction_confidence"] < 0.80:
            warnings.append(
                f"Low overall extraction confidence: "
                f"{batch['extraction_confidence']:.0%}"
            )
        low_confidence = [
            str(row["row_number"]) for row in rows if row["confidence"] < 0.75
        ]
        if low_confidence:
            warnings.append(
                "Low-confidence rows: " + ", ".join(low_confidence)
            )
        unresolved = [str(row["row_number"]) for row in rows if not row["user_id"] or not row["team_id"]]
        if unresolved:
            warnings.append("Unresolved rows: " + ", ".join(unresolved))
        missing = [name for user_id, name in expected.items() if user_id not in seen]
        if missing:
            warnings.append("Missing starters: " + ", ".join(missing))
        outsiders = [row["detected_name"] for row in rows if row["user_id"] and row["user_id"] not in expected]
        if outsiders:
            warnings.append("Players outside the two starting rosters: " + ", ".join(outsiders))
        low = [str(row["row_number"]) for row in rows if row["confidence"] < .70]
        if low:
            warnings.append("Low-confidence rows requiring visual review: " + ", ".join(low))
        unusual = [str(row["row_number"]) for row in rows if max(row["goals"], row["assists"], row["interceptions"], row["saves"], row["mvps"]) > 99]
        if unusual:
            warnings.append("Unusually high values: " + ", ".join(unusual))
        return warnings

    @scan.command(name="queue", description="Show pending, approved, and rejected screenshot batches for an event.")
    async def queue(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """SELECT b.id,b.match_id,b.status,b.extraction_confidence,COUNT(r.id) row_count,
               SUM(CASE WHEN r.user_id IS NULL THEN 1 ELSE 0 END) unresolved
               FROM stat_scan_batches b LEFT JOIN stat_scan_rows r ON r.batch_id=b.id
               WHERE b.guild_id=? AND b.tournament_id=? GROUP BY b.id ORDER BY b.match_id,b.id""",
            (interaction.guild_id, tournament_id),
        )
        icons = {"pending": "🟡", "approved": "🟢", "rejected": "🔴"}
        lines = [f"{icons.get(row['status'],'⚪')} Batch `{row['id']}` • Match `{row['match_id']}` • "
                 f"{row['row_count']} rows • {row['unresolved'] or 0} unresolved • {row['extraction_confidence']:.0%}"
                 for row in rows]
        await interaction.response.send_message(
            embed=discord.Embed(title="📸 Screenshot Processing Queue", description="\n".join(lines)[:4000] or "No batches.", color=discord.Color.gold()),
            ephemeral=True,
        )

    @scan.command(name="validate", description="Run safety checks on a screenshot batch before approval.")
    async def validate(self, interaction: discord.Interaction, batch_id: int):
        batch = await self.bot.db.fetchone("SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=?", (batch_id, interaction.guild_id))
        rows = await self.bot.db.fetchall("SELECT * FROM stat_scan_rows WHERE batch_id=? ORDER BY row_number", (batch_id,)) if batch else []
        if not batch:
            await interaction.response.send_message("Batch not found.", ephemeral=True); return
        warnings = await self._batch_warnings(batch, rows)
        text = "✅ **Ready for staff approval.**" if not warnings else "\n".join(f"⚠️ {warning}" for warning in warnings)
        await interaction.response.send_message(embed=discord.Embed(title=f"Batch {batch_id} Validation", description=text[:4000], color=discord.Color.green() if not warnings else discord.Color.orange()), ephemeral=True)

    @scan.command(name="event-audit", description="Confirm every completed match has one approved stat batch.")
    async def event_audit(self, interaction: discord.Interaction, tournament_id: int):
        matches = await self.bot.db.fetchall(
            """SELECT m.id,m.status,a.name a_name,b.name b_name FROM matches m JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id WHERE m.tournament_id=? ORDER BY m.id""", (tournament_id,))
        lines=[]; ready=True
        for match in matches:
            approved=(await self.bot.db.fetchone("SELECT COUNT(*) n FROM stat_scan_batches WHERE match_id=? AND status='approved'",(match["id"],)))["n"]
            pending=(await self.bot.db.fetchone("SELECT COUNT(*) n FROM stat_scan_batches WHERE match_id=? AND status='pending'",(match["id"],)))["n"]
            ok=match["status"]=="completed" and approved>=1
            ready &= ok
            lines.append(f"{'✅' if ok else '❌'} Match `{match['id']}` • {match['a_name']} vs {match['b_name']} • score `{match['status']}` • stats `{approved} approved/{pending} pending`")
        title="Event Stats Complete" if ready else "Event Stats Need Attention"
        await interaction.response.send_message(embed=discord.Embed(title=f"{'✅' if ready else '⚠️'} {title}",description="\n".join(lines)[:4000],color=discord.Color.green() if ready else discord.Color.orange()),ephemeral=True)

    @scan.command(name="export", description="Export approved event totals as a CSV safety copy.")
    async def export(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction): return
        rows=await self.bot.db.fetchall("SELECT * FROM player_event_stats WHERE tournament_id=? ORDER BY performance_points DESC",(tournament_id,))
        output=io.StringIO(newline="")
        writer=csv.writer(output); writer.writerow(["discord_user_id","display_name","team_id","goals","assists","interceptions","saves","wins","mvps","performance_points"])
        for row in rows:
            writer.writerow([row["user_id"],row["display_name"],row["team_id"],row["goals"],row["assists"],row["interceptions"],row["saves"],row["wins"],row["mvps"],row["performance_points"]])
        data=io.BytesIO(output.getvalue().encode("utf-8-sig"))
        await interaction.response.send_message("Approved event-stat safety export:",file=discord.File(data,filename=f"globo-event-{tournament_id}-stats.csv"),ephemeral=True)

    async def _rebuild_event_totals(self, guild_id: int, tournament_id: int, actor_id: int) -> None:
        weights = await self._weights(guild_id, tournament_id)
        rows = await self.bot.db.fetchall(
            """SELECT c.user_id,c.team_id,r.display_name,SUM(c.goals) goals,SUM(c.assists) assists,
               SUM(c.interceptions) interceptions,SUM(c.saves) saves,SUM(c.win) wins,SUM(c.mvps) mvps
               FROM career_match_stats c JOIN matches m ON m.id=c.match_id
               JOIN roster_members r ON r.tournament_id=m.tournament_id AND r.user_id=c.user_id
               WHERE m.tournament_id=? GROUP BY c.user_id,c.team_id,r.display_name""", (tournament_id,))
        for row in rows:
            total = (row["goals"] * weights["goals_weight"] + row["assists"] * weights["assists_weight"] +
                     row["interceptions"] * weights["interceptions_weight"] + row["saves"] * weights["saves_weight"] +
                     row["wins"] * weights["wins_weight"] + row["mvps"] * weights["mvps_weight"])
            await self.bot.db.execute(
                """INSERT INTO player_event_stats(tournament_id,team_id,user_id,display_name,goals,assists,
                   interceptions,saves,wins,mvps,performance_points,updated_by,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tournament_id,display_name) DO UPDATE SET team_id=excluded.team_id,user_id=excluded.user_id,
                   goals=excluded.goals,assists=excluded.assists,interceptions=excluded.interceptions,saves=excluded.saves,
                   wins=excluded.wins,mvps=excluded.mvps,performance_points=excluded.performance_points,
                   updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
                (tournament_id, row["team_id"], row["user_id"], row["display_name"], row["goals"], row["assists"],
                 row["interceptions"], row["saves"], row["wins"], row["mvps"], total, actor_id, utc_now()))

    async def validate_batch_for_approval(
        self,
        batch_id: int,
        guild_id: int,
        allow_warnings: bool = False,
        result_will_be_approved: bool = False,
    ) -> tuple[bool, str, object | None, object | None, list]:
        batch = await self.bot.db.fetchone(
            """SELECT * FROM stat_scan_batches
               WHERE id=? AND guild_id=? AND status='pending'""",
            (batch_id, guild_id),
        )
        match = await self._match(batch["match_id"]) if batch else None
        rows = (
            await self.bot.db.fetchall(
                "SELECT * FROM stat_scan_rows WHERE batch_id=? ORDER BY row_number",
                (batch_id,),
            )
            if batch
            else []
        )
        if (
            not batch
            or not match
            or (
                match["status"] != "completed"
                and not result_will_be_approved
            )
        ):
            return (
                False,
                "The match result must be approved before its player stats.",
                batch,
                match,
                rows,
            )
        if not rows:
            return False, "The scan contains no player rows.", batch, match, rows
        if any(not row["user_id"] or not row["team_id"] for row in rows):
            return (
                False,
                "Every screenshot player must be paired first.",
                batch,
                match,
                rows,
            )
        warnings = await self._batch_warnings(batch, rows)
        if warnings and not allow_warnings:
            return (
                False,
                "Validation warnings require individual staff review.",
                batch,
                match,
                rows,
            )
        return True, "Ready.", batch, match, rows

    async def approve_batch_data(
        self,
        batch_id: int,
        guild_id: int,
        actor_id: int,
        note: str = "",
        force: bool = False,
    ) -> tuple[bool, str, int | None]:
        ready, reason, batch, match, rows = await self.validate_batch_for_approval(
            batch_id, guild_id, allow_warnings=force
        )
        if not ready or not batch or not match:
            return False, reason, batch["tournament_id"] if batch else None
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    won = int(
                        (
                            row["team_id"] == match["team1_id"]
                            and match["team1_score"] > match["team2_score"]
                        )
                        or (
                            row["team_id"] == match["team2_id"]
                            and match["team2_score"] > match["team1_score"]
                        )
                    )
                    await db.execute(
                        """INSERT INTO career_match_stats(
                           match_id,guild_id,user_id,team_id,goals,assists,
                           interceptions,saves,mvps,win,approved_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(match_id,user_id) DO UPDATE SET
                           team_id=excluded.team_id,
                           goals=career_match_stats.goals+excluded.goals,
                           assists=career_match_stats.assists+excluded.assists,
                           interceptions=career_match_stats.interceptions+
                               excluded.interceptions,
                           saves=career_match_stats.saves+excluded.saves,
                           mvps=career_match_stats.mvps+excluded.mvps,
                           win=MAX(career_match_stats.win,excluded.win),
                           approved_at=excluded.approved_at""",
                        (
                            match["id"], guild_id, row["user_id"],
                            row["team_id"], row["goals"], row["assists"],
                            row["interceptions"], row["saves"], row["mvps"],
                            won, utc_now(),
                        ),
                    )
                await db.execute(
                    """UPDATE stat_scan_batches SET status='approved',
                       reviewed_by=?,review_note=?,reviewed_at=?
                       WHERE id=? AND status='pending'""",
                    (actor_id, note[:500], utc_now(), batch_id),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        await self._rebuild_event_totals(
            guild_id, batch["tournament_id"], actor_id
        )
        await self.bot.db.audit(
            guild_id,
            actor_id,
            "stat_scan.approved",
            f"batch={batch_id}; match={match['id']}; rows={len(rows)}",
        )
        return (
            True,
            f"Approved {len(rows)} player rows from batch {batch_id}.",
            batch["tournament_id"],
        )

    @scan.command(name="approve", description="Approve one complete screenshot batch and update all player totals.")
    @serialized("_approval_lock")
    async def approve(self, interaction: discord.Interaction, batch_id: int, note: str = "", force: bool = False):
        if not await require_staff(interaction):
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)

        async def reply(message: str) -> None:
            await interaction.followup.send(message, ephemeral=True)

        if force and not note.strip():
            await reply("A staff explanation is required for force approval.")
            return
        success, message, tournament_id = await self.approve_batch_data(
            batch_id,
            interaction.guild_id,
            interaction.user.id,
            note,
            force,
        )
        if not success:
            await reply(message)
            return
        automation = self.bot.get_cog("AutomationCog")
        if automation and tournament_id:
            await automation.refresh_tournament_checklist(tournament_id)
        await reply(
            f"{message} Career totals, event totals, and scoring points were rebuilt."
        )

    @scan.command(name="reject", description="Reject an extracted screenshot-stat batch without changing totals.")
    async def reject(self, interaction: discord.Interaction, batch_id: int, note: str = ""):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """UPDATE stat_scan_batches SET status='rejected',reviewed_by=?,review_note=?,reviewed_at=?
               WHERE id=? AND guild_id=? AND status='pending'""",
            (interaction.user.id, note[:500], utc_now(), batch_id, interaction.guild_id))
        batch = await self.bot.db.fetchone(
            "SELECT tournament_id FROM stat_scan_batches WHERE id=?", (batch_id,)
        )
        automation = self.bot.get_cog("AutomationCog")
        if automation and batch:
            await automation.refresh_tournament_checklist(batch["tournament_id"])
        await interaction.response.send_message("Stat batch rejected; no player totals were changed.", ephemeral=True)

    @key.command(name="show", description="Show the scoring weights used for screenshot-derived event totals.")
    async def show_key(self, interaction: discord.Interaction, tournament_id: int):
        weight = await self._weights(interaction.guild_id, tournament_id)
        await interaction.response.send_message(
            f"Goals `{weight['goals_weight']}` · Assists `{weight['assists_weight']}` · "
            f"Interceptions `{weight['interceptions_weight']}` · Saves `{weight['saves_weight']}` · "
            f"Wins `{weight['wins_weight']}` · MVPs `{weight['mvps_weight']}`")

    @key.command(name="set", description="Set event scoring weights and recalculate approved player totals.")
    async def set_key(self, interaction: discord.Interaction, tournament_id: int,
                      goals: app_commands.Range[int, 0, 100] = 3,
                      assists: app_commands.Range[int, 0, 100] = 2,
                      interceptions: app_commands.Range[int, 0, 100] = 1,
                      saves: app_commands.Range[int, 0, 100] = 1,
                      wins: app_commands.Range[int, 0, 100] = 2,
                      mvps: app_commands.Range[int, 0, 100] = 2):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """INSERT INTO stat_scoring_keys(guild_id,tournament_id,goals_weight,assists_weight,
               interceptions_weight,saves_weight,wins_weight,mvps_weight,updated_by,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(guild_id,tournament_id) DO UPDATE SET
               goals_weight=excluded.goals_weight,assists_weight=excluded.assists_weight,
               interceptions_weight=excluded.interceptions_weight,saves_weight=excluded.saves_weight,
               wins_weight=excluded.wins_weight,mvps_weight=excluded.mvps_weight,
               updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
            (interaction.guild_id, tournament_id, goals, assists, interceptions, saves, wins, mvps,
             interaction.user.id, utc_now()))
        await self._rebuild_event_totals(interaction.guild_id, tournament_id, interaction.user.id)
        await interaction.response.send_message("Scoring key saved and approved event totals recalculated.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(StatScannerCog(bot))
