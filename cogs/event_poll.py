from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_staff
from database import utc_now
from server_architecture import GLOBO_GUILD_ID, channel_id


POLL_KEY = "august_2026_event"
POLL_CHANNEL_ID = channel_id("announcements")
CLUBHOUSE_CHANNEL_ID = channel_id("clubhouse")
EASTERN = ZoneInfo("America/New_York")
OPENS_AT = datetime(2026, 7, 30, 17, 0, tzinfo=EASTERN)
CLOSES_AT = datetime(2026, 8, 2, 17, 0, tzinfo=EASTERN)

OPTIONS = {
    "one_v_one": ("🥇", "1v1 Tournament"),
    "three_v_three": ("👥", "3v3 Bring Your Own Team"),
    "draft_league": ("🧠", "5v5 Draft League"),
    "rush_cup": ("⚡", "5v5 Rematch Rush Cup"),
}


class EventVoteButton(discord.ui.Button):
    def __init__(self, cog: "EventPollCog", option_key: str, *, disabled: bool):
        emoji, label = OPTIONS[option_key]
        super().__init__(
            label=label,
            emoji=emoji,
            style=discord.ButtonStyle.primary,
            custom_id=f"globo:event-poll:{POLL_KEY}:{option_key}",
            disabled=disabled,
        )
        self.cog = cog
        self.option_key = option_key

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.record_vote(interaction, self.option_key)


class EventPollView(discord.ui.View):
    def __init__(self, cog: "EventPollCog", *, closed: bool = False):
        super().__init__(timeout=None)
        for option_key in OPTIONS:
            self.add_item(EventVoteButton(cog, option_key, disabled=closed))


class EventPollCog(commands.Cog):
    event_poll = app_commands.Group(name="event-poll", description="Club event poll staff tools.")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._vote_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task | None = None
        self._vote_cooldowns: dict[int, datetime] = {}
        self._last_public_refresh_at: datetime | None = None
        self._minimum_public_refresh_seconds = 300
        self.bot.add_view(EventPollView(self))
        self.poll_monitor.start()

    def cog_unload(self) -> None:
        self.poll_monitor.cancel()

    async def ensure_schema(self) -> None:
        for column in ("clubhouse_channel_id", "clubhouse_message_id"):
            try:
                await self.bot.db.execute(
                    f"ALTER TABLE club_event_polls ADD COLUMN {column} INTEGER"
                )
            except Exception as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

    async def ensure_record(self) -> None:
        await self.ensure_schema()
        await self.bot.db.execute(
            """INSERT INTO club_event_polls(
                   guild_id,poll_key,title,opens_at,closes_at,status,
                   created_at,updated_at
               ) VALUES(?,?,?,?,?,'scheduled',?,?)
               ON CONFLICT(guild_id,poll_key) DO NOTHING""",
            (
                GLOBO_GUILD_ID,
                POLL_KEY,
                "August 2026 Club Event Vote",
                OPENS_AT.astimezone(timezone.utc).isoformat(),
                CLOSES_AT.astimezone(timezone.utc).isoformat(),
                utc_now(),
                utc_now(),
            ),
        )

    async def poll_row(self):
        return await self.bot.db.fetchone(
            """SELECT * FROM club_event_polls
               WHERE guild_id=? AND poll_key=?""",
            (GLOBO_GUILD_ID, POLL_KEY),
        )

    async def vote_counts(self, poll_id: int) -> dict[str, int]:
        counts = {key: 0 for key in OPTIONS}
        rows = await self.bot.db.fetchall(
            """SELECT option_key,COUNT(*) vote_count
               FROM club_event_poll_votes
               WHERE poll_id=? GROUP BY option_key""",
            (poll_id,),
        )
        for row in rows:
            if row["option_key"] in counts:
                counts[row["option_key"]] = int(row["vote_count"])
        return counts

    async def poll_embed(self, row) -> discord.Embed:
        counts = await self.vote_counts(row["id"])
        total = sum(counts.values())
        opens = int(OPENS_AT.timestamp())
        closes = int(CLOSES_AT.timestamp())
        status = row["status"]
        embed = discord.Embed(
            title="🗳️ GLOBO SPORTS — CHOOSE AUGUST’S EVENT",
            description=(
                "The club decides what we play next. Read the formats below, "
                "then press **one button**. You may change your vote while the "
                "poll is open.\n\n"
                f"**Voting:** <t:{opens}:F> → <t:{closes}:F>\n"
                f"**Status:** {'🔒 Closed' if status == 'closed' else '🟢 Open'}"
            ),
            color=(
                discord.Color.dark_grey()
                if status == "closed"
                else discord.Color.from_rgb(130, 70, 255)
            ),
        )
        embed.add_field(
            name=f"🥇 1v1 Tournament — {counts['one_v_one']} votes",
            value=(
                "Solo knockout competition. Best-of-3 series with a "
                "Best-of-5 championship final."
            ),
            inline=False,
        )
        embed.add_field(
            name=(
                f"👥 3v3 Bring Your Own Team — "
                f"{counts['three_v_three']} votes"
            ),
            value=(
                "Bring a captain and two teammates. Fast group play followed "
                "by a staff-approved knockout bracket."
            ),
            inline=False,
        )
        embed.add_field(
            name=f"🧠 5v5 Draft League — {counts['draft_league']} votes",
            value=(
                "Captains apply and draft balanced teams. Played over **two "
                "club-voted nights**, selected with Globo’s availability "
                "overlap system.\n"
                "• Four Best-of-3 series: **8–12 individual games**\n"
                "• Semifinals: Best of 3\n"
                "• Finals immediately afterward: Best of 5"
            ),
            inline=False,
        )
        embed.add_field(
            name=f"⚡ 5v5 Rematch Rush Cup — {counts['rush_cup']} votes",
            value=(
                "A game-friendly one-night cup: fixed 5-player squads, short "
                "group stage, rapid lobby turnover, then Best-of-3 knockout "
                "matches. Built to maximize playing time and minimize waiting."
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Live Vote",
            value=f"**{total}** club members have voted.",
            inline=False,
        )
        embed.set_footer(
            text=(
                "Globo Sports • One active vote per member • "
                "Results update automatically"
            )
        )
        return embed

    async def _publish_one_copy(
        self,
        row,
        *,
        channel_id_value: int,
        channel_column: str,
        message_column: str,
        publish_news: bool,
    ) -> discord.Message | None:
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return None
        channel = guild.get_channel(channel_id_value)
        if not isinstance(channel, discord.TextChannel):
            logging.error("Event poll channel %s is unavailable.", channel_id_value)
            return None

        message = None
        message_id = row[message_column] if message_column in row.keys() else None
        if message_id:
            try:
                message = await channel.fetch_message(message_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None

        closed = row["status"] == "closed"
        embed = await self.poll_embed(row)
        view = EventPollView(self, closed=closed)
        if message:
            now = datetime.now(timezone.utc)
            if (
                row["status"] == "open"
                and self._last_public_refresh_at
                and (now - self._last_public_refresh_at).total_seconds()
                < self._minimum_public_refresh_seconds
            ):
                return message
            await message.edit(embed=embed, view=view)
            self._last_public_refresh_at = now
        else:
            message = await channel.send(embed=embed, view=view)
            self._last_public_refresh_at = datetime.now(timezone.utc)
            if publish_news:
                try:
                    await message.publish()
                except (discord.Forbidden, discord.HTTPException):
                    pass
            if channel_column == "channel_id" and message_column == "message_id":
                await self.bot.db.execute(
                    """UPDATE club_event_polls
                       SET channel_id=?,message_id=?,updated_at=?
                       WHERE id=?""",
                    (channel.id, message.id, utc_now(), row["id"]),
                )
            elif channel_column == "clubhouse_channel_id" and message_column == "clubhouse_message_id":
                await self.bot.db.execute(
                    """UPDATE club_event_polls
                       SET clubhouse_channel_id=?,clubhouse_message_id=?,updated_at=?
                       WHERE id=?""",
                    (channel.id, message.id, utc_now(), row["id"]),
                )
            else:
                raise RuntimeError("Unsupported event poll message column route.")
        return message

    async def publish_or_refresh(self, row) -> discord.Message | None:
        await self.ensure_schema()
        primary = await self._publish_one_copy(
            row,
            channel_id_value=POLL_CHANNEL_ID,
            channel_column="channel_id",
            message_column="message_id",
            publish_news=True,
        )
        refreshed = await self.poll_row()
        await self._publish_one_copy(
            refreshed or row,
            channel_id_value=CLUBHOUSE_CHANNEL_ID,
            channel_column="clubhouse_channel_id",
            message_column="clubhouse_message_id",
            publish_news=False,
        )
        return primary

    async def record_vote(
        self,
        interaction: discord.Interaction,
        option_key: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if option_key not in OPTIONS:
            await interaction.followup.send(
                "That poll option is invalid.", ephemeral=True
            )
            return

        user_id = int(interaction.user.id)
        now = datetime.now(timezone.utc)
        last_click = self._vote_cooldowns.get(user_id)
        if last_click and (now - last_click).total_seconds() < 5:
            await interaction.followup.send(
                "⏳ Slow down for a few seconds. Your poll vote is protected from spam.",
                ephemeral=True,
            )
            return
        self._vote_cooldowns[user_id] = now

        changed = False
        async with self._vote_lock:
            row = await self.poll_row()
            now = datetime.now(timezone.utc)
            if (
                not row
                or row["status"] != "open"
                or now < OPENS_AT.astimezone(timezone.utc)
                or now >= CLOSES_AT.astimezone(timezone.utc)
            ):
                await interaction.followup.send(
                    "Voting is not open right now.", ephemeral=True
                )
                return
            previous = await self.bot.db.fetchone(
                """SELECT option_key FROM club_event_poll_votes
                   WHERE poll_id=? AND user_id=?""",
                (row["id"], user_id),
            )
            if previous and previous["option_key"] == option_key:
                await interaction.followup.send(
                    f"✅ Your vote was already counted for **{OPTIONS[option_key][1]}**. "
                    "No extra vote was added.",
                    ephemeral=True,
                )
                return

            await self.bot.db.execute(
                """INSERT INTO club_event_poll_votes(
                       poll_id,user_id,option_key,voted_at
                   ) VALUES(?,?,?,?)
                   ON CONFLICT(poll_id,user_id) DO UPDATE SET
                       option_key=excluded.option_key,
                       voted_at=excluded.voted_at""",
                (row["id"], user_id, option_key, utc_now()),
            )
            changed = True
            await self.bot.db.audit(
                interaction.guild_id,
                user_id,
                "event_poll.vote",
                (
                    f"poll={POLL_KEY};option={option_key};"
                    f"previous={previous['option_key'] if previous else 'none'}"
                ),
            )

        await interaction.followup.send(
            f"✅ Your vote is now **{OPTIONS[option_key][1]}**. "
            "You still only have one active vote.",
            ephemeral=True,
        )
        if changed:
            self.queue_poll_refresh()

    def queue_poll_refresh(self) -> None:
        """Coalesce vote-count edits so Discord does not rate-limit the poll."""
        if self._refresh_task and not self._refresh_task.done():
            return
        self._refresh_task = self.bot.loop.create_task(self._refresh_poll_after_cooldown())

    async def _refresh_poll_after_cooldown(self) -> None:
        await asyncio.sleep(self._minimum_public_refresh_seconds)
        try:
            row = await self.poll_row()
            if row and row["status"] != "cancelled":
                await self.publish_or_refresh(row)
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Could not refresh the August event poll.")
        except Exception:
            logging.exception("Unexpected event poll refresh failure.")


    @staticmethod
    def _chunk_lines(lines: list[str], *, limit: int = 1000) -> list[str]:
        chunks: list[str] = []
        current = ""
        for line in lines:
            candidate = f"{current}\n{line}".strip()
            if len(candidate) > limit and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks or ["No votes yet."]

    @event_poll.command(name="voters", description="Staff only: see who voted in the current event poll.")
    async def voters(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.ensure_record()
        row = await self.poll_row()
        if not row:
            await interaction.followup.send("No event poll record exists yet.", ephemeral=True)
            return
        votes = await self.bot.db.fetchall(
            """SELECT user_id,option_key,voted_at
               FROM club_event_poll_votes
               WHERE poll_id=?
               ORDER BY option_key,voted_at,user_id""",
            (row["id"],),
        )
        grouped: dict[str, list[str]] = {key: [] for key in OPTIONS}
        for vote in votes:
            option_key = vote["option_key"]
            if option_key not in grouped:
                continue
            user_id = int(vote["user_id"])
            member = interaction.guild.get_member(user_id) if interaction.guild else None
            label = member.mention if member else f"<@{user_id}>"
            voted_at = vote["voted_at"] or ""
            grouped[option_key].append(f"• {label} — `{voted_at[:19]}`")

        total = sum(len(items) for items in grouped.values())
        embed = discord.Embed(
            title="🗳️ Event Poll Voter Report",
            description=(
                f"Poll: **{row['title']}**\n"
                f"Status: **{row['status']}**\n"
                f"Total active votes: **{total}**\n\n"
                "Only staff can see this report."
            ),
            color=discord.Color.from_rgb(130, 70, 255),
            timestamp=datetime.now(timezone.utc),
        )
        for option_key, voters in grouped.items():
            emoji, label = OPTIONS[option_key]
            chunks = self._chunk_lines(voters)
            for index, chunk in enumerate(chunks, 1):
                suffix = f" ({index}/{len(chunks)})" if len(chunks) > 1 else ""
                embed.add_field(
                    name=f"{emoji} {label} — {len(voters)} vote(s){suffix}",
                    value=chunk,
                    inline=False,
                )
        embed.set_footer(text="Globo Sports • One active vote per member")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @tasks.loop(seconds=30)
    async def poll_monitor(self) -> None:
        try:
            await self._poll_monitor_tick()
        except Exception:
            logging.exception(
                "Event poll monitor failed; it will retry on the next cycle."
            )

    async def _poll_monitor_tick(self) -> None:
        await self.ensure_record()
        row = await self.poll_row()
        if not row or row["status"] == "cancelled":
            return
        now = datetime.now(timezone.utc)
        opens = OPENS_AT.astimezone(timezone.utc)
        closes = CLOSES_AT.astimezone(timezone.utc)
        if now < opens:
            return
        desired_status = "closed" if now >= closes else "open"
        status_changed = row["status"] != desired_status
        if status_changed:
            await self.bot.db.execute(
                """UPDATE club_event_polls
                   SET status=?,updated_at=? WHERE id=?""",
                (desired_status, utc_now(), row["id"]),
            )
            row = await self.poll_row()
        clubhouse_missing = (
            "clubhouse_message_id" not in row.keys()
            or row["clubhouse_message_id"] is None
        )
        if row["message_id"] is None or clubhouse_missing or status_changed:
            await self.publish_or_refresh(row)

    @poll_monitor.before_loop
    async def before_poll_monitor(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventPollCog(bot))
