from __future__ import annotations

from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class EventAvailabilityCog(commands.Cog):
    """Discord-native event date planning backed by durable responses."""

    planner = app_commands.Group(
        name="event-availability",
        description="Plan an event date and show member overlap.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    def _parse(value: str) -> datetime:
        parsed = datetime.fromisoformat(value.strip())
        if parsed.tzinfo is None:
            raise ValueError("Include a timezone offset, such as -04:00.")
        return parsed

    async def _option(self, tournament_id: int, option_number: int):
        return await self.bot.db.fetchone(
            """SELECT o.*,t.guild_id,t.name tournament_name
               FROM event_date_options o
               JOIN tournaments t ON t.id=o.tournament_id
               WHERE o.tournament_id=? AND o.option_number=?""",
            (tournament_id, option_number),
        )

    @planner.command(
        name="propose",
        description="Add or replace one possible event date.",
    )
    async def propose(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        option_number: app_commands.Range[int, 1, 10],
        starts_at: str,
        label: str = "",
    ):
        if not await require_staff(interaction):
            return
        try:
            parsed = self._parse(starts_at)
        except ValueError as exc:
            await interaction.response.send_message(
                f"❌ Invalid time: {exc}\n"
                "Use ISO format, for example `2026-08-08T20:00:00-04:00`.",
                ephemeral=True,
            )
            return
        event = await self.bot.db.fetchone(
            "SELECT id,name FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        if event is None:
            await interaction.response.send_message(
                "❌ That event does not belong to this server.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """INSERT INTO event_date_options(
                   tournament_id,option_number,starts_at,label,status)
               VALUES(?,?,?,?, 'open')
               ON CONFLICT(tournament_id,option_number) DO UPDATE SET
                   starts_at=excluded.starts_at,
                   label=excluded.label,
                   status='open'""",
            (tournament_id, option_number, parsed.isoformat(), label.strip()),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "event_availability.proposed",
            f"event={tournament_id};option={option_number};at={parsed.isoformat()}",
        )
        await interaction.response.send_message(
            f"✅ Option **{option_number}** saved for **{event['name']}**:\n"
            f"{discord.utils.format_dt(parsed, 'F')} "
            f"({discord.utils.format_dt(parsed, 'R')})",
            ephemeral=True,
        )

    @planner.command(
        name="respond",
        description="Mark whether you can attend one proposed date.",
    )
    async def respond(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        option_number: app_commands.Range[int, 1, 10],
        available: bool,
    ):
        option = await self._option(tournament_id, option_number)
        if option is None or option["guild_id"] != interaction.guild_id:
            await interaction.response.send_message(
                "❌ That date option was not found.",
                ephemeral=True,
            )
            return
        if option["status"] != "open":
            await interaction.response.send_message(
                "🔒 That date option is closed.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """INSERT INTO event_date_availability(
                   date_option_id,user_id,available,updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(date_option_id,user_id) DO UPDATE SET
                   available=excluded.available,
                   updated_at=excluded.updated_at""",
            (option["id"], interaction.user.id, int(available), utc_now()),
        )
        await interaction.response.send_message(
            f"{'✅ Available' if available else '❌ Unavailable'} saved for "
            f"**{option['tournament_name']} — Option {option_number}**.",
            ephemeral=True,
        )

    @planner.command(
        name="view",
        description="Show event date options and availability overlap.",
    )
    async def view(self, interaction: discord.Interaction, tournament_id: int):
        event = await self.bot.db.fetchone(
            "SELECT id,name FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        if event is None:
            await interaction.response.send_message(
                "❌ That event does not belong to this server.",
                ephemeral=True,
            )
            return
        rows = await self.bot.db.fetchall(
            """SELECT o.*,
                      SUM(CASE WHEN a.available=1 THEN 1 ELSE 0 END) yes_count,
                      COUNT(a.user_id) response_count
               FROM event_date_options o
               LEFT JOIN event_date_availability a ON a.date_option_id=o.id
               WHERE o.tournament_id=?
               GROUP BY o.id ORDER BY o.option_number""",
            (tournament_id,),
        )
        embed = discord.Embed(
            title=f"📅 {event['name']} — Availability",
            description=(
                "Choose the date you can attend with "
                "`/event-availability respond`."
            ),
            color=discord.Color.blurple(),
        )
        for row in rows:
            starts = datetime.fromisoformat(row["starts_at"])
            embed.add_field(
                name=f"Option {row['option_number']} · {row['status'].title()}",
                value=(
                    f"{discord.utils.format_dt(starts, 'F')}\n"
                    f"✅ **{int(row['yes_count'] or 0)}** available · "
                    f"🗳️ **{int(row['response_count'] or 0)}** responses"
                    + (f"\n{row['label']}" if row["label"] else "")
                ),
                inline=False,
            )
        await interaction.response.send_message(
            embed=embed,
            ephemeral=not await require_staff(interaction, silent=True),
        )

    @planner.command(
        name="confirm",
        description="Confirm the winning date and close the planner.",
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        option_number: app_commands.Range[int, 1, 10],
    ):
        if not await require_staff(interaction):
            return
        option = await self._option(tournament_id, option_number)
        if option is None or option["guild_id"] != interaction.guild_id:
            await interaction.response.send_message(
                "❌ That date option was not found.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """UPDATE event_date_options
               SET status=CASE WHEN option_number=? THEN 'selected'
                               ELSE 'closed' END
               WHERE tournament_id=?""",
            (option_number, tournament_id),
        )
        await self.bot.db.execute(
            """INSERT INTO event_settings(tournament_id,start_at)
               VALUES(?,?)
               ON CONFLICT(tournament_id) DO UPDATE SET
                   start_at=excluded.start_at""",
            (tournament_id, option["starts_at"]),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "event_availability.confirmed",
            f"event={tournament_id};option={option_number}",
        )
        starts = datetime.fromisoformat(option["starts_at"])
        await interaction.response.send_message(
            f"✅ **{option['tournament_name']}** confirmed for "
            f"{discord.utils.format_dt(starts, 'F')}.",
            ephemeral=False,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(EventAvailabilityCog(bot))
