from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from difflib import SequenceMatcher
import csv
import hashlib
import io
import json
import logging
import re

import discord
from PIL import Image
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_match_participant, require_staff, serialized
from config import settings
from database import utc_now
from evidence_safety import EvidenceSafety
from server_architecture import channel_id

DEFAULT_STAT_REVIEW_CHANNEL_ID = channel_id("commissioner_review")
MATCH_RESULTS_CHANNEL_ID = channel_id("submit_results")
SUPPORTED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
SUPPORTED_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MAX_SCREENSHOT_BYTES = 20 * 1024 * 1024
LOGGER = logging.getLogger(__name__)


def normalized(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def is_image_attachment(attachment: discord.Attachment) -> bool:
    """Recognize Discord images even when the CDN omits MIME metadata."""
    content_type = (attachment.content_type or "").casefold().split(";", 1)[0]
    if content_type:
        if content_type in SUPPORTED_IMAGE_TYPES:
            return True
        # Discord sometimes serves uploads as generic binary data. Only those
        # should fall back to the filename; a known unsupported image format
        # (for example HEIC) must remain quarantined for staff conversion.
        if content_type != "application/octet-stream":
            return False
    return (attachment.filename or "").casefold().endswith(
        SUPPORTED_IMAGE_SUFFIXES
    )


def individual_game_number(context: str) -> int | None:
    """Return one game number only when the caption identifies exactly one."""
    matches = re.findall(
        r"\b(?:individual\s+|missing\s+)?game\s*#?\s*(\d{1,2})\b",
        context,
        re.I,
    )
    numbers = {int(value) for value in matches}
    if len(numbers) != 1:
        return None
    number = numbers.pop()
    return number if 1 <= number <= 9 else None


def json_object(text: str) -> dict:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    return json.loads(text)


READER_TEST_FIELDS = ("goals", "assists", "interceptions", "saves", "mvps")


def validate_reader_rehearsal(data: dict) -> tuple[dict[str, list[dict]], list[str]]:
    """Validate a non-mutating 5v5 reader result against visible invariants."""
    teams: dict[str, list[dict]] = {}
    problems: list[str] = []
    all_names: set[str] = set()
    for side in ("home", "away"):
        section = data.get(side)
        if not isinstance(section, dict):
            problems.append(f"{side.title()} team was not returned.")
            teams[side] = []
            continue
        raw_players = section.get("players")
        if not isinstance(raw_players, list):
            problems.append(f"{side.title()} player rows were not returned.")
            teams[side] = []
            continue
        clean: list[dict] = []
        for number, item in enumerate(raw_players, 1):
            if not isinstance(item, dict):
                problems.append(f"{side.title()} row {number} is invalid.")
                continue
            name = str(item.get("name", "")).strip()
            key = normalized(name)
            if not name:
                problems.append(f"{side.title()} row {number} has no player name.")
                continue
            if key in all_names:
                problems.append(f"Duplicate player row: {name}.")
                continue
            try:
                values = {
                    field: int(item[field])
                    for field in READER_TEST_FIELDS
                }
                confidence = min(
                    1.0,
                    max(0.0, float(item.get("confidence", 0) or 0)),
                )
            except (KeyError, TypeError, ValueError):
                problems.append(f"{name} has an unreadable or missing stat.")
                continue
            if any(value < 0 or value > 99 for value in values.values()):
                problems.append(f"{name} has an implausible stat value.")
                continue
            if values["mvps"] not in (0, 1):
                problems.append(f"{name} has an invalid MVP value.")
                continue
            all_names.add(key)
            clean.append({"name": name[:100], **values, "confidence": confidence})
        teams[side] = clean
        if len(clean) != 5:
            problems.append(
                f"{side.title()} contains {len(clean)}/5 safe player rows."
            )
        raw_score = section.get("score")
        goal_total = sum(player["goals"] for player in clean)
        if raw_score in (None, "", "unknown", "unreadable"):
            problems.append(
                f"{side.title()} top scoreboard was not confidently read. "
                f"Extracted player goals total {goal_total}."
            )
        else:
            try:
                visible_score = int(raw_score)
            except (TypeError, ValueError):
                problems.append(
                    f"{side.title()} score `{raw_score}` is unreadable. "
                    f"Extracted player goals total {goal_total}."
                )
            else:
                if visible_score < goal_total:
                    problems.append(
                        f"{side.title()} player goals total {goal_total}, "
                        f"but the visible scoreboard shows {visible_score}; "
                        "this does not reconcile. This is likely a reader "
                        "error and needs staff review."
                    )
                elif visible_score > goal_total:
                    problems.append(
                        f"{side.title()} visible scoreboard shows {visible_score}, "
                        f"but extracted player goals total {goal_total}; "
                        "this does not reconcile. Possible own goal or missing "
                        "scorer; staff review is required."
                    )
    if sum(player["mvps"] for rows in teams.values() for player in rows) != 1:
        problems.append("The screenshot must contain exactly one visible MVP.")
    confidence = min(
        (
            player["confidence"]
            for rows in teams.values()
            for player in rows
        ),
        default=0.0,
    )
    if confidence < 0.90:
        problems.append(
            f"Lowest player confidence is {confidence:.0%}; 90% is required."
        )
    return teams, problems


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


class AutomaticLadderOutcomeButton(discord.ui.Button):
    def __init__(
        self,
        cog: "StatScannerCog",
        source: discord.Message,
        challenge_id: int,
        score: str,
        label: str,
        style: discord.ButtonStyle,
    ):
        score_key = score.replace("-", "_")
        super().__init__(
            label=label,
            style=style,
            custom_id=(
                f"globo:evidence-route:{source.id}:"
                f"{challenge_id}:{score_key}"
            ),
        )
        self.cog = cog
        self.source = source
        self.challenge_id = challenge_id
        self.score = score

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.source.author.id:
            if not await require_staff(interaction):
                return
        await interaction.response.defer(ephemeral=True)
        accepted = False
        try:
            await self.cog._process_challenge_evidence(
                self.source, self.challenge_id, self.score
            )
            accepted = bool(
                await self.cog.bot.db.fetchone(
                    """SELECT 1 FROM ladder_evidence_packages
                       WHERE source_message_id=? LIMIT 1""",
                    (self.source.id,),
                )
            )
            await interaction.followup.send(
                (
                    "Evidence was safely routed to staff review."
                    if accepted
                    else "The evidence was not accepted. Read the channel response "
                    "and correct the submission."
                ),
                ephemeral=True,
            )
            if accepted:
                await self.cog._resolve_route_prompt(self.source.id)
            if accepted and interaction.message:
                await interaction.message.delete()
        finally:
            if accepted:
                self.view.stop()


class AutomaticTournamentRouteButton(discord.ui.Button):
    def __init__(self, cog: "StatScannerCog", source: discord.Message):
        super().__init__(
            label="Tournament Match",
            emoji="🏟️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"globo:evidence-route:{source.id}:tournament",
        )
        self.cog = cog
        self.source = source

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.source.author.id:
            if not await require_staff(interaction):
                return
        await interaction.response.defer(ephemeral=True)
        accepted = False
        try:
            await self.cog._process_result_message(
                self.source, force_tournament=True
            )
            accepted = bool(
                await self.cog.bot.db.fetchone(
                    """SELECT 1 FROM competition_evidence
                       WHERE source_message_id=?
                         AND competition_type!='ladder'
                       LIMIT 1""",
                    (self.source.id,),
                )
            )
            await interaction.followup.send(
                (
                    "Evidence was safely routed to tournament processing."
                    if accepted
                    else "The evidence was not accepted. Read the channel response "
                    "and correct the submission."
                ),
                ephemeral=True,
            )
            if accepted:
                await self.cog._resolve_route_prompt(self.source.id)
            if accepted and interaction.message:
                await interaction.message.delete()
        finally:
            if accepted:
                self.view.stop()


class AutomaticEvidenceRouteView(discord.ui.View):
    def __init__(
        self,
        cog: "StatScannerCog",
        source: discord.Message,
        challenge_id: int,
        *,
        tournament_possible: bool,
    ):
        super().__init__(timeout=None)
        self.cog = cog
        self.source = source
        games = len(
            [
                item
                for item in source.attachments
                if is_image_attachment(item)
            ]
        )
        choices = cog.automatic_ladder_outcomes(games)
        for index, (label, score) in enumerate(choices):
            self.add_item(
                AutomaticLadderOutcomeButton(
                    cog,
                    source,
                    challenge_id,
                    score,
                    label,
                    (
                        discord.ButtonStyle.success
                        if index == 0
                        else discord.ButtonStyle.primary
                    ),
                )
            )
        if tournament_possible:
            self.add_item(AutomaticTournamentRouteButton(cog, source))

class StatScannerCog(commands.Cog):
    scan = app_commands.Group(name="stat-scan", description="Extract and approve player stats from screenshots.")
    key = app_commands.Group(name="stat-key", description="Configure performance-point scoring weights.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.evidence = EvidenceSafety(bot.db)
        self._approval_lock = asyncio.Lock()
        self._intake_lock = asyncio.Lock()
        self._intake_semaphore = asyncio.Semaphore(3)
        self._message_context: dict[int, str] = {}
        self._near_duplicate_attachments: dict[int, set[int]] = {}
        self._pending_intake_choices: set[int] = set()
        if hasattr(bot, "wait_until_ready"):
            self.backfill_results_channel.start()
            self.evidence_queue_watchdog.start()

    @staticmethod
    def automatic_ladder_outcomes(
        screenshot_count: int,
    ) -> tuple[tuple[str, str], ...]:
        """Return the only valid BO3 winner choices for an evidence package."""
        if screenshot_count == 2:
            return (
                ("Challenger won 2-0", "2-0"),
                ("Defender won 2-0", "0-2"),
            )
        if screenshot_count == 3:
            return (
                ("Challenger won 2-1", "2-1"),
                ("Defender won 2-1", "1-2"),
            )
        return ()

    def cog_unload(self) -> None:
        self.backfill_results_channel.cancel()
        self.evidence_queue_watchdog.cancel()

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            """SELECT id FROM stat_scan_batches
               WHERE status IN ('pending','reversed')"""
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
               WHERE status IN ('pending','reversed') AND EXISTS (
                   SELECT 1 FROM stat_scan_rows r
                   WHERE r.batch_id=stat_scan_batches.id
               )"""
        )
        for match in matches:
            self.bot.add_view(MatchStatReviewView(self, match["match_id"]))
        prompts = await self.bot.db.fetchall(
            """SELECT * FROM evidence_route_prompts
               WHERE status='pending' ORDER BY created_at"""
        )
        for prompt in prompts:
            source_channel = self.bot.get_channel(
                int(prompt["source_channel_id"])
            )
            if source_channel is None:
                try:
                    source_channel = await self.bot.fetch_channel(
                        int(prompt["source_channel_id"])
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    source_channel = None
            try:
                source = (
                    await source_channel.fetch_message(
                        int(prompt["source_message_id"])
                    )
                    if source_channel
                    else None
                )
            except (
                AttributeError,
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                source = None
            if source is None:
                await self.bot.db.execute(
                    """UPDATE evidence_route_prompts
                       SET status='expired',updated_at=?
                       WHERE source_message_id=? AND status='pending'""",
                    (utc_now(), prompt["source_message_id"]),
                )
                prompt_channel = self.bot.get_channel(
                    int(prompt["prompt_channel_id"])
                )
                if prompt_channel is None:
                    try:
                        prompt_channel = await self.bot.fetch_channel(
                            int(prompt["prompt_channel_id"])
                        )
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        prompt_channel = None
                if prompt_channel:
                    try:
                        orphan = await prompt_channel.fetch_message(
                            int(prompt["prompt_message_id"])
                        )
                        await orphan.delete()
                    except (
                        AttributeError,
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        pass
                continue
            prompt_channel = self.bot.get_channel(
                int(prompt["prompt_channel_id"])
            )
            if prompt_channel is None:
                try:
                    prompt_channel = await self.bot.fetch_channel(
                        int(prompt["prompt_channel_id"])
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    prompt_channel = None
            try:
                prompt_message = (
                    await prompt_channel.fetch_message(
                        int(prompt["prompt_message_id"])
                    )
                    if prompt_channel
                    else None
                )
            except (
                AttributeError,
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                prompt_message = None
            already_routed = await self.bot.db.fetchone(
                """SELECT 1 FROM competition_evidence
                   WHERE source_message_id=? LIMIT 1""",
                (source.id,),
            )
            if already_routed:
                await self._resolve_route_prompt(source.id)
                if prompt_message:
                    try:
                        await prompt_message.delete()
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        pass
                continue
            if prompt_message is None:
                await self.bot.db.execute(
                    """UPDATE evidence_route_prompts
                       SET status='expired',updated_at=?
                       WHERE source_message_id=? AND status='pending'""",
                    (utc_now(), source.id),
                )
                await self._post_route_prompt(
                    source,
                    int(prompt["challenge_id"]),
                    tournament_possible=bool(
                        prompt["tournament_possible"]
                    ),
                    title="🤖 Evidence Routing Restored",
                    description=(
                        "The bot restarted before this evidence was routed. "
                        "Choose the series winner below to continue safely."
                    ),
                )
                continue
            self._pending_intake_choices.add(source.id)
            self.bot.add_view(
                AutomaticEvidenceRouteView(
                    self,
                    source,
                    int(prompt["challenge_id"]),
                    tournament_possible=bool(
                        prompt["tournament_possible"]
                    ),
                ),
                message_id=int(prompt["prompt_message_id"]),
            )

    async def _resolve_route_prompt(self, source_message_id: int) -> None:
        await self.bot.db.execute(
            """UPDATE evidence_route_prompts
               SET status='resolved',updated_at=?
               WHERE source_message_id=? AND status='pending'""",
            (utc_now(), source_message_id),
        )
        self._pending_intake_choices.discard(source_message_id)

    async def _post_route_prompt(
        self,
        source: discord.Message,
        challenge_id: int,
        *,
        tournament_possible: bool,
        title: str,
        description: str,
    ) -> None:
        existing = await self.bot.db.fetchone(
            """SELECT status FROM evidence_route_prompts
               WHERE source_message_id=?""",
            (source.id,),
        )
        if existing and existing["status"] in ("pending", "resolved"):
            if existing["status"] == "pending":
                self._pending_intake_choices.add(source.id)
            return
        self._pending_intake_choices.add(source.id)
        prompt = None
        try:
            prompt = await source.reply(
                embed=discord.Embed(
                    title=title,
                    description=description,
                    color=discord.Color.blurple(),
                ),
                view=AutomaticEvidenceRouteView(
                    self,
                    source,
                    challenge_id,
                    tournament_possible=tournament_possible,
                ),
                mention_author=False,
            )
            now = utc_now()
            await self.bot.db.execute(
                """INSERT INTO evidence_route_prompts(
                   source_message_id,guild_id,source_channel_id,
                   prompt_channel_id,prompt_message_id,challenge_id,
                   tournament_possible,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,'pending',?,?)
                   ON CONFLICT(source_message_id) DO UPDATE SET
                     prompt_channel_id=excluded.prompt_channel_id,
                     prompt_message_id=excluded.prompt_message_id,
                     challenge_id=excluded.challenge_id,
                     tournament_possible=excluded.tournament_possible,
                     status='pending',
                     updated_at=excluded.updated_at""",
                (
                    source.id,
                    source.guild.id,
                    source.channel.id,
                    prompt.channel.id,
                    prompt.id,
                    challenge_id,
                    int(tournament_possible),
                    now,
                    now,
                ),
            )
        except Exception:
            self._pending_intake_choices.discard(source.id)
            if prompt:
                try:
                    await prompt.delete()
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    pass
            raise

    async def pair_player(
        self, guild_id: int, batch_id: int, row_number: int, user_id: int
    ) -> tuple[bool, str]:
        batch = await self.bot.db.fetchone(
            """SELECT * FROM stat_scan_batches
               WHERE id=? AND guild_id=?
                 AND status IN ('pending','reversed')""",
            (batch_id, guild_id),
        )
        row = await self.bot.db.fetchone(
            "SELECT detected_name,team_id FROM stat_scan_rows "
            "WHERE batch_id=? AND row_number=?",
            (batch_id, row_number),
        )
        roster = await self.bot.db.fetchone(
            """SELECT team_id FROM roster_members
               WHERE tournament_id=? AND user_id=?""",
            (batch["tournament_id"], user_id),
        ) if batch and user_id else None
        if not batch or not row:
            return False, (
                "That batch or extracted row could not be found. "
                "Use the row number shown on the ticket."
            )
        team_id = roster["team_id"] if roster else row["team_id"]
        if not team_id:
            return False, (
                "This fill-in has no team assignment on the screenshot row. "
                "Correct the row's team before pairing the player."
            )
        valid_team = await self.bot.db.fetchone(
            "SELECT id FROM teams WHERE id=? AND tournament_id=?",
            (team_id, batch["tournament_id"]),
        )
        if not valid_team:
            return False, "The selected team does not belong to this event."
        await self.bot.db.execute(
            """UPDATE stat_scan_rows SET user_id=?,team_id=?,resolution='staff',
               confidence=1 WHERE batch_id=? AND row_number=?""",
            (user_id, team_id, batch_id, row_number),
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
        if not is_image_attachment(attachment):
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
                    label = f"⚠ï¸ {row['detected_name']}"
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
                else f"⚠ï¸ MATCH {match_id} PLAYER STATS — PAIR NAMES"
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
                else f"⚠ï¸ Match {batch['match_id']} · Batch {batch_id} — NEEDS PAIRING"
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
                owner = f"<@{row['user_id']}>" if row["user_id"] else "⚠ï¸ unresolved"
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
                "Also read the visible top scoreboard if it is present. Map that score to "
                "the official team order from this match, not just HOME/AWAY labels. "
                "If the top score is hidden or unsafe, return null for that score. "
                "Own goals can make a team's visible scoreboard total higher than its "
                "credited player goals; do not invent an individual scorer to force totals to match. "
                "Return only JSON with this shape: {\"scoreboard\":{\"team1_score\":integer|null,"
                "\"team2_score\":integer|null,\"confidence\":0..1},"
                "\"players\":[{\"name\":string,\"team\":string,"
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

    @staticmethod
    def _scoreboard_from_raw_result(raw_result: str) -> dict | None:
        if not raw_result:
            return None
        try:
            data = json_object(raw_result)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        scoreboard = data.get("scoreboard")
        if not isinstance(scoreboard, dict):
            return None

        def safe_int(value):
            if value is None or value == "":
                return None
            try:
                return int(value)
            except (TypeError, ValueError):
                return None

        team1_score = safe_int(scoreboard.get("team1_score"))
        team2_score = safe_int(scoreboard.get("team2_score"))
        if team1_score is None and team2_score is None:
            return None
        try:
            confidence = float(scoreboard.get("confidence", data.get("confidence", 0)) or 0)
        except (TypeError, ValueError):
            confidence = 0.0
        return {
            "team1_score": team1_score,
            "team2_score": team2_score,
            "confidence": min(1.0, max(0.0, confidence)),
        }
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
            near_duplicate = bool(
                perceptual
                and any(
                    visually_same(perceptual, known)
                    for known in (*known_visual_hashes, *local_visual_hashes)
                )
            )
            local_hashes.add(digest)
            if perceptual:
                local_visual_hashes.append(perceptual)
            exists = await self.bot.db.fetchone(
                "SELECT 1 FROM processed_match_images WHERE content_hash=?",
                (digest,),
            )
            if not exists:
                if near_duplicate:
                    self._near_duplicate_attachments.setdefault(
                        message.id, set()
                    ).add(item.id)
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
            title="⚠ï¸ Evidence needs matchup review",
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

    @staticmethod
    def _ladder_visual_hash(payload: bytes) -> str | None:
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

    @staticmethod
    def _visual_hash_distance(first: str, second: str) -> int:
        if len(first) != len(second):
            return 10_000
        return sum(
            (int(a, 16) ^ int(b, 16)).bit_count()
            for a, b in zip(first, second)
        )

    async def _process_challenge_evidence(
        self,
        message: discord.Message,
        challenge_id: int,
        remainder: str,
    ) -> None:
        """Route an anchored Challenge submission away from tournament intake."""
        attachments = list(message.attachments)
        images = [
            item
            for item in attachments
            if is_image_attachment(item)
        ]
        if len(images) != len(attachments) or not images or len(images) > 3:
            await message.reply(
                "⚠ï¸ Ladder evidence accepts **1–3 image files only**. "
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return
        score_match = re.search(
            r"\b(?:score\s*:?\s*)?([012])\s*[-–]\s*([012])\b",
            remainder,
            re.I,
        )
        if not score_match:
            await message.reply(
                f"⚠ï¸ Add the Challenger–Defender series score, for example "
                f"`Challenge #{challenge_id} — 2-1`.\n"
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return
        challenger_score, defender_score = map(int, score_match.groups())
        if (
            challenger_score == defender_score
            or max(challenger_score, defender_score) != 2
            or min(challenger_score, defender_score) not in (0, 1)
        ):
            await message.reply(
                "⚠ï¸ A Best-of-3 ladder score must be **2–0, 0–2, 2–1, or 1–2**. "
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return
        required = challenger_score + defender_score
        if len(images) != required:
            await message.reply(
                f"⚠ï¸ This **{challenger_score}–{defender_score}** series requires "
                f"exactly **{required} screenshots**; you attached **{len(images)}**.\n"
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return
        challenge = await self.bot.db.fetchone(
            """SELECT c.*,d.challenge_id detail_id
               FROM challenges c
               JOIN ladder_challenge_details d ON d.challenge_id=c.id
               WHERE c.id=? AND c.guild_id=?""",
            (challenge_id, message.guild.id),
        )
        if not challenge:
            await message.reply(
                f"❌ Challenge **#{challenge_id}** does not exist in this server. "
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return
        if not await self._can_submit_ladder_evidence(
            message,
            challenge_id,
            challenge,
        ):
            await message.reply(
                "❌ Only a challenge captain, accepted starter, or staff member can submit this evidence. "
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return
        if challenge["status"] == "awaiting_review":
            active_package = await self.bot.db.fetchone(
                """SELECT id,source_channel_id,source_message_id
                   FROM ladder_evidence_packages
                   WHERE challenge_id=? AND active=1 AND status='pending'
                   ORDER BY id DESC LIMIT 1""",
                (challenge_id,),
            )
            original_link = ""
            if active_package:
                original_link = (
                    "\n[Open the registered submission]("
                    f"https://discord.com/channels/{message.guild.id}/"
                    f"{active_package['source_channel_id']}/"
                    f"{active_package['source_message_id']})"
                )
            await message.reply(
                f"✅ Challenge **#{challenge_id}** is already registered and "
                f"awaiting staff approval.{original_link}\n"
                "This repost was ignored, so no screenshots or statistics were "
                "counted twice.",
                mention_author=False,
            )
            return
        evidence_ready_statuses = {"scheduled", "live", "overdue"}
        if challenge["status"] not in evidence_ready_statuses:
            await message.reply(
                f"❌ Challenge **#{challenge_id}** is `{challenge['status']}`. "
                "Ladder screenshots are accepted after the match time is locked.\n"
                "No tournament stat batch was created.",
                mention_author=False,
            )
            return

        payloads: list[tuple[discord.Attachment, str, str | None]] = []
        local_hashes: set[str] = set()
        for item in images:
            if item.size > MAX_SCREENSHOT_BYTES:
                await message.reply(
                    f"❌ `{item.filename}` is larger than the 20 MB safety limit.",
                    mention_author=False,
                )
                return
            try:
                payload = await item.read(use_cached=True)
            except discord.HTTPException:
                await message.reply(
                    f"❌ Discord could not render `{item.filename}`. Re-upload it "
                    "as PNG, JPEG, or WebP.",
                    mention_author=False,
                )
                return
            digest = hashlib.sha256(payload).hexdigest()
            if digest in local_hashes:
                await message.reply(
                    "🔁 The same screenshot was attached more than once. "
                    "No evidence package was created.",
                    mention_author=False,
                )
                return
            local_hashes.add(digest)
            payloads.append(
                (item, digest, self._ladder_visual_hash(payload))
            )

        known_visuals = [
            row["perceptual_hash"]
            for row in await self.bot.db.fetchall(
                """SELECT perceptual_hash FROM competition_evidence
                   WHERE guild_id=? AND competition_type='ladder'
                     AND perceptual_hash IS NOT NULL
                     AND state NOT IN ('REJECTED','VOID')""",
                (message.guild.id,),
            )
        ]
        now = utc_now()
        async with self.bot.db._write_lock:
            connection = self.bot.db.connection
            await connection.execute("BEGIN IMMEDIATE")
            try:
                active = await (
                    await connection.execute(
                        """SELECT id FROM ladder_evidence_packages
                           WHERE challenge_id=? AND active=1""",
                        (challenge_id,),
                    )
                ).fetchone()
                if active:
                    raise ValueError(
                        "A ladder evidence package is already awaiting staff review."
                    )
                for _, digest, _ in payloads:
                    duplicate = await (
                        await connection.execute(
                            """SELECT id FROM competition_evidence
                               WHERE guild_id=? AND competition_type='ladder'
                                 AND content_hash=?
                                 AND state NOT IN ('REJECTED','VOID')
                               LIMIT 1""",
                            (message.guild.id, digest),
                        )
                    ).fetchone()
                    if duplicate:
                        raise ValueError(
                            "One of these screenshots was already used as ladder evidence."
                        )
                revision_row = await (
                    await connection.execute(
                        """SELECT COALESCE(MAX(revision),0)+1 revision
                           FROM ladder_evidence_packages WHERE challenge_id=?""",
                        (challenge_id,),
                    )
                ).fetchone()
                revision = int(revision_row["revision"])
                package_cursor = await connection.execute(
                    """INSERT INTO ladder_evidence_packages(
                       guild_id,challenge_id,revision,status,active,
                       challenger_score,defender_score,submitted_by,
                       source_channel_id,source_message_id,created_at,updated_at)
                       VALUES(?,?,?,'pending',1,?,?,?,?,?,?,?)""",
                    (
                        message.guild.id,
                        challenge_id,
                        revision,
                        challenger_score,
                        defender_score,
                        message.author.id,
                        message.channel.id,
                        message.id,
                        now,
                        now,
                    ),
                )
                package_id = package_cursor.lastrowid
                urls: list[str] = []
                for game_number, (item, digest, perceptual) in enumerate(
                    payloads, 1
                ):
                    near_duplicate = bool(
                        perceptual
                        and any(
                            self._visual_hash_distance(perceptual, known) <= 36
                            for known in known_visuals
                        )
                    )
                    reasons = (
                        ["POSSIBLE_NEAR_DUPLICATE"] if near_duplicate else []
                    )
                    evidence_cursor = await connection.execute(
                        """INSERT INTO competition_evidence(
                           guild_id,source_channel_id,source_message_id,
                           source_attachment_id,submitted_by,competition_type,
                           tournament_id,match_id,challenge_id,game_number,
                           original_filename,attachment_url,content_hash,
                           perceptual_hash,state,quarantine_reasons,
                           created_at,updated_at)
                           VALUES(?,?,?,?,?,'ladder',NULL,NULL,?,?,?,?,?,?,?,
                                  ?,?,?)""",
                        (
                            message.guild.id,
                            message.channel.id,
                            message.id,
                            item.id,
                            message.author.id,
                            challenge_id,
                            game_number,
                            item.filename[:255],
                            item.url,
                            digest,
                            perceptual,
                            "NEEDS_REVIEW",
                            json.dumps(reasons),
                            now,
                            now,
                        ),
                    )
                    await connection.execute(
                        """INSERT INTO ladder_evidence_items(
                           package_id,game_number,competition_evidence_id,
                           source_attachment_id,original_filename,source_url,
                           content_hash,perceptual_hash,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            package_id,
                            game_number,
                            evidence_cursor.lastrowid,
                            item.id,
                            item.filename[:255],
                            item.url,
                            digest,
                            perceptual,
                            now,
                        ),
                    )
                    urls.append(item.url)
                    if perceptual:
                        known_visuals.append(perceptual)
                await connection.execute(
                    """UPDATE ladder_challenge_details
                       SET challenger_score=?,defender_score=?,
                           result_reported_by=?,evidence_url=?,
                           review_note=NULL,reviewed_by=NULL,reviewed_at=NULL
                       WHERE challenge_id=?""",
                    (
                        challenger_score,
                        defender_score,
                        message.author.id,
                        "\n".join(urls)[:1500],
                        challenge_id,
                    ),
                )
                await connection.execute(
                    "UPDATE challenges SET status='awaiting_review' WHERE id=?",
                    (challenge_id,),
                )
                await connection.execute(
                    """INSERT INTO ladder_evidence_events(
                       guild_id,challenge_id,package_id,event_type,actor_id,
                       details,request_key,created_at)
                       VALUES(?,?,?,'submitted',?,?,?,?)""",
                    (
                        message.guild.id,
                        challenge_id,
                        package_id,
                        message.author.id,
                        json.dumps(
                            {
                                "score": (
                                    f"{challenger_score}-{defender_score}"
                                ),
                                "images": len(images),
                                "source_message_id": message.id,
                            }
                        ),
                        f"ladder-submit:{message.guild.id}:{message.id}",
                        now,
                    ),
                )
                await connection.commit()
            except Exception as exc:
                await connection.rollback()
                await message.reply(
                    f"❌ Ladder evidence was not accepted: {exc}\n"
                    "No tournament stat batch was created.",
                    mention_author=False,
                )
                return

        badge_summary = (
            "⚠ï¸ Hidden badge scan is unavailable; staff can review the game rows."
        )
        badge_cog = self.bot.get_cog("ChallengeBadgeCog")
        if badge_cog:
            try:
                badge_summary = await badge_cog.extract_package_stats(package_id)
            except Exception:
                LOGGER.exception(
                    "Challenge badge scan failed for package %s",
                    package_id,
                )

        top25 = self.bot.get_cog("Top25Cog")
        if top25:
            await top25.post_case_update(
                message.guild.id,
                challenge_id,
                "📨 Ladder Evidence Awaiting Staff Review",
                (
                    f"**Challenger:** <@{challenge['challenger_id']}> — "
                    f"`{challenger_score}`\n"
                    f"**Defender:** <@{challenge['defender_id']}> — "
                    f"`{defender_score}`\n"
                    f"**Submitted by:** {message.author.mention}\n"
                    f"**Evidence package:** `P{package_id} · Revision {revision}`\n"
                    f"[Open original submission]({message.jump_url})\n\n"
                    f"{badge_summary}\n\n"
                    "No ladder rank or statistic changes until staff approval."
                ),
                discord.Color.orange(),
                "\n".join(item.url for item in images),
                view=top25.ladder_review_view(challenge_id),
            )
        await message.reply(
            f"✅ Connected to **Challenge #{challenge_id}** as ladder evidence.\n"
            f"📸 Package **P{package_id}** · {len(images)} unique screenshots\n"
            f"{badge_summary}\n"
            "📋 Routed to staff review · No tournament stat batch was created.",
            mention_author=False,
        )

    async def _can_submit_ladder_evidence(
        self,
        message: discord.Message,
        challenge_id: int,
        challenge,
    ) -> bool:
        """Allow evidence from captains, accepted starters, or staff operators."""
        if not isinstance(message.author, discord.Member):
            return False

        author_id = int(message.author.id)
        if author_id in (
            int(challenge["challenger_id"]),
            int(challenge["defender_id"]),
        ):
            return True

        if (
            message.author.guild_permissions.administrator
            or message.author.guild_permissions.manage_guild
        ):
            return True

        staff_role_id = await self.bot.db.get_setting(
            message.guild.id,
            "staff_role_id",
        )
        commissioner_role_id = await self.bot.db.get_setting(
            message.guild.id,
            "commissioner_role_id",
        )
        staff_ids = {
            int(value)
            for value in (staff_role_id, commissioner_role_id)
            if value
        }
        if staff_ids and any(role.id in staff_ids for role in message.author.roles):
            return True

        roster_row = await self.bot.db.fetchone(
            """SELECT 1
               FROM ladder_challenge_roster_members
               WHERE challenge_id=?
                 AND user_id=?
                 AND active=1
                 AND squad_role IN ('captain','starter')
                 AND response_status='accepted'
               LIMIT 1""",
            (challenge_id, author_id),
        )
        return bool(roster_row)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        async with self._intake_semaphore:
            await self._process_result_message(message)

    async def _process_result_message(
        self, message: discord.Message, *, force_tournament: bool = False
    ) -> None:
        if (
            not message.guild
            or message.author.bot
            or message.channel.id != MATCH_RESULTS_CHANNEL_ID
        ):
            return
        if not force_tournament:
            already_registered = await self.bot.db.fetchone(
                """SELECT 1 FROM competition_evidence
                   WHERE guild_id=? AND source_message_id=?
                     AND competition_type='ladder'
                     AND state NOT IN ('REJECTED','VOID')
                   LIMIT 1""",
                (message.guild.id, message.id),
            )
            if already_registered:
                return
        clean_content = (
            (message.content or "")
            .replace("\u200b", "")
            .replace("\ufeff", "")
        )
        challenge_prefix = None if force_tournament else re.search(
            r"(?:^|[\r\n])\s*(?:⚔️?\s*)?challenge\s*#\s*(\d+)\b",
            clean_content,
            re.I,
        )
        if challenge_prefix:
            challenge_id = int(challenge_prefix.group(1))
            remainder = clean_content[challenge_prefix.end():]
            score_present = re.search(
                r"\b[012]\s*[-–]\s*[012]\b", remainder
            )
            challenge_images = [
                item
                for item in message.attachments
                if is_image_attachment(item)
            ]
            if not score_present and len(challenge_images) in (2, 3):
                if message.id in self._pending_intake_choices:
                    return
                await self._post_route_prompt(
                    message,
                    challenge_id,
                    tournament_possible=False,
                    title="🤖 One Final Choice",
                    description=(
                        f"I found **Ladder Challenge #{challenge_id}**. "
                        "Choose the series winner; the screenshots are already "
                        "attached."
                    ),
                )
            else:
                await self._process_challenge_evidence(
                    message, challenge_id, remainder
                )
            return
        images = [
            item for item in message.attachments
            if is_image_attachment(item)
        ][:4]
        if not images:
            return
        match_prefix = re.match(
            r"^\s*match\s*#?\s*\d+\b",
            message.content or "",
            re.I,
        )
        if not force_tournament and not match_prefix:
            live_challenges = await self.bot.db.fetchall(
                """SELECT id,challenger_id,defender_id
                   FROM challenges
                   WHERE guild_id=? AND status='live'
                     AND (challenger_id=? OR defender_id=?)
                   ORDER BY id""",
                (message.guild.id, message.author.id, message.author.id),
            )
            if len(live_challenges) > 1:
                await message.reply(
                    "⚠ï¸ More than one live ladder challenge is linked to you. "
                    "Nothing was processed. Staff must correct the duplicate "
                    "active challenge before these screenshots can be routed.",
                    mention_author=False,
                )
                return
            if len(live_challenges) == 1:
                if message.id in self._pending_intake_choices:
                    return
                tournament_possible = bool(
                    await self.bot.db.fetchone(
                        """SELECT 1
                           FROM roster_members r
                           JOIN matches m ON (
                               m.tournament_id=r.tournament_id
                               AND (m.team1_id=r.team_id OR m.team2_id=r.team_id)
                           )
                           JOIN tournaments t ON t.id=m.tournament_id
                           WHERE r.user_id=? AND t.guild_id=?
                             AND t.status NOT IN ('cancelled','archived')
                             AND m.status NOT IN ('approved','cancelled')
                           LIMIT 1""",
                        (message.author.id, message.guild.id),
                    )
                )
                if len(images) not in (2, 3):
                    await message.reply(
                        "📸 I found your active ladder challenge, but a Best-of-3 "
                        "submission must contain exactly 2 or 3 screenshots in one "
                        "message. Nothing was processed.",
                        mention_author=False,
                    )
                    return
                challenge_id = int(live_challenges[0]["id"])
                description = (
                    f"I found **Ladder Challenge #{challenge_id}** and "
                    f"**{len(images)} screenshots**.\n"
                    "Choose the series winner below. No command is required."
                )
                if tournament_possible:
                    description += (
                        "\n\nIf these belong to the event instead, choose "
                        "**Tournament Match**."
                    )
                await self._post_route_prompt(
                    message,
                    challenge_id,
                    tournament_possible=tournament_possible,
                    title="🤖 Automatic Evidence Routing",
                    description=description,
                )
                return
        unique_images = await self._unique_images(message, images)
        if not unique_images:
            return
        authoritative_images = []
        for item, digest, perceptual in unique_images:
            existing = await self.bot.db.fetchone(
                """SELECT id FROM competition_evidence
                   WHERE content_hash=? LIMIT 1""",
                (digest,),
            )
            if existing is None:
                authoritative_images.append((item, digest, perceptual))
        unique_images = authoritative_images
        if not unique_images:
            await message.reply(
                "🔁 This screenshot is already registered as official evidence. "
                "No duplicate stat batch was created.",
                mention_author=False,
            )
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
        context = self._message_context.get(
            message.id, message.content or ""
        )
        game_number = individual_game_number(message.content or "")
        if not match:
            for item, digest, perceptual in unique_images:
                await self.evidence.register(
                    guild_id=message.guild.id,
                    channel_id=message.channel.id,
                    message_id=message.id,
                    attachment_id=item.id,
                    submitted_by=message.author.id,
                    filename=item.filename,
                    attachment_url=item.url,
                    content_hash=digest,
                    perceptual_hash=perceptual,
                    state="NEEDS_REVIEW",
                    reasons=("MATCH_UNRESOLVED",),
                )
            await self._post_unmatched_ticket(message, images, reason)
            return
            await message.reply(
                "⚠ï¸ I could not safely match these images to the schedule. "
                "Please repost them with `Match NUMBER` in the message, for example "
                "`Match 3`.",
                mention_author=False,
            )
            return
        if game_number is not None:
            best_of = int(match["best_of"] or 1)
            if game_number > best_of:
                game_number = None
        batch_id, players, resolved, stat_confidence, _ = (
            await self._ingest_message_stats(message, match, images)
        )
        for item, digest, perceptual in unique_images:
            reasons = []
            if item.id in self._near_duplicate_attachments.get(message.id, set()):
                reasons.append("POSSIBLE_NEAR_DUPLICATE")
            if players == 0:
                reasons.append("IMAGE_UNREADABLE")
            elif resolved < players:
                reasons.append("PLAYER_UNRESOLVED")
            registration = await self.evidence.register(
                guild_id=message.guild.id,
                channel_id=message.channel.id,
                message_id=message.id,
                attachment_id=item.id,
                submitted_by=message.author.id,
                filename=item.filename,
                attachment_url=item.url,
                content_hash=digest,
                perceptual_hash=perceptual,
                tournament_id=match["tournament_id"],
                match_id=match["id"],
                game_number=game_number,
                state="NEEDS_REVIEW" if reasons else "EXTRACTED",
                reasons=tuple(reasons),
            )
            if registration.state != "DUPLICATE":
                await self.evidence.update(
                    registration.evidence_id,
                    state="NEEDS_REVIEW" if reasons else "EXTRACTED",
                    reasons=tuple(reasons),
                    match_id=match["id"],
                    tournament_id=match["tournament_id"],
                    stat_batch_id=batch_id,
                )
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
        self._near_duplicate_attachments.pop(message.id, None)
        result_text = "result queued for manual comparison"
        live = self.bot.get_cog("LiveCenterCog")
        if game_number is not None:
            result_text = (
                f"individual Game {game_number} evidence; "
                "the Best-of-series result was not changed"
            )
        elif live:
            submission_id, first, second, result_confidence = (
                await live.ingest_result_images(
                    match, message.author.id,
                    [item.url for item in images], message.id,
                    context,
                )
            )
            await self.bot.db.execute(
                """UPDATE competition_evidence
                   SET result_submission_id=?,updated_at=?
                   WHERE source_message_id=?
                     AND state NOT IN ('DUPLICATE','REJECTED','VOID')""",
                (submission_id, utc_now(), message.id),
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
        if channel is None or not hasattr(channel, "history"):
            LOGGER.warning(
                "Screenshot backfill skipped because Match Results channel %s "
                "is unavailable.",
                MATCH_RESULTS_CHANNEL_ID,
            )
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
        # Recheck only the newest unresolved intake window. Newest-first
        # lets a just-posted Best-of-3 package recover immediately after a
        # hotfix/restart instead of waiting behind the full channel history.
        # Source-message and evidence hashes make this pass idempotent.
        async for message in channel.history(limit=100, oldest_first=False):
            await self.on_message(message)
            await asyncio.sleep(0.20)
        guild_id = channel.guild.id
        await self.bot.db.set_setting(
            guild_id, "screenshot_backfill_complete", utc_now()
        )

    @backfill_results_channel.before_loop
    async def before_backfill_results_channel(self) -> None:
        await self.bot.wait_until_ready()

    @staticmethod
    def _queue_age_minutes(created_at: str) -> float:
        try:
            created = datetime.fromisoformat(
                created_at.replace("Z", "+00:00")
            )
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return max(
                0.0,
                (
                    datetime.now(timezone.utc)
                    - created.astimezone(timezone.utc)
                ).total_seconds()
                / 60,
            )
        except (AttributeError, TypeError, ValueError):
            return 0.0

    async def _evidence_alert_channel(self):
        channel = self.bot.get_channel(DEFAULT_STAT_REVIEW_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(
                    DEFAULT_STAT_REVIEW_CHANNEL_ID
                )
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                return None
        return channel

    async def _send_queue_alert(
        self,
        *,
        guild_id: int,
        subject_type: str,
        subject_id: int,
        title: str,
        description: str,
    ) -> None:
        existing = await self.bot.db.fetchone(
            """SELECT id FROM evidence_queue_alerts
               WHERE subject_type=? AND subject_id=?
                 AND alert_type='stalled'""",
            (subject_type, subject_id),
        )
        if existing:
            return
        channel = await self._evidence_alert_channel()
        if channel is None:
            return
        try:
            alert = await channel.send(
                embed=discord.Embed(
                    title=title,
                    description=description,
                    color=discord.Color.orange(),
                ).set_footer(
                    text="Globo Sports • Automatic evidence queue monitor"
                )
            )
        except (discord.Forbidden, discord.HTTPException):
            return
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO evidence_queue_alerts(
               guild_id,subject_type,subject_id,alert_type,
               channel_id,message_id,created_at)
               VALUES(?,?,?,'stalled',?,?,?)""",
            (
                guild_id,
                subject_type,
                subject_id,
                alert.channel.id,
                alert.id,
                utc_now(),
            ),
        )

    @tasks.loop(minutes=5)
    async def evidence_queue_watchdog(self) -> None:
        try:
            now = utc_now()
            await self.bot.db.execute(
                """UPDATE evidence_queue_alerts SET resolved_at=?
                   WHERE resolved_at IS NULL
                     AND subject_type='route_prompt'
                     AND NOT EXISTS (
                       SELECT 1 FROM evidence_route_prompts p
                       WHERE p.source_message_id=
                             evidence_queue_alerts.subject_id
                         AND p.status='pending'
                     )""",
                (now,),
            )
            await self.bot.db.execute(
                """UPDATE evidence_queue_alerts SET resolved_at=?
                   WHERE resolved_at IS NULL
                     AND subject_type='archive_evidence'
                     AND NOT EXISTS (
                       SELECT 1 FROM competition_evidence e
                       WHERE e.id=evidence_queue_alerts.subject_id
                         AND e.state IN ('APPROVED','APPLIED')
                         AND e.archive_message_id IS NULL
                     )""",
                (now,),
            )
            commissioner = self.bot.get_cog("CommissionerCog")
            if commissioner and hasattr(
                commissioner, "auto_archive_approved_evidence"
            ):
                guild_rows = await self.bot.db.fetchall(
                    """SELECT DISTINCT guild_id FROM competition_evidence
                       WHERE competition_type='tournament'
                         AND state IN ('APPROVED','APPLIED')
                         AND archive_message_id IS NULL"""
                )
                for guild_row in guild_rows:
                    await commissioner.auto_archive_approved_evidence(
                        int(guild_row["guild_id"]),
                        limit=10,
                    )
            await self.bot.db.execute(
                """UPDATE evidence_queue_alerts SET resolved_at=?
                   WHERE resolved_at IS NULL
                     AND subject_type='stat_batch'
                     AND NOT EXISTS (
                       SELECT 1 FROM stat_scan_batches b
                       WHERE b.id=evidence_queue_alerts.subject_id
                         AND b.status='pending'
                     )""",
                (now,),
            )
            await self.bot.db.execute(
                """UPDATE evidence_queue_alerts SET resolved_at=?
                   WHERE resolved_at IS NULL
                     AND subject_type='ladder_package'
                     AND NOT EXISTS (
                       SELECT 1 FROM ladder_evidence_packages p
                       WHERE p.id=evidence_queue_alerts.subject_id
                         AND p.active=1 AND p.status='pending'
                     )""",
                (now,),
            )
            prompts = await self.bot.db.fetchall(
                """SELECT * FROM evidence_route_prompts
                   WHERE status='pending' ORDER BY created_at LIMIT 25"""
            )
            for prompt in prompts:
                age = self._queue_age_minutes(prompt["created_at"])
                if age < 15:
                    continue
                jump_url = (
                    "https://discord.com/channels/"
                    f"{prompt['guild_id']}/{prompt['source_channel_id']}/"
                    f"{prompt['source_message_id']}"
                )
                await self._send_queue_alert(
                    guild_id=int(prompt["guild_id"]),
                    subject_type="route_prompt",
                    subject_id=int(prompt["source_message_id"]),
                    title="⏳ Evidence Routing Choice Waiting",
                    description=(
                        f"A player has not completed the winner/routing choice "
                        f"for **{int(age)} minutes**.\n"
                        f"**Challenge:** #{prompt['challenge_id']}\n"
                        f"[Open screenshot submission]({jump_url})"
                    ),
                )
            packages = await self.bot.db.fetchall(
                """SELECT p.*,c.challenger_id,c.defender_id
                   FROM ladder_evidence_packages p
                   JOIN challenges c ON c.id=p.challenge_id
                   WHERE p.active=1 AND p.status='pending'
                   ORDER BY p.created_at LIMIT 25"""
            )
            for package in packages:
                age = self._queue_age_minutes(package["created_at"])
                if age < 30:
                    continue
                await self._send_queue_alert(
                    guild_id=int(package["guild_id"]),
                    subject_type="ladder_package",
                    subject_id=int(package["id"]),
                    title="📋 Ladder Evidence Awaiting Staff",
                    description=(
                        f"Package **P{package['id']}** for Challenge "
                        f"**#{package['challenge_id']}** has waited "
                        f"**{int(age)} minutes**.\n"
                        f"<@{package['challenger_id']}> "
                        f"**{package['challenger_score']}–"
                        f"{package['defender_score']}** "
                        f"<@{package['defender_id']}>\n"
                        "Use the existing approval ticket. No rank has changed."
                    ),
                )
            batches = await self.bot.db.fetchall(
                """SELECT b.*,m.id official_match_id
                   FROM stat_scan_batches b
                   LEFT JOIN matches m ON m.id=b.match_id
                   WHERE b.status='pending'
                   ORDER BY b.created_at LIMIT 25"""
            )
            for batch in batches:
                age = self._queue_age_minutes(batch["created_at"])
                if age < 30:
                    continue
                await self._send_queue_alert(
                    guild_id=int(batch["guild_id"]),
                    subject_type="stat_batch",
                    subject_id=int(batch["id"]),
                    title="📊 Tournament Statistics Awaiting Staff",
                    description=(
                        f"Stat batch **B{batch['id']}** for Match "
                        f"**#{batch['match_id']}** has waited "
                        f"**{int(age)} minutes**.\n"
                        "Use the existing approval ticket. Player totals and "
                        "standings have not changed."
                    ),
                )
            unarchived = await self.bot.db.fetchall(
                """SELECT id,guild_id,match_id,updated_at
                   FROM competition_evidence
                   WHERE competition_type='tournament'
                     AND state IN ('APPROVED','APPLIED')
                     AND archive_message_id IS NULL
                   ORDER BY updated_at LIMIT 25"""
            )
            for evidence in unarchived:
                age = self._queue_age_minutes(evidence["updated_at"])
                if age < 15:
                    continue
                await self._send_queue_alert(
                    guild_id=int(evidence["guild_id"]),
                    subject_type="archive_evidence",
                    subject_id=int(evidence["id"]),
                    title="📁 Approved Evidence Could Not Archive",
                    description=(
                        f"Evidence **#{evidence['id']}** for Match "
                        f"**#{evidence['match_id']}** remains safely recorded "
                        f"but has not reached the permanent archive after "
                        f"**{int(age)} minutes**.\n"
                        "Keep the source screenshot. Check archive permissions "
                        "or use `/commissioner recover-evidence`."
                    ),
                )
        except Exception:
            LOGGER.exception("Automatic evidence queue watchdog failed")

    @evidence_queue_watchdog.before_loop
    async def before_evidence_queue_watchdog(self) -> None:
        await self.bot.wait_until_ready()

    @scan.command(
        name="reader-test",
        description="Staff: safely test one 5v5 screenshot without changing data.",
    )
    async def reader_test(
        self,
        interaction: discord.Interaction,
        screenshot: discord.Attachment,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        problem = self.attachment_problem(screenshot)
        if problem:
            await interaction.followup.send(
                f"❌ Reader rehearsal stopped safely: {problem}\n"
                "No database information was changed.",
                ephemeral=True,
            )
            return
        if not settings.openai_api_key:
            await interaction.followup.send(
                "❌ `OPENAI_API_KEY` is not configured. No data was changed.",
                ephemeral=True,
            )
            return
        try:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=settings.openai_api_key,
                timeout=90.0,
                max_retries=2,
            )
            response = await client.responses.create(
                model=settings.openai_vision_model,
                input=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": (
                                    "This is a non-mutating accuracy rehearsal. "
                                    "Read one Rematch 5v5 MATCH STATS screenshot. "
                                    "Return exactly five visible HOME rows and five "
                                    "visible AWAY rows. Read only Goal, Assist, "
                                    "Interception, Save, and the visible MVP marker. "
                                    "Ignore Pass, Score points, jersey-number boxes, "
                                    "stars on individual stat cells, and Total match "
                                    "rows. Read the final match score only from the "
                                    "top-center scoreboard beside the timer; do not "
                                    "use the zeroes in the Goal column as team scores. "
                                    "If the top-center score cannot be read with high "
                                    "confidence, set that side's score to null. Own "
                                    "goals may make the visible score higher than "
                                    "tracked player goals. Never invent a name or "
                                    "value. Return only "
                                    "JSON: {\"home\":{\"score\":integer,\"players\":["
                                    "{\"name\":string,\"goals\":integer,"
                                    "\"assists\":integer,\"interceptions\":integer,"
                                    "\"saves\":integer,\"mvps\":0|1,"
                                    "\"confidence\":0..1}]},\"away\":{\"score\":"
                                    "integer,\"players\":[same shape]}}."
                                ),
                            },
                            {
                                "type": "input_image",
                                "image_url": screenshot.url,
                                "detail": "high",
                            },
                        ],
                    }
                ],
            )
            data = json_object(response.output_text)
            teams, problems = validate_reader_rehearsal(data)
        except Exception as exc:
            LOGGER.exception("Reader rehearsal failed")
            await interaction.followup.send(
                f"❌ Reader rehearsal failed safely: `{type(exc).__name__}`.\n"
                "No database information was changed.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="🧪 5v5 Screenshot Reader — Safe Rehearsal",
            description=(
                "This report is **read-only**. It did not create a stat batch, "
                "change a match, update a player, or award a badge."
            ),
            color=(
                discord.Color.green()
                if not problems
                else discord.Color.orange()
            ),
            timestamp=datetime.now(timezone.utc),
        )
        for side in ("home", "away"):
            rows = teams.get(side, [])
            lines = [
                (
                    f"**{player['name']}** — ⚽{player['goals']} "
                    f"🎯{player['assists']} 🛡️{player['interceptions']} "
                    f"🧤{player['saves']} ⭐{player['mvps']} "
                    f"· {player['confidence']:.0%}"
                )
                for player in rows
            ]
            embed.add_field(
                name=f"{'🏠 HOME' if side == 'home' else '✈️ AWAY'} — {len(rows)}/5",
                value="\n".join(lines)[:1024] or "No safe rows detected.",
                inline=False,
            )
        embed.add_field(
            name="Certification Result",
            value=(
                "✅ **PASS** — ten rows, visible goals, one MVP, and confidence "
                "all reconcile. Compare every displayed value with the image."
                if not problems
                else "⚠ï¸ **REVIEW REQUIRED**\n"
                + "\n".join(f"• {item}" for item in problems)[:900]
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Reader certification • Zero database writes"
        )
        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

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
                f"⚠ï¸ Batch `{batch_id}` could not be rendered safely and was "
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
                f"⚠ï¸ Extraction failed, so batch `{batch_id}` was quarantined "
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
            owner = f"<@{row['user_id']}>" if row["user_id"] else "⚠ï¸ unresolved"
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
        scoreboard = self._scoreboard_from_raw_result(batch["raw_result"])
        if scoreboard:
            if scoreboard["confidence"] < 0.70:
                warnings.append(
                    "Top scoreboard was read below review confidence; staff should confirm the series/game score."
                )
            else:
                goal_totals = {
                    int(match["team1_id"]): sum(
                        int(row["goals"] or 0)
                        for row in rows
                        if row["team_id"] and int(row["team_id"]) == int(match["team1_id"])
                    ),
                    int(match["team2_id"]): sum(
                        int(row["goals"] or 0)
                        for row in rows
                        if row["team_id"] and int(row["team_id"]) == int(match["team2_id"])
                    ),
                }
                for team_id, team_name, visible_score in (
                    (int(match["team1_id"]), match["team1_name"], scoreboard["team1_score"]),
                    (int(match["team2_id"]), match["team2_name"], scoreboard["team2_score"]),
                ):
                    if visible_score is None:
                        continue
                    player_goals = goal_totals.get(team_id, 0)
                    if visible_score > player_goals:
                        warnings.append(
                            f"Possible own goal for {team_name}: screenshot scoreboard shows "
                            f"{visible_score}, credited player goals total {player_goals}; "
                            "this does not reconcile. Confirm the match score without "
                            "inventing a scorer."
                        )
                    elif visible_score < player_goals:
                        warnings.append(
                            f"{team_name} player goals exceed the screenshot scoreboard: "
                            f"players total {player_goals}, scoreboard shows {visible_score}; "
                            "this does not reconcile. This is likely a stat read error."
                        )
        evidence_rows = await self.bot.db.fetchall(
            """SELECT quarantine_reasons FROM competition_evidence
               WHERE stat_batch_id=? AND state='NEEDS_REVIEW'""",
            (batch["id"],),
        )
        evidence_reasons = sorted(
            {
                reason
                for evidence in evidence_rows
                for reason in json.loads(evidence["quarantine_reasons"] or "[]")
            }
        )
        if evidence_reasons:
            warnings.append(
                "Evidence safety review: " + ", ".join(evidence_reasons)
            )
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
        text = "✅ **Ready for staff approval.**" if not warnings else "\n".join(f"⚠ï¸ {warning}" for warning in warnings)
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
        await interaction.response.send_message(embed=discord.Embed(title=f"{'✅' if ready else '⚠ï¸'} {title}",description="\n".join(lines)[:4000],color=discord.Color.green() if ready else discord.Color.orange()),ephemeral=True)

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

    async def _rebuild_match_from_ledger(
        self,
        db,
        guild_id: int,
        match_id: int,
    ) -> None:
        """Replace one career projection from immutable signed contributions."""
        await db.execute(
            "DELETE FROM career_match_stats WHERE guild_id=? AND match_id=?",
            (guild_id, match_id),
        )
        await db.execute(
            """INSERT INTO career_match_stats(
                   match_id,guild_id,user_id,team_id,goals,assists,
                   interceptions,saves,mvps,win,approved_at)
               SELECT l.match_id,l.guild_id,l.user_id,l.team_id,
                      SUM(l.goals_delta),SUM(l.assists_delta),
                      SUM(l.interceptions_delta),SUM(l.saves_delta),
                      SUM(l.mvps_delta),
                      CASE
                        WHEN l.team_id=m.team1_id
                         AND m.team1_score>m.team2_score THEN 1
                        WHEN l.team_id=m.team2_id
                         AND m.team2_score>m.team1_score THEN 1
                        ELSE 0
                      END,
                      ?
               FROM stat_ledger_entries l
               JOIN matches m ON m.id=l.match_id
               WHERE l.guild_id=? AND l.match_id=?
               GROUP BY l.match_id,l.guild_id,l.user_id,l.team_id
               HAVING SUM(l.participation_delta)>0""",
            (utc_now(), guild_id, match_id),
        )

    async def _rebuild_event_totals_in_transaction(
        self,
        db,
        guild_id: int,
        tournament_id: int,
        actor_id: int,
        weights,
    ) -> None:
        """Replace one event projection without exposing partial totals."""
        await db.execute(
            "DELETE FROM player_event_stats WHERE tournament_id=?",
            (tournament_id,),
        )
        cursor = await db.execute(
            """WITH totals AS (
                   SELECT c.user_id,
                          SUM(c.goals) goals,SUM(c.assists) assists,
                          SUM(c.interceptions) interceptions,
                          SUM(c.saves) saves,SUM(c.win) wins,
                          SUM(c.mvps) mvps
                   FROM career_match_stats c
                   JOIN matches m ON m.id=c.match_id
                   WHERE m.tournament_id=?
                   GROUP BY c.user_id
               )
               SELECT totals.*,
                      COALESCE(
                        (
                          SELECT r.team_id FROM roster_members r
                          WHERE r.tournament_id=? AND r.user_id=totals.user_id
                          ORDER BY r.is_sub ASC,r.id ASC LIMIT 1
                        ),
                        (
                          SELECT c2.team_id FROM career_match_stats c2
                          JOIN matches m2 ON m2.id=c2.match_id
                          WHERE m2.tournament_id=?
                            AND c2.user_id=totals.user_id
                          ORDER BY c2.match_id DESC LIMIT 1
                        )
                      ) team_id,
                      COALESCE(
                        (
                          SELECT NULLIF(TRIM(p.rematch_name),'')
                          FROM player_profiles p
                          WHERE p.guild_id=? AND p.user_id=totals.user_id
                        ),
                        (
                          SELECT r.display_name FROM roster_members r
                          WHERE r.tournament_id=? AND r.user_id=totals.user_id
                          ORDER BY r.is_sub ASC,r.id ASC LIMIT 1
                        ),
                        CAST(totals.user_id AS TEXT)
                      ) display_name
               FROM totals
               ORDER BY totals.user_id""",
            (
                tournament_id,
                tournament_id,
                tournament_id,
                guild_id,
                tournament_id,
            ),
        )
        rows = await cursor.fetchall()
        for row in rows:
            total = (
                row["goals"] * weights["goals_weight"]
                + row["assists"] * weights["assists_weight"]
                + row["interceptions"] * weights["interceptions_weight"]
                + row["saves"] * weights["saves_weight"]
                + row["wins"] * weights["wins_weight"]
                + row["mvps"] * weights["mvps_weight"]
            )
            await db.execute(
                """INSERT INTO player_event_stats(
                       tournament_id,team_id,user_id,display_name,goals,
                       assists,interceptions,saves,wins,mvps,
                       performance_points,updated_by,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    tournament_id,
                    row["team_id"],
                    row["user_id"],
                    row["display_name"],
                    row["goals"],
                    row["assists"],
                    row["interceptions"],
                    row["saves"],
                    row["wins"],
                    row["mvps"],
                    total,
                    actor_id,
                    utc_now(),
                ),
            )

    async def _rebuild_event_totals(
        self,
        guild_id: int,
        tournament_id: int,
        actor_id: int,
    ) -> None:
        weights = await self._weights(guild_id, tournament_id)
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                await self._rebuild_event_totals_in_transaction(
                    db, guild_id, tournament_id, actor_id, weights
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def validate_batch_for_approval(
        self,
        batch_id: int,
        guild_id: int,
        allow_warnings: bool = False,
        result_will_be_approved: bool = False,
    ) -> tuple[bool, str, object | None, object | None, list]:
        batch = await self.bot.db.fetchone(
            """SELECT * FROM stat_scan_batches
               WHERE id=? AND guild_id=?
                 AND status IN ('pending','reversed')""",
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
        current_batch = await self.bot.db.fetchone(
            """SELECT status,tournament_id FROM stat_scan_batches
               WHERE id=? AND guild_id=?""",
            (batch_id, guild_id),
        )
        if not current_batch:
            return False, "That stat batch was not found.", None
        if current_batch["status"] == "approved":
            already_applied = await self.bot.db.fetchone(
                """SELECT result_payload FROM application_idempotency
                   WHERE guild_id=? AND operation_type='PLAYER_STATS_APPROVAL'
                     AND entity_type='stat_batch' AND entity_id=?
                     AND status='APPLIED'
                   ORDER BY completed_at DESC,created_at DESC LIMIT 1""",
                (guild_id, batch_id),
            )
            if not already_applied:
                return (
                    False,
                    "This batch is marked approved but its application record "
                    "is missing. Staff review is required.",
                    current_batch["tournament_id"],
                )
            payload = json.loads(already_applied["result_payload"] or "{}")
            tournament_id = payload.get("tournament_id")
            if tournament_id:
                await self._rebuild_event_totals(
                    guild_id, int(tournament_id), actor_id
                )
            return (
                True,
                payload.get(
                    "message",
                    f"Batch {batch_id} was already applied; no totals changed.",
                ),
                tournament_id,
            )
        if current_batch["status"] not in ("pending", "reversed"):
            return (
                False,
                f"Batch {batch_id} is {current_batch['status']} and cannot be approved.",
                current_batch["tournament_id"],
            )
        ready, reason, batch, match, rows = await self.validate_batch_for_approval(
            batch_id, guild_id, allow_warnings=force
        )
        if not ready or not batch or not match:
            return False, reason, batch["tournament_id"] if batch else None
        weights = await self._weights(guild_id, batch["tournament_id"])
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                revision_row = await (
                    await db.execute(
                        """SELECT COUNT(DISTINCT operation_key) AS revisions
                           FROM stat_ledger_entries
                           WHERE source_type='stat_batch' AND source_id=?
                             AND entry_type='APPLY'""",
                        (batch_id,),
                    )
                ).fetchone()
                revision = int(revision_row["revisions"] or 0) + 1
                operation_key = f"stat_batch:{batch_id}:apply:v{revision}"
                await db.execute(
                    """INSERT INTO application_idempotency(
                       operation_key,guild_id,operation_type,entity_type,
                       entity_id,status,actor_id,created_at)
                       VALUES(?,?,?,?,?,'STARTED',?,?)
                       ON CONFLICT(operation_key) DO UPDATE SET
                       actor_id=excluded.actor_id,status='STARTED'""",
                    (
                        operation_key, guild_id, "PLAYER_STATS_APPROVAL",
                        "stat_batch", batch_id, actor_id, utc_now(),
                    ),
                )
                for row in rows:
                    await db.execute(
                        """INSERT INTO stat_ledger_entries(
                           guild_id,tournament_id,match_id,user_id,team_id,
                           source_type,source_id,source_row_id,entry_type,
                           participation_delta,goals_delta,assists_delta,
                           interceptions_delta,saves_delta,mvps_delta,
                           operation_key,actor_id,reason,created_at)
                           VALUES(?,?,?,?,?,'stat_batch',?,?,'APPLY',
                                  1,?,?,?,?,?,?,?,'Approved screenshot row',?)
                           ON CONFLICT(operation_key,source_row_id,user_id)
                           DO NOTHING""",
                        (
                            guild_id, batch["tournament_id"], match["id"],
                            row["user_id"], row["team_id"], batch_id, row["id"],
                            row["goals"], row["assists"],
                            row["interceptions"], row["saves"], row["mvps"],
                            operation_key, actor_id, utc_now(),
                        ),
                    )
                await self._rebuild_match_from_ledger(
                    db, guild_id, match["id"]
                )
                await self._rebuild_event_totals_in_transaction(
                    db,
                    guild_id,
                    batch["tournament_id"],
                    actor_id,
                    weights,
                )
                cursor = await db.execute(
                    """UPDATE stat_scan_batches SET status='approved',
                       reviewed_by=?,review_note=?,reviewed_at=?
                       WHERE id=? AND status IN ('pending','reversed')""",
                    (actor_id, note[:500], utc_now(), batch_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "The stat batch changed before approval completed."
                    )
                result_message = (
                    f"Approved {len(rows)} player rows from batch {batch_id}."
                )
                result_payload = json.dumps(
                    {
                        "batch_id": batch_id,
                        "match_id": match["id"],
                        "rows": len(rows),
                        "tournament_id": batch["tournament_id"],
                        "message": result_message,
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                )
                await db.execute(
                    """UPDATE application_idempotency
                       SET status='APPLIED',result_payload=?,completed_at=?
                       WHERE operation_key=?""",
                    (result_payload, utc_now(), operation_key),
                )
                await db.execute(
                    """UPDATE competition_evidence
                       SET state='APPLIED',approved_by=?,approved_at=?,
                           quarantine_reasons='[]',updated_at=?
                       WHERE stat_batch_id=?
                         AND state NOT IN ('DUPLICATE','REJECTED','VOID')""",
                    (actor_id, utc_now(), utc_now(), batch_id),
                )
                await db.execute(
                    """INSERT INTO audit_log(
                       guild_id,actor_id,action,details,created_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        guild_id, actor_id, "stat_scan.approved",
                        f"batch={batch_id}; match={match['id']}; rows={len(rows)}",
                        utc_now(),
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        await self._post_approval_sync(
            guild_id=guild_id,
            tournament_id=int(batch["tournament_id"]),
            match_id=int(match["id"]),
            batch_id=batch_id,
            actor_id=actor_id,
        )
        return (
            True,
            result_message,
            batch["tournament_id"],
        )

    async def _post_approval_sync(
        self,
        *,
        guild_id: int,
        tournament_id: int,
        match_id: int,
        batch_id: int,
        actor_id: int,
    ) -> dict[str, bool]:
        """Run safe, repeatable post-approval work without risking stat data."""
        results = {
            "queue": False,
            "archive": False,
            "checklist": False,
            "live_center": False,
        }

        async def attempt(name: str, operation) -> None:
            try:
                await operation()
                results[name] = True
            except Exception as exc:
                LOGGER.exception(
                    "Post-approval %s sync failed for stat batch %s: %s",
                    name,
                    batch_id,
                    exc,
                )

        async def resolve_queue() -> None:
            await self.bot.db.execute(
                """UPDATE evidence_queue_alerts SET resolved_at=?
                   WHERE subject_type='stat_batch' AND subject_id=?
                     AND resolved_at IS NULL""",
                (utc_now(), batch_id),
            )

        async def archive_evidence() -> None:
            commissioner = self.bot.get_cog("CommissionerCog")
            if not commissioner or not hasattr(
                commissioner, "auto_archive_approved_evidence"
            ):
                raise RuntimeError("Commissioner evidence archive is unavailable.")
            archived, failed = await commissioner.auto_archive_approved_evidence(
                guild_id,
                limit=10,
                stat_batch_id=batch_id,
            )
            outstanding = await self.bot.db.fetchone(
                """SELECT COUNT(*) AS total FROM competition_evidence
                   WHERE guild_id=? AND stat_batch_id=?
                     AND state IN ('APPROVED','APPLIED')
                     AND archive_message_id IS NULL""",
                (guild_id, batch_id),
            )
            if failed or int(outstanding["total"] or 0):
                raise RuntimeError(
                    f"Evidence archive incomplete; archived={archived}, "
                    f"failed={failed}."
                )

        async def refresh_checklist() -> None:
            automation = self.bot.get_cog("AutomationCog")
            if not automation:
                raise RuntimeError("Tournament checklist service is unavailable.")
            await automation.refresh_tournament_checklist(tournament_id)

        async def refresh_live_center() -> None:
            live_center = self.bot.get_cog("LiveCenterCog")
            if not live_center:
                raise RuntimeError("Live Match Center service is unavailable.")
            await live_center._refresh(tournament_id)

        await attempt("queue", resolve_queue)
        await attempt("archive", archive_evidence)
        await attempt("checklist", refresh_checklist)
        await attempt("live_center", refresh_live_center)

        try:
            await self.bot.db.audit(
                guild_id,
                actor_id,
                "automation.post_approval_sync",
                (
                    f"batch={batch_id};match={match_id};"
                    f"tournament={tournament_id};results={results}"
                ),
            )
        except Exception:
            LOGGER.exception(
                "Could not audit post-approval sync for stat batch %s",
                batch_id,
            )
        return results

    async def reverse_batch_data(
        self,
        batch_id: int,
        guild_id: int,
        actor_id: int,
        reason: str,
    ) -> tuple[bool, str]:
        if len(reason.strip()) < 10:
            return False, "Provide a clear reason of at least 10 characters."
        batch_preview = await self.bot.db.fetchone(
            """SELECT tournament_id FROM stat_scan_batches
               WHERE id=? AND guild_id=? AND status='approved'""",
            (batch_id, guild_id),
        )
        if not batch_preview:
            return False, "That stat batch is not currently approved."
        weights = await self._weights(
            guild_id, batch_preview["tournament_id"]
        )
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                batch = await (
                    await db.execute(
                        """SELECT * FROM stat_scan_batches
                           WHERE id=? AND guild_id=? AND status='approved'""",
                        (batch_id, guild_id),
                    )
                ).fetchone()
                if not batch:
                    await db.rollback()
                    return False, "That stat batch is not currently approved."
                active_apply = await (
                    await db.execute(
                        """SELECT a.operation_key
                           FROM application_idempotency a
                           WHERE a.guild_id=?
                             AND a.operation_type='PLAYER_STATS_APPROVAL'
                             AND a.entity_type='stat_batch'
                             AND a.entity_id=? AND a.status='APPLIED'
                           ORDER BY a.completed_at DESC,a.created_at DESC
                           LIMIT 1""",
                        (guild_id, batch_id),
                    )
                ).fetchone()
                if not active_apply:
                    await db.rollback()
                    return False, (
                        "No active stat application was found for this approved "
                        "batch. Staff review is required."
                    )
                reverse_count = await (
                    await db.execute(
                        """SELECT COUNT(*) AS reversals
                           FROM application_idempotency
                           WHERE guild_id=?
                             AND operation_type='PLAYER_STATS_REVERSAL'
                             AND entity_type='stat_batch' AND entity_id=?""",
                        (guild_id, batch_id),
                    )
                ).fetchone()
                operation_key = (
                    f"stat_batch:{batch_id}:reverse:"
                    f"v{int(reverse_count['reversals'] or 0) + 1}"
                )
                reversal_cursor = await db.execute(
                    """INSERT INTO stat_ledger_entries(
                       guild_id,tournament_id,match_id,user_id,team_id,
                       source_type,source_id,source_row_id,entry_type,
                       reverses_entry_id,participation_delta,goals_delta,
                       assists_delta,interceptions_delta,saves_delta,mvps_delta,
                       operation_key,actor_id,reason,created_at)
                       SELECT guild_id,tournament_id,match_id,user_id,team_id,
                              source_type,source_id,source_row_id,'REVERSE',id,
                              -participation_delta,-goals_delta,-assists_delta,
                              -interceptions_delta,-saves_delta,-mvps_delta,
                              ?,?,?,?
                       FROM stat_ledger_entries original
                       WHERE source_type='stat_batch' AND source_id=?
                         AND entry_type='APPLY'
                         AND operation_key=?
                         AND NOT EXISTS (
                           SELECT 1 FROM stat_ledger_entries reversal
                           WHERE reversal.reverses_entry_id=original.id
                         )""",
                    (
                        operation_key, actor_id, reason[:1000], utc_now(),
                        batch_id, active_apply["operation_key"],
                    ),
                )
                if reversal_cursor.rowcount <= 0:
                    raise RuntimeError(
                        "No reversible ledger rows were found. Nothing changed."
                    )
                await self._rebuild_match_from_ledger(
                    db, guild_id, batch["match_id"]
                )
                await self._rebuild_event_totals_in_transaction(
                    db,
                    guild_id,
                    batch["tournament_id"],
                    actor_id,
                    weights,
                )
                await db.execute(
                    """UPDATE stat_scan_batches SET status='reversed',
                       reviewed_by=?,review_note=?,reviewed_at=?
                       WHERE id=?""",
                    (actor_id, reason[:500], utc_now(), batch_id),
                )
                await db.execute(
                    """UPDATE application_idempotency
                       SET status='REVERSED',reversed_at=?
                       WHERE operation_key=?""",
                    (utc_now(), active_apply["operation_key"]),
                )
                await db.execute(
                    """INSERT INTO application_idempotency(
                       operation_key,guild_id,operation_type,entity_type,
                       entity_id,status,result_payload,actor_id,created_at,
                       completed_at)
                       VALUES(?,?, 'PLAYER_STATS_REVERSAL','stat_batch',?,
                              'APPLIED',?, ?,?,?)""",
                    (
                        operation_key, guild_id, batch_id,
                        json.dumps({"reason": reason[:1000]}),
                        actor_id, utc_now(), utc_now(),
                    ),
                )
                await db.execute(
                    """UPDATE competition_evidence
                       SET state='NEEDS_REVIEW',
                           quarantine_reasons='["INCOMPLETE_PACKAGE"]',
                           updated_at=? WHERE stat_batch_id=?
                         AND state NOT IN ('DUPLICATE','REJECTED','VOID')""",
                    (utc_now(), batch_id),
                )
                await db.execute(
                    """INSERT INTO audit_log(
                       guild_id,actor_id,action,details,created_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        guild_id, actor_id, "stat_scan.approval_reversed",
                        f"batch={batch_id};reason={reason[:300]}", utc_now(),
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        return True, "↩️ Approval undone. Evidence and history were preserved."

    @scan.command(
        name="undo-approval",
        description="Undo one approved stat batch without deleting its history.",
    )
    async def undo_approval(
        self,
        interaction: discord.Interaction,
        batch_id: int,
        reason: str,
        confirmation: str,
    ) -> None:
        if not await require_staff(interaction):
            return
        if confirmation.strip().upper() != f"UNDO BATCH {batch_id}":
            await interaction.response.send_message(
                f"Confirmation must be `UNDO BATCH {batch_id}`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await self.reverse_batch_data(
            batch_id, interaction.guild_id, interaction.user.id, reason
        )
        await interaction.followup.send(message, ephemeral=True)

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

