from __future__ import annotations

from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class AvailabilityActionModal(discord.ui.Modal):
    def __init__(self, cog: "EventAvailabilityCog", action: str):
        title = {
            "yes": "✅ Mark Available",
            "no": "❌ Mark Unavailable",
            "view": "📅 View Event Dates",
        }[action]
        super().__init__(title=title)
        self.cog = cog
        self.action = action

    tournament_id = discord.ui.TextInput(
        label="Event ID",
        placeholder="Example: 2",
        required=True,
        max_length=10,
    )
    option_number = discord.ui.TextInput(
        label="Option number",
        placeholder="Example: 1",
        required=False,
        max_length=2,
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            tournament_id = int(str(self.tournament_id).strip())
        except ValueError:
            await interaction.response.send_message(
                "❌ Event ID must be a number.",
                ephemeral=True,
            )
            return

        if self.action == "view":
            await self.cog.send_availability_view(
                interaction,
                tournament_id,
                private=True,
            )
            return

        try:
            option_number = int(str(self.option_number).strip())
        except ValueError:
            await interaction.response.send_message(
                "❌ Option number must be a number.",
                ephemeral=True,
            )
            return

        await self.cog.record_availability_response(
            interaction,
            tournament_id,
            option_number,
            available=self.action == "yes",
        )


class EventAvailabilityPanelView(discord.ui.View):
    def __init__(self, cog: "EventAvailabilityCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="View Dates",
        emoji="📅",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:event_availability:view",
    )
    async def view_dates(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            AvailabilityActionModal(self.cog, "view")
        )

    @discord.ui.button(
        label="I Can Attend",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:event_availability:yes",
    )
    async def mark_available(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            AvailabilityActionModal(self.cog, "yes")
        )

    @discord.ui.button(
        label="Cannot Attend",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="globo:event_availability:no",
    )
    async def mark_unavailable(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            AvailabilityActionModal(self.cog, "no")
        )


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


    async def cog_load(self) -> None:
        self.bot.add_view(EventAvailabilityPanelView(self))

    async def record_availability_response(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        option_number: int,
        *,
        available: bool,
    ) -> None:
        if option_number < 1 or option_number > 10:
            await interaction.response.send_message(
                "❌ Option number must be between 1 and 10.",
                ephemeral=True,
            )
            return
        option = await self._option(tournament_id, option_number)
        if option is None or option["guild_id"] != interaction.guild_id:
            await interaction.response.send_message(
                "❌ That date option was not found in this server.",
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
        starts = datetime.fromisoformat(option["starts_at"])
        await interaction.response.send_message(
            (
                "✅ Availability saved"
                if available
                else "❌ Unavailability saved"
            )
            + f" for **{option['tournament_name']} — Option {option_number}**\n"
            + f"{discord.utils.format_dt(starts, 'F')} "
            + f"({discord.utils.format_dt(starts, 'R')})",
            ephemeral=True,
        )

    async def send_availability_view(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        *,
        private: bool,
    ) -> None:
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
                      SUM(CASE WHEN a.available=0 THEN 1 ELSE 0 END) no_count,
                      COUNT(a.user_id) response_count
               FROM event_date_options o
               LEFT JOIN event_date_availability a ON a.date_option_id=o.id
               WHERE o.tournament_id=?
               GROUP BY o.id ORDER BY o.option_number""",
            (tournament_id,),
        )
        embed = discord.Embed(
            title=f"📅 {event['name']} — Date Planning",
            description=(
                "Press **I Can Attend** or **Cannot Attend**, then enter the "
                "Event ID and option number shown below."
            ),
            color=discord.Color.blurple(),
        )
        if not rows:
            embed.description = (
                "No date options have been posted yet. Staff can add them with "
                "`/event-availability propose`."
            )
        for row in rows:
            starts = datetime.fromisoformat(row["starts_at"])
            embed.add_field(
                name=f"Option {row['option_number']} · {row['status'].title()}",
                value=(
                    f"{discord.utils.format_dt(starts, 'F')}\n"
                    f"✅ **{int(row['yes_count'] or 0)}** can attend · "
                    f"❌ **{int(row['no_count'] or 0)}** cannot · "
                    f"🗳️ **{int(row['response_count'] or 0)}** responses"
                    + (f"\n{row['label']}" if row["label"] else "")
                ),
                inline=False,
            )
        await interaction.response.send_message(
            embed=embed,
            view=EventAvailabilityPanelView(self),
            ephemeral=private,
        )

    async def _option(self, tournament_id: int, option_number: int):
        return await self.bot.db.fetchone(
            """SELECT o.*,t.guild_id,t.name tournament_name
               FROM event_date_options o
               JOIN tournaments t ON t.id=o.tournament_id
               WHERE o.tournament_id=? AND o.option_number=?""",
            (tournament_id, option_number),
        )


    @planner.command(
        name="post-panel",
        description="Post a player-friendly date planning panel in this channel.",
    )
    async def post_panel(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction):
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
        rows = await self.bot.db.fetchall(
            """SELECT option_number,starts_at,label,status
               FROM event_date_options
               WHERE tournament_id=?
               ORDER BY option_number""",
            (tournament_id,),
        )
        embed = discord.Embed(
            title="📅 GLOBO SPORTS — EVENT DATE PLANNER",
            description=(
                f"**Event ID:** `{tournament_id}`\n"
                f"**Event:** {event['name']}\n\n"
                "Pick the date you can actually attend. This helps staff choose "
                "the cleanest event night with the least chaos."
            ),
            color=discord.Color.gold(),
        )
        if rows:
            lines = []
            for row in rows:
                starts = datetime.fromisoformat(row["starts_at"])
                lines.append(
                    f"**Option {row['option_number']}** — "
                    f"{discord.utils.format_dt(starts, 'F')}"
                    + (f"\n{row['label']}" if row["label"] else "")
                )
            embed.add_field(
                name="🗓️ Available Dates",
                value="\n\n".join(lines)[:1024],
                inline=False,
            )
        else:
            embed.add_field(
                name="🗓️ Available Dates",
                value="Staff has not added options yet.",
                inline=False,
            )
        embed.add_field(
            name="How To Vote",
            value=(
                "1. Press **View Dates** if you need the list again.\n"
                "2. Press **I Can Attend** or **Cannot Attend**.\n"
                "3. Enter the Event ID and option number."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports · Date planning built for low-stress scheduling"
        )
        await interaction.response.send_message(
            "✅ Date planner posted.",
            ephemeral=True,
        )
        await interaction.channel.send(
            embed=embed,
            view=EventAvailabilityPanelView(self),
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
