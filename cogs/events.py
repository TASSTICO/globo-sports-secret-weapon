from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


DATE_FORMAT_HELP = (
    "Use `YYYY-MM-DD HH:MM` in the selected timezone. "
    "Example: `2026-07-23 20:30`."
)


def parse_local_datetime(
    value: str,
    timezone_name: str,
) -> datetime:
    clean = value.strip().replace("T", " ")

    formats = (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
    )

    parsed: datetime | None = None

    for date_format in formats:
        try:
            parsed = datetime.strptime(
                clean,
                date_format,
            )
            break
        except ValueError:
            continue

    if parsed is None:
        raise ValueError(DATE_FORMAT_HELP)

    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(
            (
                f"Unknown timezone `{timezone_name}`. "
                "Use an IANA timezone such as "
                "`America/New_York`."
            )
        ) from exc

    return parsed.replace(tzinfo=zone)


def to_storage_value(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def discord_timestamp(
    stored_value: str | None,
    style: str = "F",
) -> str:
    if not stored_value:
        return "Not configured"

    try:
        parsed = datetime.fromisoformat(
            stored_value.replace("Z", "+00:00")
        )
    except ValueError:
        return stored_value

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)

    return f"<t:{int(parsed.timestamp())}:{style}>"


class EventCog(commands.Cog):
    event = app_commands.Group(
        name="event",
        description="Create and manage events.",
    )

    def __init__(
        self,
        bot: commands.Bot,
    ) -> None:
        self.bot = bot

    async def get_event(
        self,
        guild_id: int,
        tournament_id: int,
    ):
        return await self.bot.db.fetchone(
            """
            SELECT *
            FROM tournaments
            WHERE id=? AND guild_id=?
            """,
            (
                tournament_id,
                guild_id,
            ),
        )

    async def refresh_checkin_panel(
        self,
        guild: discord.Guild,
        tournament_id: int,
    ) -> None:
        checkin_cog = self.bot.get_cog("CheckinCog")

        if checkin_cog and hasattr(
            checkin_cog,
            "refresh_panel",
        ):
            await checkin_cog.refresh_panel(
                guild,
                tournament_id,
            )

    @event.command(
        name="create",
        description="Create a tournament event.",
    )
    async def create(
        self,
        interaction: discord.Interaction,
        name: str,
        mode: str,
        format: str,
        max_teams: app_commands.Range[int, 2, 32],
        best_of: app_commands.Range[int, 1, 9] = 3,
    ) -> None:
        if not await require_staff(interaction):
            return

        normalized_mode = mode.strip().lower()
        normalized_format = format.strip().lower().replace(" ", "_")
        if normalized_mode not in {"1v1", "3v3", "5v5"}:
            await interaction.response.send_message("Mode must be 1v1, 3v3, or 5v5.", ephemeral=True)
            return
        if normalized_format not in {"round_robin", "single_elimination", "double_elimination", "draft"}:
            await interaction.response.send_message("Unsupported tournament format.", ephemeral=True)
            return
        if best_of % 2 == 0:
            await interaction.response.send_message("Best-of must be an odd number.", ephemeral=True)
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        event_id = await self.bot.db.execute(
            """
            INSERT INTO tournaments(
                guild_id,
                name,
                mode,
                format,
                max_teams,
                best_of,
                status,
                created_by,
                created_at
            )
            VALUES(?,?,?,?,?,?,'draft',?,?)
            """,
            (
                interaction.guild_id,
                name.strip(),
                normalized_mode,
                normalized_format,
                max_teams,
                best_of,
                interaction.user.id,
                utc_now(),
            ),
        )

        await interaction.followup.send(
            (
                "✅ Event created.\n"
                f"**ID:** `{event_id}`\n"
                f"**Name:** {name}\n"
                f"**Mode:** {mode}\n"
                f"**Format:** {format}\n"
                f"**Best of:** {best_of}"
            ),
            ephemeral=True,
        )

    @event.command(
        name="list",
        description="List events.",
    )
    async def list_events(
        self,
        interaction: discord.Interaction,
    ) -> None:
        rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM tournaments
            WHERE guild_id=?
            ORDER BY id DESC
            """,
            (interaction.guild_id,),
        )

        text = (
            "\n".join(
                (
                    f"`{row['id']}` — **{row['name']}** — "
                    f"{row['mode']} — {row['format']} — "
                    f"{row['status']}"
                )
                for row in rows
            )
            or "No events."
        )

        await interaction.response.send_message(
            text,
            ephemeral=True,
        )

    @event.command(
        name="info",
        description="Show one event and its timing.",
    )
    async def info(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        await interaction.response.defer(
            ephemeral=True,
        )

        tournament = await self.get_event(
            interaction.guild_id,
            tournament_id,
        )

        if not tournament:
            await interaction.followup.send(
                "❌ Event not found.",
                ephemeral=True,
            )
            return

        timing = await self.bot.db.fetchone(
            """
            SELECT *
            FROM event_settings
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        embed = discord.Embed(
            title=f"🏆 {tournament['name']}",
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="Event ID",
            value=f"`{tournament_id}`",
            inline=True,
        )
        embed.add_field(
            name="Mode",
            value=tournament["mode"],
            inline=True,
        )
        embed.add_field(
            name="Format",
            value=tournament["format"],
            inline=True,
        )
        embed.add_field(
            name="Best Of",
            value=str(tournament["best_of"]),
            inline=True,
        )
        embed.add_field(
            name="Status",
            value=tournament["status"],
            inline=True,
        )

        if timing:
            embed.add_field(
                name="Timezone",
                value=timing["timezone"],
                inline=False,
            )
            embed.add_field(
                name="Check-In Opens",
                value=discord_timestamp(
                    timing["checkin_open_at"]
                ),
                inline=False,
            )
            embed.add_field(
                name="Check-In Closes",
                value=discord_timestamp(
                    timing["checkin_close_at"]
                ),
                inline=False,
            )
            embed.add_field(
                name="Tournament Begins",
                value=discord_timestamp(
                    timing["start_at"]
                ),
                inline=False,
            )
        else:
            embed.add_field(
                name="Timing",
                value=(
                    "Not configured. Use `/event timing`."
                ),
                inline=False,
            )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

    @event.command(
        name="timing",
        description="Set tournament and check-in opening/closing times.",
    )
    @app_commands.describe(
        tournament_id="Event ID from /event list.",
        timezone_name=(
            "IANA timezone, such as America/New_York."
        ),
        tournament_start=(
            "Tournament start: YYYY-MM-DD HH:MM."
        ),
        checkin_opens=(
            "Check-in opening: YYYY-MM-DD HH:MM."
        ),
        checkin_closes=(
            "Check-in closing: YYYY-MM-DD HH:MM."
        ),
    )
    async def timing(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        timezone_name: str,
        tournament_start: str,
        checkin_opens: str,
        checkin_closes: str,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        tournament = await self.get_event(
            interaction.guild_id,
            tournament_id,
        )

        if not tournament:
            await interaction.followup.send(
                "❌ Event not found.",
                ephemeral=True,
            )
            return

        try:
            opens = parse_local_datetime(
                checkin_opens,
                timezone_name,
            )
            closes = parse_local_datetime(
                checkin_closes,
                timezone_name,
            )
            starts = parse_local_datetime(
                tournament_start,
                timezone_name,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"❌ {exc}",
                ephemeral=True,
            )
            return

        if not opens < closes < starts:
            await interaction.followup.send(
                (
                    "❌ Times must follow this order:\n"
                    "`Check-In Opens < Check-In Closes "
                    "< Tournament Start`."
                ),
                ephemeral=True,
            )
            return

        await self.bot.db.execute(
            """
            INSERT INTO event_settings(
                tournament_id,
                start_at,
                checkin_open_at,
                checkin_close_at,
                timezone
            )
            VALUES(?,?,?,?,?)
            ON CONFLICT(tournament_id)
            DO UPDATE SET
                start_at=excluded.start_at,
                checkin_open_at=excluded.checkin_open_at,
                checkin_close_at=excluded.checkin_close_at,
                timezone=excluded.timezone
            """,
            (
                tournament_id,
                to_storage_value(starts),
                to_storage_value(opens),
                to_storage_value(closes),
                timezone_name,
            ),
        )

        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "event.timing",
            (
                f"tournament={tournament_id} "
                f"opens={to_storage_value(opens)} "
                f"closes={to_storage_value(closes)} "
                f"starts={to_storage_value(starts)} "
                f"timezone={timezone_name}"
            ),
        )

        await self.refresh_checkin_panel(
            interaction.guild,
            tournament_id,
        )

        embed = discord.Embed(
            title="🕒 Event Timing Saved",
            description=(
                f"**{tournament['name']}**\n\n"
                "The saved check-in panel was refreshed "
                "automatically."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Check-In Opens",
            value=discord_timestamp(
                to_storage_value(opens)
            ),
            inline=False,
        )
        embed.add_field(
            name="Check-In Closes",
            value=discord_timestamp(
                to_storage_value(closes)
            ),
            inline=False,
        )
        embed.add_field(
            name="Tournament Begins",
            value=discord_timestamp(
                to_storage_value(starts)
            ),
            inline=False,
        )
        embed.add_field(
            name="Timezone",
            value=timezone_name,
            inline=False,
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

    @event.command(
        name="open",
        description="Open registration.",
    )
    async def open_event(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return

        tournament = await self.get_event(
            interaction.guild_id,
            tournament_id,
        )

        if not tournament:
            await interaction.response.send_message(
                "❌ Event not found.",
                ephemeral=True,
            )
            return

        await self.bot.db.execute(
            """
            UPDATE tournaments
            SET status='open'
            WHERE id=? AND guild_id=?
            """,
            (
                tournament_id,
                interaction.guild_id,
            ),
        )

        await interaction.response.send_message(
            "✅ Event registration opened.",
            ephemeral=True,
        )

    @event.command(
        name="close",
        description="Close registration.",
    )
    async def close_event(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return

        tournament = await self.get_event(
            interaction.guild_id,
            tournament_id,
        )

        if not tournament:
            await interaction.response.send_message(
                "❌ Event not found.",
                ephemeral=True,
            )
            return

        await self.bot.db.execute(
            """
            UPDATE tournaments
            SET status='closed'
            WHERE id=? AND guild_id=?
            """,
            (
                tournament_id,
                interaction.guild_id,
            ),
        )

        await interaction.response.send_message(
            "🔒 Event registration closed.",
            ephemeral=True,
        )


async def setup(
    bot: commands.Bot,
) -> None:
    await bot.add_cog(EventCog(bot))
