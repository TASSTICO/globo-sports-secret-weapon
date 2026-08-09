from __future__ import annotations

from datetime import datetime, timezone
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_staff
from server_architecture import GLOBO_GUILD_ID, channel_id, channel_url


DEFAULT_CALENDAR_CHANNEL_ID = channel_id("event_calendar")


class EventActionLinks(discord.ui.View):
    """Contextual links shown privately after a calendar choice."""

    def __init__(
        self,
        *,
        live: bool = False,
        completed: bool = False,
        club_vote: bool = False,
    ) -> None:
        super().__init__(timeout=120)
        if club_vote:
            self.add_item(
                discord.ui.Button(
                    label="Vote for August",
                    emoji="🗳️",
                    style=discord.ButtonStyle.link,
                    url=channel_url("announcements"),
                )
            )
        if live:
            self.add_item(
                discord.ui.Button(
                    label="Open Live Center",
                    emoji="🔴",
                    style=discord.ButtonStyle.link,
                    url=channel_url("live_match_center"),
                )
            )
            self.add_item(
                discord.ui.Button(
                    label="Submit Screenshots",
                    emoji="📸",
                    style=discord.ButtonStyle.link,
                    url=channel_url("submit_results"),
                )
            )
        if completed:
            self.add_item(
                discord.ui.Button(
                    label="Official Results",
                    emoji="🏆",
                    style=discord.ButtonStyle.link,
                    url=channel_url("live_match_center"),
                )
            )
            self.add_item(
                discord.ui.Button(
                    label="Player Performance",
                    emoji="📊",
                    style=discord.ButtonStyle.link,
                    url=channel_url("tournament_performance"),
                )
            )


class CalendarNavigationView(discord.ui.View):
    """Three-question navigation for the permanent public calendar."""

    def __init__(self, cog: "EventCalendarCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Current Event",
        emoji="🔥",
        style=discord.ButtonStyle.danger,
        custom_id="globo:calendar:current",
    )
    async def current_event(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.show_current_event(interaction)

    @discord.ui.button(
        label="Upcoming",
        emoji="📅",
        style=discord.ButtonStyle.primary,
        custom_id="globo:calendar:upcoming",
    )
    async def upcoming(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.show_upcoming_events(interaction)

    @discord.ui.button(
        label="Past Results",
        emoji="🏆",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:calendar:past",
    )
    async def past_results(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.show_past_results(interaction)


def discord_time(value: str | None, style: str = "F") -> str:
    if not value:
        return "Not scheduled"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return f"<t:{int(parsed.timestamp())}:{style}>"
    except ValueError:
        return value


class EventCalendarCog(commands.Cog):
    calendar = app_commands.Group(
        name="calendar",
        description="Manage the official Globo Sports event calendar.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.bot.add_view(CalendarNavigationView(self))
        self.calendar_monitor.start()

    def cog_unload(self) -> None:
        self.calendar_monitor.cancel()

    @staticmethod
    def _is_calendar_message(message: discord.Message) -> bool:
        return any(
            "EVENT CALENDAR" in (embed.title or "").upper()
            for embed in message.embeds
        )

    async def calendar_embed(self, guild_id: int) -> discord.Embed:
        events = await self.bot.db.fetchall(
            """SELECT t.id,t.name,t.mode,t.format,t.best_of,t.status,
                      e.registration_open_at,e.registration_close_at,
                      e.checkin_open_at,e.checkin_close_at,e.start_at
               FROM tournaments t
               LEFT JOIN event_settings e ON e.tournament_id=t.id
               WHERE t.guild_id=?
                 AND t.status NOT IN ('completed','cancelled','archived')
               ORDER BY COALESCE(e.start_at,t.created_at) ASC
               LIMIT 6""",
            (guild_id,),
        )
        matches = await self.bot.db.fetchall(
            """SELECT m.id,m.round_number,m.scheduled_at,t.name tournament_name,
                      a.name team1_name,b.name team2_name
               FROM matches m
               JOIN tournaments t ON t.id=m.tournament_id
               JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id
               WHERE t.guild_id=? AND m.status='scheduled'
                 AND m.scheduled_at IS NOT NULL
               ORDER BY m.scheduled_at ASC LIMIT 8""",
            (guild_id,),
        )
        polls = await self.bot.db.fetchall(
            """SELECT title,opens_at,closes_at,status
               FROM club_event_polls
               WHERE guild_id=? AND status IN ('scheduled','open')
               ORDER BY opens_at ASC LIMIT 3""",
            (guild_id,),
        )
        embed = discord.Embed(
            title="📅 GLOBO SPORTS — OFFICIAL EVENT CALENDAR",
            description=(
                "Your live source for registrations, check-ins, tournaments, "
                "scheduled matches, and Top 25 challenge windows.\n"
                "Times automatically display in your Discord timezone."
            ),
            color=discord.Color.blurple(),
            timestamp=datetime.now(timezone.utc),
        )
        if events:
            for event in events:
                status_emoji = {
                    "draft": "📝",
                    "registration": "🟢",
                    "open": "🟢",
                    "checkin": "✅",
                    "live": "🔴",
                    "closed": "🔒",
                }.get(event["status"], "📌")
                details = [
                    f"**Mode:** {event['mode']} • **Format:** "
                    f"{event['format'].replace('_', ' ').title()} • "
                    f"**Best of:** {event['best_of']}",
                ]
                if event["registration_open_at"] or event["registration_close_at"]:
                    details.append(
                        "📝 **Registration:** "
                        f"{discord_time(event['registration_open_at'], 'f')} → "
                        f"{discord_time(event['registration_close_at'], 'f')}"
                    )
                if event["checkin_open_at"] or event["checkin_close_at"]:
                    details.append(
                        "✅ **Check-In:** "
                        f"{discord_time(event['checkin_open_at'], 'f')} → "
                        f"{discord_time(event['checkin_close_at'], 'f')}"
                    )
                details.append(
                    f"🏆 **Event Begins:** {discord_time(event['start_at'], 'F')}"
                )
                embed.add_field(
                    name=(
                        f"{status_emoji} {event['name']} "
                        f"• {event['status'].upper()}"
                    ),
                    value="\n".join(details),
                    inline=False,
                )
        else:
            embed.add_field(
                name="🏟️ Upcoming Events",
                value="No upcoming tournament has been scheduled yet.",
                inline=False,
            )
        if polls:
            poll_lines = [
                (
                    f"🗳️ **{poll['title']}** • "
                    f"{poll['status'].title()}\n"
                    f"Opens {discord_time(poll['opens_at'], 'F')} • "
                    f"Closes {discord_time(poll['closes_at'], 'F')}"
                )
                for poll in polls
            ]
            embed.add_field(
                name="🗳️ Club Votes",
                value="\n\n".join(poll_lines),
                inline=False,
            )

        now = datetime.now()
        embed.add_field(
            name="⚔️ Top 25 Challenge Windows",
            value=(
                f"🔥 **Week 1:** {now.strftime('%B')} 1st–7th\n"
                f"⚔️ **Week 3:** {now.strftime('%B')} 15th–21st\n"
                "Challenges open and close automatically according to "
                "America/New_York time."
            ),
            inline=False,
        )
        if matches:
            match_lines = [
                (
                    f"⚽ **#{row['id']}** {row['team1_name']} vs "
                    f"{row['team2_name']} • {discord_time(row['scheduled_at'], 'f')}"
                )
                for row in matches
            ]
            embed.add_field(
                name="🗓️ Upcoming Matches",
                value="\n".join(match_lines)[:1024],
                inline=False,
            )
        embed.add_field(
            name="🧭 Where Do You Want To Go?",
            value=(
                "Use the buttons below to see what is happening now, what is "
                "coming next, or the results of completed events."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Automatically refreshed every 5 minutes"
        )
        return embed

    async def show_current_event(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        event = await self.bot.db.fetchone(
            """SELECT t.id,t.name,t.mode,t.format,t.best_of,t.status,
                      e.registration_open_at,e.registration_close_at,
                      e.checkin_open_at,e.checkin_close_at,e.start_at
               FROM tournaments t
               LEFT JOIN event_settings e ON e.tournament_id=t.id
               WHERE t.guild_id=?
                 AND t.status NOT IN ('completed','cancelled','archived')
               ORDER BY CASE t.status
                    WHEN 'live' THEN 0 WHEN 'checkin' THEN 1
                    WHEN 'open' THEN 2 WHEN 'registration' THEN 3
                    WHEN 'closed' THEN 4 ELSE 5 END,
                    COALESCE(e.start_at,t.created_at) ASC
               LIMIT 1""",
            (interaction.guild_id,),
        )
        if not event:
            poll = await self.bot.db.fetchone(
                """SELECT * FROM club_event_polls
                   WHERE guild_id=? AND status='open'
                   ORDER BY opens_at DESC LIMIT 1""",
                (interaction.guild_id,),
            )
            if poll:
                await interaction.followup.send(
                    embed=discord.Embed(
                        title=f"🗳️ {poll['title']}",
                        description=(
                            "The club vote is open now.\n"
                            f"**Closes:** {discord_time(poll['closes_at'], 'F')}"
                        ),
                        color=discord.Color.from_rgb(130, 70, 255),
                    ),
                    view=EventActionLinks(club_vote=True),
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                "There is no active Globo Sports event right now. Press "
                "**Upcoming** to see what is next.",
                ephemeral=True,
            )
            return
        registration = await self.bot.db.fetchone(
            """SELECT status FROM registrations
               WHERE tournament_id=? AND user_id=?""",
            (event["id"], interaction.user.id),
        )
        checkin = await self.bot.db.fetchone(
            """SELECT status FROM checkins
               WHERE tournament_id=? AND user_id=?""",
            (event["id"], interaction.user.id),
        )
        embed = discord.Embed(
            title=f"🔥 {event['name']}",
            description=(
                f"**Status:** {event['status'].replace('_', ' ').title()}\n"
                f"**Format:** {event['mode']} • "
                f"{event['format'].replace('_', ' ').title()} • "
                f"Best of {event['best_of']}\n"
                f"**Begins:** {discord_time(event['start_at'], 'F')}\n\n"
                f"**Your registration:** "
                f"{registration['status'].title() if registration else 'Not registered'}\n"
                f"**Your check-in:** "
                f"{checkin['status'].replace('_', ' ').title() if checkin else 'Not recorded'}"
            ),
            color=(
                discord.Color.red()
                if event["status"] == "live"
                else discord.Color.gold()
            ),
        )
        await interaction.followup.send(
            embed=embed,
            view=EventActionLinks(
                live=event["status"] in {"live", "closed"}
            ),
            ephemeral=True,
        )

    async def show_upcoming_events(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        events = await self.bot.db.fetchall(
            """SELECT t.name,t.mode,t.format,t.status,e.start_at,
                      e.registration_open_at,e.checkin_open_at
               FROM tournaments t
               LEFT JOIN event_settings e ON e.tournament_id=t.id
               WHERE t.guild_id=?
                 AND t.status NOT IN ('completed','cancelled','archived','live')
               ORDER BY COALESCE(e.start_at,t.created_at) ASC LIMIT 5""",
            (interaction.guild_id,),
        )
        lines = [
            (
                f"**{event['name']}**\n"
                f"{event['mode']} • {event['format'].replace('_', ' ').title()} "
                f"• {discord_time(event['start_at'], 'F')}"
            )
            for event in events
        ]
        polls = await self.bot.db.fetchall(
            """SELECT title,opens_at,closes_at,status
               FROM club_event_polls
               WHERE guild_id=? AND status IN ('scheduled','open')
               ORDER BY opens_at ASC LIMIT 3""",
            (interaction.guild_id,),
        )
        lines.extend(
            (
                f"🗳️ **{poll['title']}**\n"
                f"Voting opens {discord_time(poll['opens_at'], 'F')} and "
                f"closes {discord_time(poll['closes_at'], 'F')}"
            )
            for poll in polls
        )
        ladder = self.bot.get_cog("Top25Cog")
        if ladder:
            settings = await self.bot.db.fetchone(
                "SELECT timezone FROM ladder_settings WHERE guild_id=?",
                (interaction.guild_id,),
            )
            timezone_name = (
                settings["timezone"]
                if settings and settings["timezone"]
                else "America/New_York"
            )
            open_now, state = ladder.window_state(timezone_name)
            lines.append(
                "⚔️ **Top 25 Challenge Window**\n"
                f"{'🟢 OPEN NOW' if open_now else '🔒 CLOSED'} · {state}\n"
                "Monthly windows: **1st–7th** and **15th–21st**."
            )
        await interaction.followup.send(
            embed=discord.Embed(
                title="📅 Upcoming Globo Sports Events",
                description="\n\n".join(lines) or "Nothing is scheduled yet.",
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    async def show_past_results(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        events = await self.bot.db.fetchall(
            """SELECT t.name,t.mode,t.format,e.start_at
               FROM tournaments t
               LEFT JOIN event_settings e ON e.tournament_id=t.id
               WHERE t.guild_id=? AND t.status='completed'
               ORDER BY COALESCE(e.start_at,t.created_at) DESC LIMIT 5""",
            (interaction.guild_id,),
        )
        lines = [
            (
                f"🏆 **{event['name']}**\n"
                f"{event['mode']} • {event['format'].replace('_', ' ').title()} "
                f"• {discord_time(event['start_at'], 'D')}"
            )
            for event in events
        ]
        await interaction.followup.send(
            embed=discord.Embed(
                title="🏆 Past Event Results",
                description="\n\n".join(lines) or "No completed events yet.",
                color=discord.Color.gold(),
            ),
            view=EventActionLinks(completed=bool(events)),
            ephemeral=True,
        )

    async def publish_or_refresh(
        self, guild: discord.Guild, channel: discord.TextChannel
    ) -> discord.Message:
        saved = await self.bot.db.get_setting(
            guild.id, "event_calendar_message_id"
        )
        message = None
        if saved:
            try:
                message = await channel.fetch_message(int(saved))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        if message is None:
            try:
                async for candidate in channel.history(limit=50):
                    if (
                        self.bot.user
                        and candidate.author.id == self.bot.user.id
                        and self._is_calendar_message(candidate)
                    ):
                        message = candidate
                        break
            except (discord.Forbidden, discord.HTTPException):
                message = None
        embed = await self.calendar_embed(guild.id)
        view = CalendarNavigationView(self)
        if message:
            await message.edit(embed=embed, view=view)
        else:
            message = await channel.send(embed=embed, view=view)
            try:
                await message.pin(reason="Official Globo Sports event calendar")
            except (discord.Forbidden, discord.HTTPException):
                pass
            await self.bot.db.set_setting(
                guild.id, "event_calendar_message_id", str(message.id)
            )
        if saved != str(message.id):
            await self.bot.db.set_setting(
                guild.id, "event_calendar_message_id", str(message.id)
            )
        await self.bot.db.set_setting(
            guild.id, "event_calendar_channel_id", str(channel.id)
        )
        cleanup_key = "event_calendar_initial_cleanup_completed"
        if await self.bot.db.get_setting(guild.id, cleanup_key) != "completed":
            deleted = []
            async for item in channel.history(limit=100):
                if (
                    item.id == message.id
                    or item.pinned
                    or self.bot.user is None
                    or item.author.id != self.bot.user.id
                ):
                    continue
                if not any(
                    "EVENT CALENDAR" in (embed.title or "").upper()
                    for embed in item.embeds
                ):
                    continue
                try:
                    await item.delete(
                        reason="Remove superseded bot Event Calendar panel"
                    )
                    deleted.append(item)
                except (discord.Forbidden, discord.HTTPException):
                    logging.warning(
                        "Could not remove superseded calendar message %s.",
                        item.id,
                    )
            await self.bot.db.set_setting(guild.id, cleanup_key, "completed")
            await self.bot.db.audit(
                guild.id,
                self.bot.user.id if self.bot.user else 0,
                "automation.event_calendar_initial_cleanup",
                (
                    f"channel_id={channel.id}; deleted={len(deleted)}; "
                    f"preserved_message_id={message.id}"
                ),
            )
        return message

    @tasks.loop(minutes=5)
    async def calendar_monitor(self) -> None:
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return
        configured = await self.bot.db.get_setting(
            guild.id, "event_calendar_channel_id"
        )
        channel_id = int(configured) if configured else DEFAULT_CALENDAR_CHANNEL_ID
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            logging.error("Event Calendar channel %s is unavailable.", channel_id)
            return
        try:
            await self.publish_or_refresh(guild, channel)
        except Exception:
            logging.exception("Could not refresh the Event Calendar.")

    @calendar_monitor.before_loop
    async def before_calendar_monitor(self) -> None:
        await self.bot.wait_until_ready()

    @calendar.command(
        name="refresh",
        description="Refresh the official event calendar immediately.",
    )
    async def refresh(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        destination = channel or interaction.guild.get_channel(
            DEFAULT_CALENDAR_CHANNEL_ID
        )
        if not isinstance(destination, discord.TextChannel):
            await interaction.followup.send(
                "Choose a valid Event Calendar channel.", ephemeral=True
            )
            return
        try:
            message = await self.publish_or_refresh(
                interaction.guild, destination
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "I need View Channel, Send Messages, Embed Links, and "
                "Manage Messages permissions there.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"✅ Event Calendar refreshed: {message.jump_url}", ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventCalendarCog(bot))
