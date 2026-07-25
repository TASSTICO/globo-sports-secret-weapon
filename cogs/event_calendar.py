from __future__ import annotations

from datetime import datetime, timezone
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_staff
from server_architecture import GLOBO_GUILD_ID, channel_id


DEFAULT_CALENDAR_CHANNEL_ID = channel_id("event_calendar")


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
        self.calendar_monitor.start()

    def cog_unload(self) -> None:
        self.calendar_monitor.cancel()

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
            name="🔔 Calendar Guide",
            value=(
                "Registration and check-in buttons remain in their dedicated "
                "channels. Major reminders and changes are also posted in "
                "Announcements."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Automatically refreshed every 5 minutes"
        )
        return embed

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
        embed = await self.calendar_embed(guild.id)
        if message:
            await message.edit(embed=embed)
        else:
            message = await channel.send(embed=embed)
            try:
                await message.pin(reason="Official Globo Sports event calendar")
            except (discord.Forbidden, discord.HTTPException):
                pass
            await self.bot.db.set_setting(
                guild.id, "event_calendar_message_id", str(message.id)
            )
        await self.bot.db.set_setting(
            guild.id, "event_calendar_channel_id", str(channel.id)
        )
        cleanup_key = "event_calendar_initial_cleanup_completed"
        if await self.bot.db.get_setting(guild.id, cleanup_key) != "completed":
            deleted = await channel.purge(
                limit=None,
                check=lambda item: item.id != message.id,
                bulk=True,
                reason="Replace prior calendar posts with the live calendar",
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
        except (discord.Forbidden, discord.HTTPException):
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
