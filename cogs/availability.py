from __future__ import annotations
from datetime import date

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class AvailabilityCog(commands.Cog):
    availability = app_commands.Group(name="availability", description="Weekly player availability.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @availability.command(name="set", description="Set your availability.")
    async def set_status(self, interaction: discord.Interaction, status: str, week_key: str | None = None):
        status = status.lower().strip()
        if status not in {"available","maybe","unavailable"}:
            await interaction.response.send_message("❌ Use available, maybe, or unavailable.", ephemeral=True)
            return
        week_key = week_key or date.today().isoformat()
        await self.bot.db.execute(
            """
            INSERT INTO availability(guild_id,user_id,week_key,status,updated_at)
            VALUES(?,?,?,?,?)
            ON CONFLICT(guild_id,user_id,week_key) DO UPDATE SET status=excluded.status,updated_at=excluded.updated_at
            """,
            (interaction.guild_id, interaction.user.id, week_key, status, utc_now()),
        )
        await interaction.response.send_message(f"✅ Availability set to **{status}** for `{week_key}`.", ephemeral=True)

    @availability.command(name="report", description="Show availability totals.")
    async def report(self, interaction: discord.Interaction, week_key: str | None = None):
        if not await require_staff(interaction):
            return
        week_key = week_key or date.today().isoformat()
        rows = await self.bot.db.fetchall(
            "SELECT * FROM availability WHERE guild_id=? AND week_key=? ORDER BY status,user_id",
            (interaction.guild_id, week_key),
        )
        groups = {"available":[],"maybe":[],"unavailable":[]}
        for row in rows:
            groups[row["status"]].append(f"<@{row['user_id']}>")
        embed = discord.Embed(title=f"📅 Availability — {week_key}", color=discord.Color.green())
        for key in groups:
            embed.add_field(name=f"{key.title()} ({len(groups[key])})", value="\n".join(groups[key]) or "None", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(AvailabilityCog(bot))
