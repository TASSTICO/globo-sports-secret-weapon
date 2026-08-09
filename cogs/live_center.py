from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from pathlib import Path
import re
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_match_participant, require_staff, serialized
from config import settings
from database import utc_now
from server_architecture import channel_id

DEFAULT_MATCH_REVIEW_CHANNEL_ID = channel_id("commissioner_review")
MATCH_RESULTS_CHANNEL_ID = channel_id("submit_results")
DEFAULT_MATCH_LOG_CHANNEL_ID = channel_id("commissioner_review")
AUTO_LIVE_EVENT_ID = 1
AUTO_LIVE_CHANNEL_ID = channel_id("live_match_center")
LIVE_HISTORY_FORUM_ID = channel_id("rankings_library")
LIVE_HISTORY_COVER = (
    Path(__file__).resolve().parent.parent
    / "assets"
    / "forum-covers"
    / "top25-rankings-library.png"
)
AUTO_LIVE_PUBLISH_AT = datetime(
    2026, 7, 24, 21, 0, tzinfo=ZoneInfo("America/New_York")
)
AUTO_LIVE_ACTION = "live_center_auto_publish_2026_07_24_2100"


class ScoreboardReviewView(discord.ui.View):
    def __init__(self, cog: "LiveCenterCog", submission_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.submission_id = submission_id
        approve = discord.ui.Button(
            label="Approve Complete Match", emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id=f"globo:scoreboard:approve:{submission_id}",
        )
        reject = discord.ui.Button(
            label="Reject", emoji="❌",
            style=discord.ButtonStyle.danger,
            custom_id=f"globo:scoreboard:reject:{submission_id}",
        )
        correct = discord.ui.Button(
            label="Correct Score", emoji="✏️",
            style=discord.ButtonStyle.primary,
            custom_id=f"globo:scoreboard:correct:{submission_id}",
        )
        void = discord.ui.Button(
            label="Undo / Void", emoji="↩️",
            style=discord.ButtonStyle.secondary,
            custom_id=f"globo:scoreboard:void:{submission_id}",
        )
        approve.callback = self.approve
        reject.callback = self.reject
        correct.callback = self.correct
        void.callback = self.void
        self.add_item(approve)
        self.add_item(reject)
        self.add_item(correct)
        self.add_item(void)

    async def approve(self, interaction: discord.Interaction):
        await self.cog.button_approve_complete(interaction, self.submission_id)

    async def reject(self, interaction: discord.Interaction):
        await self.cog.button_review(interaction, self.submission_id, "reject")

    async def correct(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.send_modal(
            ScoreCorrectionModal(self.cog, self.submission_id)
        )

    async def void(self, interaction: discord.Interaction):
        await self.cog.button_void(interaction, self.submission_id)


class ScoreCorrectionModal(discord.ui.Modal, title="Correct Match Result"):
    team1_score = discord.ui.TextInput(
        label="First team wins", placeholder="Example: 2", max_length=2
    )
    team2_score = discord.ui.TextInput(
        label="Second team wins", placeholder="Example: 1", max_length=2
    )
    reason = discord.ui.TextInput(
        label="Reason", placeholder="What was corrected?", max_length=300
    )

    def __init__(self, cog: "LiveCenterCog", submission_id: int):
        super().__init__()
        self.cog = cog
        self.submission_id = submission_id

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        try:
            first, second = int(self.team1_score.value), int(self.team2_score.value)
        except ValueError:
            await interaction.response.send_message(
                "Scores must be whole numbers.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await self.cog.correct_submission(
            self.submission_id,
            interaction.user.id,
            first,
            second,
            self.reason.value,
        )
        if success and interaction.message:
            try:
                await interaction.message.edit(
                    embed=await self.cog.review_ticket_embed(self.submission_id),
                    view=ScoreboardReviewView(self.cog, self.submission_id),
                )
            except discord.HTTPException:
                pass
        await interaction.followup.send(message, ephemeral=True)


class LiveCenterCog(commands.Cog):
    live = app_commands.Group(name="live", description="Live matches and scoreboard review.")
    TEAM_EMOJIS = {
        "A": "🟥",
        "B": "🟦",
        "C": "🟨",
        "D": "🟩",
        "E": "🟪",
        "F": "🟧",
    }

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._review_lock = asyncio.Lock()
        self._live_refresh_last: dict[int, datetime] = {}
        self._live_refresh_tasks: dict[int, asyncio.Task] = {}
        self._live_refresh_min_seconds = 45
        if hasattr(bot, "wait_until_ready"):
            self.auto_publish_monitor.start()
            self.board_refresh_monitor.start()

    def cog_unload(self) -> None:
        self.auto_publish_monitor.cancel()
        self.board_refresh_monitor.cancel()

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            "SELECT id FROM scoreboard_submissions WHERE status!='voided'"
        )
        for row in rows:
            self.bot.add_view(ScoreboardReviewView(self, row["id"]))

    async def _match(self, match_id: int):
        return await self.bot.db.fetchone(
            """SELECT m.*,a.name team1_name,b.name team2_name FROM matches m
               JOIN teams a ON a.id=m.team1_id JOIN teams b ON b.id=m.team2_id WHERE m.id=?""", (match_id,))

    @classmethod
    def _team_display(cls, name: str) -> str:
        """Apply the official tournament color without duplicating an emoji."""
        clean_name = name.strip()
        match = re.match(r"(?i)^team\s+([A-F])(?:\b|\s*[-—])", clean_name)
        if not match:
            return f"⚽ {clean_name}"
        emoji = cls.TEAM_EMOJIS[match.group(1).upper()]
        if clean_name.startswith(tuple(cls.TEAM_EMOJIS.values())):
            return clean_name
        return f"{emoji} {clean_name}"

    async def _embed(self, tournament_id: int) -> discord.Embed:
        tournament = await self.bot.db.fetchone(
            "SELECT name,best_of,status FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        matches = await self.bot.db.fetchall(
            """SELECT m.*,a.name team1_name,b.name team2_name FROM matches m
               JOIN teams a ON a.id=m.team1_id JOIN teams b ON b.id=m.team2_id
               WHERE m.tournament_id=?
               ORDER BY m.round_number,m.schedule_order,m.id LIMIT 25""",
            (tournament_id,),
        )
        title = tournament["name"] if tournament else f"Event {tournament_id}"
        best_of = tournament["best_of"] if tournament else 3
        live_count = sum(row["status"] == "live" for row in matches)
        review_count = sum(row["status"] == "reported" for row in matches)
        final_count = sum(
            row["status"] in ("approved", "completed") for row in matches
        )
        embed = discord.Embed(
            title="📡 GLOBO SPORTS — LIVE MATCH CENTER",
            description=(
                f"🏆 **{title}**\n"
                f"⚔️ **ALL MATCHES — BEST OF {best_of}**\n\n"
                "Scores and match states update here automatically after "
                "captain reports and staff approval."
            ),
            color=discord.Color.red() if live_count else discord.Color.gold(),
        )
        embed.add_field(
            name="📊 Event Status",
            value=(
                f"🔴 Live: **{live_count}**  •  "
                f"🟠 Review: **{review_count}**  •  "
                f"✅ Final: **{final_count}/{len(matches)}**"
            ),
            inline=False,
        )
        if not matches:
            embed.add_field(
                name="🗓️ Schedule",
                value="No matches have been generated for this event yet.",
                inline=False,
            )
        else:
            status_display = {
                "scheduled": ("⚪", "SCHEDULED"),
                "live": ("🔴", "LIVE"),
                "reported": ("🟠", "AWAITING STAFF APPROVAL"),
                "approved": ("✅", "FINAL"),
                "completed": ("✅", "FINAL"),
                "cancelled": ("⚫", "CANCELLED"),
                "voided": ("↩️", "VOIDED"),
            }
            rounds: dict[int, list[str]] = {}
            for match in matches:
                emoji, label = status_display.get(
                    match["status"], ("🔵", str(match["status"]).upper())
                )
                score = (
                    "vs"
                    if match["team1_score"] is None
                    else f"**{match['team1_score']}–{match['team2_score']}**"
                )
                rounds.setdefault(match["round_number"] or 0, []).append(
                    f"{emoji} **Match {match['id']}** · {label}\n"
                    f"{self._team_display(match['team1_name'])} {score} "
                    f"{self._team_display(match['team2_name'])}"
                )
            for round_number, lines in rounds.items():
                round_title = (
                    f"⚽ ROUND {round_number}" if round_number else "⚽ MATCHES"
                )
                embed.add_field(
                    name=round_title,
                    value="\n\n".join(lines)[:1024],
                    inline=False,
                )
        embed.set_footer(
            text=f"Globo Sports • Event ID {tournament_id} • Updated {utc_now()}"
        )
        return embed

    async def _has_live_matches(self, tournament_id: int) -> bool:
        row = await self.bot.db.fetchone(
            """SELECT 1 FROM matches
               WHERE tournament_id=? AND status='live' LIMIT 1""",
            (tournament_id,),
        )
        return bool(row)

    async def _clear_public_live_board(self, tournament_id: int) -> bool:
        row = await self.bot.db.fetchone(
            "SELECT * FROM live_match_centers WHERE tournament_id=?",
            (tournament_id,),
        )
        if not row or not row["channel_id"] or not row["message_id"]:
            return False
        if int(row["channel_id"]) != AUTO_LIVE_CHANNEL_ID:
            return False
        channel = self.bot.get_channel(int(row["channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(row["channel_id"]))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if isinstance(channel, discord.TextChannel):
            try:
                message = await channel.fetch_message(int(row["message_id"]))
                try:
                    await message.unpin(reason="No live Globo Sports matches remain.")
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
                if self.bot.user and message.author.id == self.bot.user.id:
                    await message.delete()
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException):
                return False
        await self.bot.db.execute(
            """UPDATE live_match_centers
               SET channel_id=NULL,message_id=NULL,updated_at=?
               WHERE tournament_id=?""",
            (utc_now(), tournament_id),
        )
        return True

    async def publish_or_refresh(
        self, tournament_id: int, channel: discord.TextChannel
    ) -> tuple[discord.Message, bool]:
        if (
            channel.id == AUTO_LIVE_CHANNEL_ID
            and not await self._has_live_matches(tournament_id)
        ):
            await self._clear_public_live_board(tournament_id)
            raise RuntimeError(
                "No live matches are active, so the Live Match Center was not posted."
            )
        await self._archive_previous_live_boards(tournament_id, channel)
        row = await self.bot.db.fetchone(
            "SELECT * FROM live_match_centers WHERE tournament_id=?",
            (tournament_id,),
        )
        message = None
        if row and row["channel_id"] == channel.id and row["message_id"]:
            try:
                message = await channel.fetch_message(row["message_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        created = message is None
        if message:
            await message.edit(embed=await self._embed(tournament_id))
        else:
            message = await channel.send(embed=await self._embed(tournament_id))
            try:
                await message.pin(reason="Official Globo Sports live match center")
            except (discord.Forbidden, discord.HTTPException):
                pass
        await self.bot.db.execute(
            """INSERT INTO live_match_centers(
                   tournament_id,channel_id,message_id,updated_at
               ) VALUES(?,?,?,?)
               ON CONFLICT(tournament_id) DO UPDATE SET
                   channel_id=excluded.channel_id,
                   message_id=excluded.message_id,
                   updated_at=excluded.updated_at""",
            (tournament_id, channel.id, message.id, utc_now()),
        )
        return message, created

    async def _archive_previous_live_boards(
        self,
        tournament_id: int,
        live_channel: discord.TextChannel,
    ) -> int:
        """Archive verified snapshots before removing superseded live boards."""
        rows = await self.bot.db.fetchall(
            """SELECT l.*,t.name tournament_name,t.guild_id
               FROM live_match_centers l
               JOIN tournaments t ON t.id=l.tournament_id
               WHERE l.channel_id=? AND l.message_id IS NOT NULL
                 AND l.tournament_id<>?
               ORDER BY l.tournament_id""",
            (live_channel.id, tournament_id),
        )
        if not rows:
            return 0
        destination = live_channel.guild.get_channel(LIVE_HISTORY_FORUM_ID)
        if destination is None:
            try:
                destination = await live_channel.guild.fetch_channel(
                    LIVE_HISTORY_FORUM_ID
                )
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                destination = None
        if not isinstance(destination, discord.ForumChannel):
            raise RuntimeError(
                "The Rankings Archive forum is unavailable; the previous "
                "live board was preserved."
            )

        archived_count = 0
        for row in rows:
            setting_key = f"live_board_archive_thread_{row['tournament_id']}"
            archived_thread_id = await self.bot.db.get_setting(
                row["guild_id"],
                setting_key,
            )
            archived_thread = None
            if archived_thread_id and archived_thread_id.isdigit():
                try:
                    archived_thread = await live_channel.guild.fetch_channel(
                        int(archived_thread_id)
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    archived_thread = None
            try:
                source = await live_channel.fetch_message(int(row["message_id"]))
            except discord.NotFound:
                await self.bot.db.execute(
                    """UPDATE live_match_centers
                       SET channel_id=NULL,message_id=NULL,updated_at=?
                       WHERE tournament_id=?""",
                    (utc_now(), row["tournament_id"]),
                )
                continue
            except (discord.Forbidden, discord.HTTPException) as exc:
                raise RuntimeError(
                    "The previous live board could not be read and was preserved."
                ) from exc

            if archived_thread is None:
                if not source.embeds:
                    raise RuntimeError(
                        "The previous live board has no embed and was preserved."
                    )
                snapshot = discord.Embed.from_dict(source.embeds[0].to_dict())
                snapshot.title = (
                    f"📚 {row['tournament_name']} — FINAL LIVE BOARD"
                )
                snapshot.add_field(
                    name="📁 Permanent Event Snapshot",
                    value=(
                        "Archived automatically when the next event’s live "
                        "scoreboard was published."
                    ),
                    inline=False,
                )
                snapshot.set_footer(
                    text=(
                        f"Globo Sports • Event ID {row['tournament_id']} • "
                        f"Archived {utc_now()}"
                    )
                )
                options: dict[str, object] = {
                    "name": (
                        f"📚 {row['tournament_name']} — Live Board Archive"
                    )[:100],
                    "embed": snapshot,
                    "reason": "Automatic Globo Sports live-board rollover",
                }
                if LIVE_HISTORY_COVER.is_file():
                    snapshot.set_image(
                        url="attachment://top25-rankings-library.png"
                    )
                    options["file"] = discord.File(
                        LIVE_HISTORY_COVER,
                        filename="top25-rankings-library.png",
                        description=(
                            f"{row['tournament_name']} final live board archive."
                        ),
                    )
                created = await destination.create_thread(**options)
                archived_thread = created.thread
                if not created.message.embeds:
                    try:
                        await archived_thread.delete()
                    except (discord.Forbidden, discord.HTTPException):
                        pass
                    raise RuntimeError(
                        "The archived board could not be verified; the live "
                        "source was preserved."
                    )
                await self.bot.db.set_setting(
                    row["guild_id"],
                    setting_key,
                    str(archived_thread.id),
                )

            try:
                await source.unpin(reason="Moved to permanent event archive")
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                pass
            try:
                if not self.bot.user or source.author.id != self.bot.user.id:
                    raise RuntimeError(
                        "The previous live board was not authored by this bot."
                    )
                await source.delete()
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException) as exc:
                raise RuntimeError(
                    "The board was archived, but its old live message could "
                    "not be removed."
                ) from exc
            await self.bot.db.execute(
                """UPDATE live_match_centers
                   SET channel_id=NULL,message_id=NULL,updated_at=?
                   WHERE tournament_id=?""",
                (utc_now(), row["tournament_id"]),
            )
            await self.bot.db.audit(
                row["guild_id"],
                self.bot.user.id if self.bot.user else 0,
                "live_center.board_archived",
                (
                    f"event={row['tournament_id']};"
                    f"thread={archived_thread.id};"
                    f"source_message={row['message_id']}"
                ),
            )
            archived_count += 1
        return archived_count

    async def _refresh(self, tournament_id: int, *, force: bool = False) -> None:
        now = datetime.now()
        last = self._live_refresh_last.get(tournament_id)
        if (
            not force
            and last
            and (now - last).total_seconds() < self._live_refresh_min_seconds
        ):
            task = self._live_refresh_tasks.get(tournament_id)
            if not task or task.done():
                delay = max(
                    1,
                    self._live_refresh_min_seconds
                    - int((now - last).total_seconds()),
                )
                self._live_refresh_tasks[tournament_id] = self.bot.loop.create_task(
                    self._refresh_after_delay(tournament_id, delay)
                )
            return
        row = await self.bot.db.fetchone("SELECT * FROM live_match_centers WHERE tournament_id=?", (tournament_id,))
        if not row or not row["channel_id"] or not row["message_id"]:
            return
        if (
            int(row["channel_id"]) == AUTO_LIVE_CHANNEL_ID
            and not await self._has_live_matches(tournament_id)
        ):
            await self._clear_public_live_board(tournament_id)
            return
        channel = self.bot.get_channel(row["channel_id"])
        if channel:
            try:
                message = await channel.fetch_message(row["message_id"])
                await message.edit(embed=await self._embed(tournament_id))
                self._live_refresh_last[tournament_id] = datetime.now()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

    async def _refresh_after_delay(self, tournament_id: int, delay: int) -> None:
        await asyncio.sleep(delay)
        await self._refresh(tournament_id, force=True)

    @live.command(name="post", description="Post or replace an event's live match center.")
    async def post(self, interaction: discord.Interaction, tournament_id: int,
                   channel: discord.TextChannel | None = None):
        if not await require_staff(interaction):
            return
        target = channel
        if target is None and tournament_id == AUTO_LIVE_EVENT_ID:
            configured = self.bot.get_channel(AUTO_LIVE_CHANNEL_ID)
            if isinstance(configured, discord.TextChannel):
                target = configured
        target = target or interaction.channel
        await interaction.response.defer(ephemeral=True)
        try:
            message, created = await self.publish_or_refresh(tournament_id, target)
        except RuntimeError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        verb = "posted" if created else "refreshed"
        await interaction.followup.send(
            f"Live center {verb}: {message.jump_url}", ephemeral=True
        )

    @tasks.loop(minutes=1)
    async def auto_publish_monitor(self) -> None:
        if datetime.now(ZoneInfo("America/New_York")) < AUTO_LIVE_PUBLISH_AT:
            return
        done = await self.bot.db.fetchone(
            "SELECT 1 FROM automation_state WHERE tournament_id=? AND action=?",
            (AUTO_LIVE_EVENT_ID, AUTO_LIVE_ACTION),
        )
        if done:
            return
        channel = self.bot.get_channel(AUTO_LIVE_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            logging.warning(
                "Live center auto-publish waiting for channel %s",
                AUTO_LIVE_CHANNEL_ID,
            )
            return
        try:
            if not await self._has_live_matches(AUTO_LIVE_EVENT_ID):
                await self._clear_public_live_board(AUTO_LIVE_EVENT_ID)
                return
            message, _ = await self.publish_or_refresh(
                AUTO_LIVE_EVENT_ID, channel
            )
            await self.bot.db.execute(
                """INSERT OR IGNORE INTO automation_state(
                       tournament_id,action,executed_at
                   ) VALUES(?,?,?)""",
                (AUTO_LIVE_EVENT_ID, AUTO_LIVE_ACTION, utc_now()),
            )
            await self.bot.db.audit(
                channel.guild.id,
                self.bot.user.id if self.bot.user else 0,
                "live_center.auto_publish",
                f"event={AUTO_LIVE_EVENT_ID};message={message.id}",
            )
        except Exception:
            logging.exception("Live center auto-publish failed; will retry")

    @auto_publish_monitor.before_loop
    async def before_auto_publish_monitor(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=1)
    async def board_refresh_monitor(self) -> None:
        try:
            rows = await self.bot.db.fetchall(
                """SELECT tournament_id FROM live_match_centers
                   WHERE channel_id IS NOT NULL AND message_id IS NOT NULL"""
            )
        except Exception:
            logging.exception(
                "Live board refresh query failed; it will retry next cycle."
            )
            return
        for row in rows:
            try:
                await self._refresh(row["tournament_id"])
            except Exception:
                logging.exception(
                    "Live board refresh failed for tournament %s; "
                    "other boards will continue.",
                    row["tournament_id"],
                )

    @board_refresh_monitor.before_loop
    async def before_board_refresh_monitor(self) -> None:
        await self.bot.wait_until_ready()

    @live.command(name="start", description="Mark a scheduled match live.")
    async def start(self, interaction: discord.Interaction, match_id: int):
        if not await require_staff(interaction):
            return
        match = await self._match(match_id)
        if not match or match["status"] not in ("scheduled", "reported"):
            await interaction.response.send_message("Match is not startable.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE matches SET status='live' WHERE id=?", (match_id,))
        await self.bot.db.execute("INSERT INTO match_events(match_id,event_type,actor_id,created_at) VALUES(?,'started',?,?)",
                                  (match_id, interaction.user.id, utc_now()))
        await self._refresh(match["tournament_id"])
        await interaction.response.send_message(f"Match `{match_id}` is live.")

    @live.command(name="score", description="Update the provisional score of a live match.")
    async def score(self, interaction: discord.Interaction, match_id: int,
                    team1_score: app_commands.Range[int, 0, 99], team2_score: app_commands.Range[int, 0, 99]):
        if not await require_match_participant(interaction, match_id):
            return
        match = await self._match(match_id)
        if not match or match["status"] != "live":
            await interaction.response.send_message("That match is not live.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE matches SET team1_score=?,team2_score=? WHERE id=?",
                                  (team1_score, team2_score, match_id))
        await self.bot.db.execute(
            "INSERT INTO match_events(match_id,event_type,actor_id,payload,created_at) VALUES(?,'score_update',?,?,?)",
            (match_id, interaction.user.id, json.dumps([team1_score, team2_score]), utc_now()),
        )
        await self._refresh(match["tournament_id"])
        await interaction.response.send_message("Live score updated.", ephemeral=True)

    async def _extract_score(self, attachment_url: str, team1: str, team2: str) -> tuple[int | None, int | None, float, str]:
        if not settings.openai_api_key:
            return None, None, 0.0, "Vision API is not configured"
        from openai import AsyncOpenAI
        client = AsyncOpenAI(
            api_key=settings.openai_api_key,
            timeout=60.0,
            max_retries=2,
        )
        response = await client.responses.create(
            model=settings.openai_vision_model,
            input=[{"role": "user", "content": [
                {
                    "type": "input_text",
                    "text": (
                        f"Read the final series scoreboard for {team1} vs {team2}. "
                        "Match each score to the named team; do not assume left-to-right "
                        "order when labels show otherwise. Never infer an obscured digit. "
                        "Return only JSON: {\"team1_score\": integer, "
                        "\"team2_score\": integer, \"confidence\": 0..1}."
                    ),
                },
                {
                    "type": "input_image",
                    "image_url": attachment_url,
                    "detail": "high",
                },
            ]}],
        )
        raw = response.output_text
        match = re.search(r"\{.*\}", raw, re.S)
        data = json.loads(match.group(0) if match else raw)
        first = int(data["team1_score"])
        second = int(data["team2_score"])
        confidence = min(1.0, max(0.0, float(data.get("confidence", 0))))
        if min(first, second) < 0 or max(first, second) > 99:
            raise ValueError("Extracted score is outside the allowed range")
        return first, second, confidence, raw

    async def ingest_result_images(
        self,
        match,
        submitted_by: int,
        image_urls: list[str],
        source_message_id: int,
        caption_context: str = "",
    ) -> tuple[int, int | None, int | None, float]:
        """Create one idempotent, staff-reviewed series result from game images."""
        existing = await self.bot.db.fetchone(
            "SELECT id,extracted_team1_score,extracted_team2_score,confidence "
            "FROM scoreboard_submissions WHERE source_message_id=?",
            (source_message_id,),
        )
        if existing:
            return (
                existing["id"],
                existing["extracted_team1_score"],
                existing["extracted_team2_score"],
                existing["confidence"],
            )
        canonical = await self.bot.db.fetchone(
            """SELECT id,extracted_team1_score,extracted_team2_score,confidence
               FROM scoreboard_submissions
               WHERE match_id=? AND status IN ('pending','approved')
               AND extracted_team1_score IS NOT NULL
               AND extracted_team2_score IS NOT NULL
               ORDER BY confidence DESC,id LIMIT 1""",
            (match["id"],),
        )
        if canonical:
            return (
                canonical["id"],
                canonical["extracted_team1_score"],
                canonical["extracted_team2_score"],
                canonical["confidence"],
            )
        first = second = None
        confidence = 0.0
        raw = "Vision API is not configured"
        score_hint = re.search(r"(?<!\d)([0-2])\s*[-–]\s*([0-2])(?!\d)", caption_context)
        if score_hint:
            hinted_first, hinted_second = int(score_hint.group(1)), int(score_hint.group(2))
            caption_key = " ".join(
                re.sub(r"[^a-z0-9]+", " ", caption_context.casefold()).split()
            )
            first_alias = " ".join(
                re.sub(
                    r"[^a-z0-9]+", " ",
                    match["team1_name"].split("—")[-1].split("-")[-1].casefold(),
                ).split()
            )
            second_alias = " ".join(
                re.sub(
                    r"[^a-z0-9]+", " ",
                    match["team2_name"].split("—")[-1].split("-")[-1].casefold(),
                ).split()
            )
            first_at = caption_key.find(first_alias)
            second_at = caption_key.find(second_alias)
            first_winner = bool(re.search(
                rf"\b{re.escape(first_alias)}\b.{{0,35}}\b(?:win|wins|takes)\b",
                caption_key,
            )) or bool(re.search(
                rf"{score_hint.group(0)}.{{0,25}}\b{re.escape(first_alias)}(?:s)?\b",
                caption_key,
            ))
            second_winner = bool(re.search(
                rf"\b{re.escape(second_alias)}\b.{{0,35}}\b(?:win|wins|takes)\b",
                caption_key,
            )) or bool(re.search(
                rf"{score_hint.group(0)}.{{0,25}}\b{re.escape(second_alias)}(?:s)?\b",
                caption_key,
            ))
            high, low = max(hinted_first, hinted_second), min(
                hinted_first, hinted_second
            )
            if first_winner != second_winner:
                first, second = (
                    (high, low) if first_winner else (low, high)
                )
            elif first_at >= 0 and second_at >= 0:
                if first_at < second_at:
                    first, second = hinted_first, hinted_second
                else:
                    first, second = hinted_second, hinted_first
            if first is not None and second is not None:
                confidence = 0.98
                raw = f"Caption-derived score: {caption_context[:1000]}"
        if settings.openai_api_key and first is None:
            try:
                from openai import AsyncOpenAI
                content = [{
                    "type": "input_text",
                    "text": (
                        f"These are individual game result screenshots for the Best-of-"
                        f"{match['best_of']} series {match['team1_name']} vs "
                        f"{match['team2_name']}. Determine the winner of each supplied "
                        "game from the visible final score. HOME/AWAY may replace official "
                        "team names, so use the visible player names and the supplied team "
                        "matchup. Do not count duplicate screenshots. Return only JSON: "
                        "{\"team1_wins\":integer,\"team2_wins\":integer,"
                        "\"games_read\":integer,\"confidence\":0..1}. Never guess an "
                        "obscured score."
                    ),
                }]
                content.extend(
                    {"type": "input_image", "image_url": url, "detail": "high"}
                    for url in image_urls
                )
                client = AsyncOpenAI(
                    api_key=settings.openai_api_key, timeout=90.0, max_retries=2
                )
                response = await client.responses.create(
                    model=settings.openai_vision_model,
                    input=[{"role": "user", "content": content}],
                )
                raw = response.output_text
                found = re.search(r"\{.*\}", raw, re.S)
                data = json.loads(found.group(0) if found else raw)
                first = int(data["team1_wins"])
                second = int(data["team2_wins"])
                confidence = min(
                    1.0, max(0.0, float(data.get("confidence", 0) or 0))
                )
                wins_needed = match["best_of"] // 2 + 1
                if (
                    min(first, second) < 0
                    or max(first, second) != wins_needed
                    or first == second
                ):
                    raise ValueError("Images do not show a completed valid series")
            except Exception as exc:
                first = second = None
                confidence = 0.0
                raw = f"Extraction failed: {type(exc).__name__}: {exc}"
        if first is None or second is None:
            return 0, None, None, 0.0
        submission_id = await self.bot.db.execute(
            """INSERT INTO scoreboard_submissions(
               match_id,submitted_by,attachment_url,extracted_team1_score,
               extracted_team2_score,confidence,raw_result,status,created_at,
               source_message_id)
               VALUES(?,?,?,?,?,?,?,'pending',?,?)""",
            (
                match["id"], submitted_by, image_urls[0], first, second,
                confidence, raw[:4000], utc_now(), source_message_id,
            ),
        )
        await self.bot.db.execute(
            """UPDATE matches SET status='reported',reported_by=?,
               screenshot_url=? WHERE id=?
               AND status NOT IN ('completed','approved')""",
            (submitted_by, image_urls[0], match["id"]),
        )
        await self._refresh(match["tournament_id"])
        await self.post_review_ticket(submission_id)
        return submission_id, first, second, confidence

    async def review_ticket_row(self, submission_id: int):
        return await self.bot.db.fetchone(
            """SELECT s.*,m.best_of,m.tournament_id,t.guild_id,
                      a.name team1_name,b.name team2_name
               FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id
               JOIN tournaments t ON t.id=m.tournament_id
               JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id
               WHERE s.id=?""",
            (submission_id,),
        )

    async def review_ticket_embed(self, submission_id: int) -> discord.Embed:
        row = await self.review_ticket_row(submission_id)
        if not row:
            return discord.Embed(
                title="Submission unavailable", color=discord.Color.red()
            )
        score = (
            f"{row['extracted_team1_score']}–{row['extracted_team2_score']}"
            if row["extracted_team1_score"] is not None
            and row["extracted_team2_score"] is not None
            else "Could not read automatically"
        )
        winner = None
        if (
            row["extracted_team1_score"] is not None
            and row["extracted_team2_score"] is not None
            and row["extracted_team1_score"] != row["extracted_team2_score"]
        ):
            winner = (
                row["team1_name"]
                if row["extracted_team1_score"] > row["extracted_team2_score"]
                else row["team2_name"]
            )
        colors = {
            "pending": discord.Color.orange(),
            "approved": discord.Color.green(),
            "rejected": discord.Color.red(),
            "voided": discord.Color.dark_grey(),
        }
        embed = discord.Embed(
            title=f"🧾 Match {row['match_id']} — {row['status'].upper()}",
            description=(
                f"**{row['team1_name']}** vs **{row['team2_name']}**\n"
                f"🏆 Winner: **{winner or 'Needs staff correction'}**\n"
                f"Series result: **{score}**\n"
                f"Confidence: **"
                f"{f'{row['confidence']:.0%}' if row['confidence'] > 0 else 'Manual correction required'}"
                f"**\n"
                f"Submitted by: <@{row['submitted_by']}>"
            ),
            color=colors.get(row["status"], discord.Color.orange()),
        )
        if row["review_note"]:
            embed.add_field(name="Staff Note", value=row["review_note"], inline=False)
        embed.set_image(url=row["attachment_url"])
        embed.set_footer(
            text=f"Submission #{submission_id} • Every decision is audit logged"
        )
        return embed

    async def post_review_ticket(self, submission_id: int) -> str | None:
        row = await self.review_ticket_row(submission_id)
        if not row:
            return None
        configured = await self.bot.db.get_setting(
            row["guild_id"], "match_review_channel_id"
        )
        channel_id = int(configured) if configured else DEFAULT_MATCH_REVIEW_CHANNEL_ID
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        embed = await self.review_ticket_embed(submission_id)
        view = ScoreboardReviewView(self, submission_id)
        message = await channel.send(embed=embed, view=view)
        self.bot.add_view(view)
        return message.jump_url

    async def archive_approved_evidence(self, submission_id: int) -> None:
        """Re-upload accepted evidence privately before removing the original."""
        row = await self.review_ticket_row(submission_id)
        if not row or not hasattr(self.bot, "get_channel"):
            return
        configured = await self.bot.db.get_setting(
            row["guild_id"], "match_log_channel_id"
        )
        channel_id = int(configured) if configured else DEFAULT_MATCH_LOG_CHANNEL_ID
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        score = (
            f"{row['extracted_team1_score']}–{row['extracted_team2_score']}"
            if row["extracted_team1_score"] is not None
            else "staff corrected"
        )
        winner = (
            row["team1_name"]
            if row["extracted_team1_score"] > row["extracted_team2_score"]
            else row["team2_name"]
        )
        embed = discord.Embed(
            title=f"✅ Match {row['match_id']} — Accepted Evidence",
            description=(
                f"🏆 Winner: **{winner}**\n"
                f"Series: **{row['team1_name']} {score} "
                f"{row['team2_name']}**\n"
                f"Submitted by: <@{row['submitted_by']}>\n"
                f"Approved by: <@{row['reviewed_by']}>\n"
                f"Confidence: **{row['confidence']:.0%}**"
            ),
            color=discord.Color.green(),
        )
        embed.set_footer(text=f"Submission #{submission_id} • Permanent staff match log")
        if not row["source_message_id"]:
            embed.set_image(url=row["attachment_url"])
            await channel.send(embed=embed)
            return
        source = self.bot.get_channel(MATCH_RESULTS_CHANNEL_ID)
        if source is None:
            try:
                source = await self.bot.fetch_channel(MATCH_RESULTS_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return
        try:
            original = await source.fetch_message(row["source_message_id"])
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        images = [
            item for item in original.attachments
            if (item.content_type or "").casefold().startswith("image/")
        ][:10]
        if not images:
            return
        try:
            files = [
                await item.to_file(
                    filename=(
                        f"match-{row['match_id']:02d}-game-{number}-"
                        f"{item.filename}"
                    ),
                    use_cached=True,
                )
                for number, item in enumerate(images, 1)
            ]
            archived = await channel.send(embed=embed, files=files)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return
        if len(archived.attachments) != len(images):
            return
        replacements = {
            old.url.split("?", 1)[0]: new.url
            for old, new in zip(images, archived.attachments)
        }
        batches = await self.bot.db.fetchall(
            """SELECT id,image_urls FROM stat_scan_batches
               WHERE source_message_id=?""",
            (row["source_message_id"],),
        )
        for batch in batches:
            urls = json.loads(batch["image_urls"] or "[]")
            changed = False
            for index, value in enumerate(urls):
                replacement = replacements.get(value.split("?", 1)[0])
                if replacement:
                    urls[index] = replacement
                    changed = True
            if changed:
                await self.bot.db.execute(
                    "UPDATE stat_scan_batches SET image_urls=? WHERE id=?",
                    (json.dumps(urls), batch["id"]),
                )
        for old, new in replacements.items():
            await self.bot.db.execute(
                """UPDATE processed_match_images SET attachment_url=?
                   WHERE message_id=? AND attachment_url LIKE ?""",
                (new, row["source_message_id"], f"{old}%"),
            )
        await self.bot.db.execute(
            """INSERT OR REPLACE INTO evidence_archives(
               source_message_id,guild_id,source_channel_id,
               archive_channel_id,archive_message_id,match_id,archived_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                row["source_message_id"], row["guild_id"],
                MATCH_RESULTS_CHANNEL_ID, channel.id, archived.id,
                row["match_id"], utc_now(),
            ),
        )
        await self.bot.db.execute(
            """UPDATE competition_evidence
               SET state='ARCHIVED',archive_channel_id=?,
                   archive_message_id=?,archived_at=?,updated_at=?,
                   quarantine_reasons='[]'
               WHERE source_message_id=?
                 AND state NOT IN ('DUPLICATE','REJECTED','VOID')""",
            (
                channel.id, archived.id, utc_now(), utc_now(),
                row["source_message_id"],
            ),
        )
        try:
            await original.delete(
                reason=f"Evidence safely archived as submission {submission_id}"
            )
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    @serialized("_review_lock")
    async def apply_review(
        self,
        submission_id: int,
        reviewer_id: int,
        decision: str,
        *,
        score1: int | None = None,
        score2: int | None = None,
        note: str = "",
    ) -> tuple[bool, str, int | None]:
        decision = decision.casefold()
        operation_key = (
            f"result_submission:{submission_id}:{decision}:apply:v1"
        )
        previous = await self.bot.db.fetchone(
            """SELECT result_payload FROM application_idempotency
               WHERE operation_key=? AND status='APPLIED'""",
            (operation_key,),
        )
        if previous:
            payload = json.loads(previous["result_payload"] or "{}")
            return (
                True,
                payload.get(
                    "message",
                    f"Submission `{submission_id}` was already handled.",
                ),
                payload.get("tournament_id"),
            )
        row = await self.bot.db.fetchone(
            """SELECT s.*,m.best_of,m.tournament_id,t.guild_id
               FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id
               JOIN tournaments t ON t.id=m.tournament_id
               WHERE s.id=? AND s.status='pending'""",
            (submission_id,),
        )
        if not row or decision not in {"approve", "reject"}:
            return False, "This submission was already handled or no longer exists.", None
        score1 = row["extracted_team1_score"] if score1 is None else score1
        score2 = row["extracted_team2_score"] if score2 is None else score2
        wins_needed = row["best_of"] // 2 + 1
        if decision == "approve" and (
            score1 is None
            or score2 is None
            or max(score1, score2) != wins_needed
            or score1 == score2
        ):
            return (
                False,
                f"Detected score is invalid for best-of-{row['best_of']}. "
                "Use `/live review-scoreboard` to enter the corrected score.",
                row["tournament_id"],
            )
        status = "approved" if decision == "approve" else "rejected"
        result_message = f"Submission `{submission_id}` {status}."
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                await db.execute(
                    """INSERT INTO application_idempotency(
                       operation_key,guild_id,operation_type,entity_type,
                       entity_id,status,actor_id,created_at)
                       VALUES(?,?,?,?,?,'STARTED',?,?)
                       ON CONFLICT(operation_key) DO UPDATE SET
                       actor_id=excluded.actor_id,status='STARTED'""",
                    (
                        operation_key, row["guild_id"], "RESULT_APPROVAL",
                        "scoreboard_submission", submission_id,
                        reviewer_id, utc_now(),
                    ),
                )
                cursor = await db.execute(
                    """UPDATE scoreboard_submissions SET status=?,
                       extracted_team1_score=?,extracted_team2_score=?,
                       reviewed_by=?,review_note=?,reviewed_at=?
                       WHERE id=? AND status='pending'""",
                    (
                        status, score1, score2, reviewer_id,
                        note[:500], utc_now(), submission_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "The result changed before approval completed."
                    )
                if decision == "approve":
                    await db.execute(
                        """UPDATE matches SET team1_score=?,team2_score=?,
                           status='completed',approved_by=? WHERE id=?""",
                        (score1, score2, reviewer_id, row["match_id"]),
                    )
                    await db.execute(
                        """UPDATE competition_evidence
                           SET state='APPROVED',approved_by=?,approved_at=?,
                               updated_at=?
                           WHERE result_submission_id=?
                             AND state NOT IN ('DUPLICATE','REJECTED','VOID')""",
                        (
                            reviewer_id, utc_now(), utc_now(), submission_id,
                        ),
                    )
                else:
                    await db.execute(
                        "UPDATE matches SET status='scheduled' WHERE id=?",
                        (row["match_id"],),
                    )
                    await db.execute(
                        """UPDATE competition_evidence
                           SET state='REJECTED',approved_by=?,approved_at=?,
                               updated_at=?
                           WHERE result_submission_id=?
                             AND state NOT IN ('DUPLICATE','VOID')""",
                        (
                            reviewer_id, utc_now(), utc_now(), submission_id,
                        ),
                    )
                payload = json.dumps(
                    {
                        "message": result_message,
                        "submission_id": submission_id,
                        "tournament_id": row["tournament_id"],
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                )
                await db.execute(
                    """UPDATE application_idempotency
                       SET status='APPLIED',result_payload=?,completed_at=?
                       WHERE operation_key=?""",
                    (payload, utc_now(), operation_key),
                )
                await db.execute(
                    """INSERT INTO audit_log(
                       guild_id,actor_id,action,details,created_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        row["guild_id"], reviewer_id,
                        f"scoreboard.{status}",
                        f"submission={submission_id}; note={note[:200]}",
                        utc_now(),
                    ),
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        await self._refresh(row["tournament_id"])
        automation = self.bot.get_cog("AutomationCog")
        if automation:
            await automation.refresh_tournament_checklist(row["tournament_id"])
        if decision == "approve":
            await self.archive_approved_evidence(submission_id)
        return True, result_message, row["tournament_id"]

    async def correct_submission(
        self,
        submission_id: int,
        reviewer_id: int,
        score1: int,
        score2: int,
        reason: str,
    ) -> tuple[bool, str]:
        row = await self.bot.db.fetchone(
            """SELECT s.*,m.best_of,m.tournament_id,t.guild_id,
                      m.team1_score old_team1_score,m.team2_score old_team2_score
               FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id
               JOIN tournaments t ON t.id=m.tournament_id
               WHERE s.id=? AND s.status!='voided'""",
            (submission_id,),
        )
        if not row:
            return False, "This submission no longer exists or was voided."
        wins_needed = row["best_of"] // 2 + 1
        if (
            min(score1, score2) < 0
            or max(score1, score2) != wins_needed
            or score1 == score2
        ):
            return False, (
                f"Best-of-{row['best_of']} requires one team to reach "
                f"{wins_needed} wins."
            )
        before = json.dumps(
            {
                "submission_status": row["status"],
                "team1_score": row["old_team1_score"],
                "team2_score": row["old_team2_score"],
            }
        )
        after = json.dumps(
            {
                "submission_status": "approved",
                "team1_score": score1,
                "team2_score": score2,
            }
        )
        await self.bot.db.execute(
            """INSERT INTO match_corrections(
               match_id,actor_id,before_data,after_data,reason,created_at)
               VALUES(?,?,?,?,?,?)""",
            (
                row["match_id"], reviewer_id, before, after,
                reason[:1000], utc_now(),
            ),
        )
        await self.bot.db.execute(
            """UPDATE scoreboard_submissions SET status='approved',
               extracted_team1_score=?,extracted_team2_score=?,reviewed_by=?,
               review_note=?,reviewed_at=? WHERE id=?""",
            (score1, score2, reviewer_id, reason[:500], utc_now(), submission_id),
        )
        await self.bot.db.execute(
            """UPDATE matches SET team1_score=?,team2_score=?,status='completed',
               approved_by=? WHERE id=?""",
            (score1, score2, reviewer_id, row["match_id"]),
        )
        await self.bot.db.audit(
            row["guild_id"], reviewer_id, "scoreboard.corrected",
            f"submission={submission_id}; score={score1}-{score2}; {reason[:200]}",
        )
        await self._refresh(row["tournament_id"])
        automation = self.bot.get_cog("AutomationCog")
        if automation:
            await automation.refresh_tournament_checklist(row["tournament_id"])
        await self.archive_approved_evidence(submission_id)
        return True, f"✅ Submission `{submission_id}` corrected to **{score1}–{score2}**."

    async def void_submission(
        self, submission_id: int, reviewer_id: int
    ) -> tuple[bool, str]:
        row = await self.bot.db.fetchone(
            """SELECT s.*,m.tournament_id,t.guild_id
               FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id
               JOIN tournaments t ON t.id=m.tournament_id
               WHERE s.id=? AND s.status!='voided'""",
            (submission_id,),
        )
        if not row:
            return False, "This submission was already voided or does not exist."
        await self.bot.db.execute(
            """UPDATE scoreboard_submissions SET status='voided',reviewed_by=?,
               review_note='Voided by staff',reviewed_at=? WHERE id=?""",
            (reviewer_id, utc_now(), submission_id),
        )
        await self.bot.db.execute(
            """UPDATE matches SET team1_score=NULL,team2_score=NULL,
               status='scheduled',approved_by=NULL,reported_by=NULL,
               screenshot_url=NULL WHERE id=?""",
            (row["match_id"],),
        )
        await self.bot.db.audit(
            row["guild_id"], reviewer_id, "scoreboard.voided",
            f"submission={submission_id}; match={row['match_id']}",
        )
        await self._refresh(row["tournament_id"])
        automation = self.bot.get_cog("AutomationCog")
        if automation:
            await automation.refresh_tournament_checklist(row["tournament_id"])
        return True, (
            f"↩️ Submission `{submission_id}` was voided. "
            "The match is scheduled again and can be resubmitted."
        )

    async def button_review(
        self, interaction: discord.Interaction, submission_id: int, decision: str
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message, _ = await self.apply_review(
            submission_id, interaction.user.id, decision
        )
        if success and interaction.message:
            embed = interaction.message.embeds[0] if interaction.message.embeds else None
            if embed:
                embed.color = (
                    discord.Color.green()
                    if decision == "approve"
                    else discord.Color.red()
                )
                embed.title = (
                    f"✅ {embed.title} — APPROVED"
                    if decision == "approve"
                    else f"❌ {embed.title} — REJECTED"
                )
            try:
                await interaction.message.edit(embed=embed, view=None)
            except discord.HTTPException:
                pass
        await interaction.followup.send(message, ephemeral=True)

    async def button_approve_complete(
        self, interaction: discord.Interaction, submission_id: int
    ) -> None:
        """One safe staff action: result, all stats, archive, and refresh."""
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        submission = await self.bot.db.fetchone(
            """SELECT s.id,s.match_id,m.tournament_id,t.guild_id
               FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id
               JOIN tournaments t ON t.id=m.tournament_id
               WHERE s.id=? AND s.status='pending'""",
            (submission_id,),
        )
        if not submission:
            await interaction.followup.send(
                "This match package was already handled.", ephemeral=True
            )
            return
        scanner = self.bot.get_cog("StatScannerCog")
        if scanner is None:
            await interaction.followup.send(
                "The stat reader is unavailable. Nothing was approved.",
                ephemeral=True,
            )
            return
        batches = await self.bot.db.fetchall(
            """SELECT id FROM stat_scan_batches
               WHERE match_id=? AND status='pending' ORDER BY id""",
            (submission["match_id"],),
        )
        if not batches:
            await interaction.followup.send(
                "No player-stat scan is attached to this match yet. "
                "Nothing was approved.",
                ephemeral=True,
            )
            return
        for batch in batches:
            ready, reason, _, _, _ = await scanner.validate_batch_for_approval(
                batch["id"],
                interaction.guild_id,
                result_will_be_approved=True,
            )
            if not ready:
                await interaction.followup.send(
                    f"Batch `{batch['id']}` is not ready: {reason}\n"
                    "Nothing was approved. Correct that ticket and try again.",
                    ephemeral=True,
                )
                return

        success, message, _ = await self.apply_review(
            submission_id, interaction.user.id, "approve",
            note="Approved as complete match package",
        )
        if not success:
            await interaction.followup.send(message, ephemeral=True)
            return

        approved_batches = 0
        async with scanner._approval_lock:
            for batch in batches:
                approved, reason, _ = await scanner.approve_batch_data(
                    batch["id"],
                    interaction.guild_id,
                    interaction.user.id,
                    "Approved with complete match package",
                )
                if not approved:
                    await interaction.followup.send(
                        "The result was approved, but a stat batch stopped: "
                        f"{reason}. The commissioner checklist shows what remains.",
                        ephemeral=True,
                    )
                    return
                approved_batches += 1

        if interaction.message:
            embed = (
                interaction.message.embeds[0]
                if interaction.message.embeds
                else None
            )
            if embed:
                embed.color = discord.Color.green()
                embed.title = f"✅ {embed.title} — COMPLETE"
            try:
                await interaction.message.edit(embed=embed, view=None)
            except discord.HTTPException:
                pass
        automation = self.bot.get_cog("AutomationCog")
        if automation:
            await automation.refresh_tournament_checklist(
                submission["tournament_id"]
            )
        await interaction.followup.send(
            f"✅ Match `{submission['match_id']}` is complete. "
            f"Result approved, {approved_batches} unique stat batch"
            f"{'es' if approved_batches != 1 else ''} applied, evidence archived, "
            "original result post removed, and profiles/checklists refreshed.",
            ephemeral=True,
        )

    async def button_void(
        self, interaction: discord.Interaction, submission_id: int
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        success, message = await self.void_submission(
            submission_id, interaction.user.id
        )
        if success and interaction.message:
            try:
                await interaction.message.edit(
                    embed=await self.review_ticket_embed(submission_id), view=None
                )
            except discord.HTTPException:
                pass
        await interaction.followup.send(message, ephemeral=True)

    @live.command(name="submit-scoreboard", description="Extract a result from a screenshot for staff approval.")
    async def submit_scoreboard(self, interaction: discord.Interaction, match_id: int,
                                screenshot: discord.Attachment):
        if not await require_match_participant(interaction, match_id):
            return
        match = await self._match(match_id)
        if not match or not (screenshot.content_type or "").startswith("image/"):
            await interaction.response.send_message("Match or image attachment is invalid.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            score1, score2, confidence, raw = await self._extract_score(
                screenshot.url, match["team1_name"], match["team2_name"])
        except Exception as exc:
            score1, score2, confidence, raw = None, None, 0.0, f"Extraction failed: {type(exc).__name__}"
        submission_id = await self.bot.db.execute(
            """INSERT INTO scoreboard_submissions(match_id,submitted_by,attachment_url,
               extracted_team1_score,extracted_team2_score,confidence,raw_result,status,created_at)
               VALUES(?,?,?,?,?,?,?,'pending',?)""",
            (match_id, interaction.user.id, screenshot.url, score1, score2, confidence, raw[:4000], utc_now()),
        )
        await self.bot.db.execute("UPDATE matches SET status='reported',reported_by=?,screenshot_url=? WHERE id=?",
                                  (interaction.user.id, screenshot.url, match_id))
        await self._refresh(match["tournament_id"])
        await self.post_review_ticket(submission_id)
        await interaction.followup.send(
            f"Submission `{submission_id}` queued. Extracted score: `{score1}–{score2}` (confidence {confidence:.0%}). Staff approval is required.", ephemeral=True)

    @live.command(name="review-scoreboard", description="Approve, correct, or reject a screenshot result.")
    async def review_scoreboard(self, interaction: discord.Interaction, submission_id: int,
                                decision: str, team1_score: int | None = None,
                                team2_score: int | None = None, note: str = ""):
        if not await require_staff(interaction):
            return
        _, message, _ = await self.apply_review(
            submission_id,
            interaction.user.id,
            decision,
            score1=team1_score,
            score2=team2_score,
            note=note,
        )
        await interaction.response.send_message(message, ephemeral=True)

    @live.command(name="status", description="Show live matches and pending scoreboard reviews.")
    async def status(self, interaction: discord.Interaction, tournament_id: int):
        pending = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM scoreboard_submissions s JOIN matches m ON m.id=s.match_id
               WHERE m.tournament_id=? AND s.status='pending'""", (tournament_id,))
        embed = await self._embed(tournament_id)
        embed.add_field(name="Pending screenshot reviews", value=str(pending["total"]), inline=False)
        await interaction.response.send_message(embed=embed, delete_after=120)


async def setup(bot: commands.Bot):
    await bot.add_cog(LiveCenterCog(bot))
