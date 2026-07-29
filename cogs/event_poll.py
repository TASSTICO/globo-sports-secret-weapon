from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from database import utc_now
from server_architecture import GLOBO_GUILD_ID, channel_id


POLL_KEY = "august_2026_event"
POLL_CHANNEL_ID = channel_id("announcements")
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
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._vote_lock = asyncio.Lock()
        self.bot.add_view(EventPollView(self))
        self.poll_monitor.start()

    def cog_unload(self) -> None:
        self.poll_monitor.cancel()

    async def ensure_record(self) -> None:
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

    async def publish_or_refresh(self, row) -> discord.Message | None:
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return None
        channel = guild.get_channel(POLL_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            logging.error("Event poll channel %s is unavailable.", POLL_CHANNEL_ID)
            return None
        message = None
        if row["message_id"]:
            try:
                message = await channel.fetch_message(row["message_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        closed = row["status"] == "closed"
        embed = await self.poll_embed(row)
        view = EventPollView(self, closed=closed)
        if message:
            await message.edit(embed=embed, view=view)
        else:
            message = await channel.send(embed=embed, view=view)
            try:
                await message.publish()
            except (discord.Forbidden, discord.HTTPException):
                pass
            await self.bot.db.execute(
                """UPDATE club_event_polls
                   SET channel_id=?,message_id=?,updated_at=?
                   WHERE id=?""",
                (channel.id, message.id, utc_now(), row["id"]),
            )
        return message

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
                (row["id"], interaction.user.id),
            )
            await self.bot.db.execute(
                """INSERT INTO club_event_poll_votes(
                       poll_id,user_id,option_key,voted_at
                   ) VALUES(?,?,?,?)
                   ON CONFLICT(poll_id,user_id) DO UPDATE SET
                       option_key=excluded.option_key,
                       voted_at=excluded.voted_at""",
                (row["id"], interaction.user.id, option_key, utc_now()),
            )
            await self.bot.db.audit(
                interaction.guild_id,
                interaction.user.id,
                "event_poll.vote",
                (
                    f"poll={POLL_KEY};option={option_key};"
                    f"previous={previous['option_key'] if previous else 'none'}"
                ),
            )
            row = await self.poll_row()
            try:
                await self.publish_or_refresh(row)
            except (discord.Forbidden, discord.HTTPException):
                logging.exception("Could not refresh the August event poll.")
        await interaction.followup.send(
            f"✅ Your vote is now **{OPTIONS[option_key][1]}**.",
            ephemeral=True,
        )

    @tasks.loop(seconds=30)
    async def poll_monitor(self) -> None:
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
        if row["message_id"] is None or status_changed:
            await self.publish_or_refresh(row)

    @poll_monitor.before_loop
    async def before_poll_monitor(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventPollCog(bot))
