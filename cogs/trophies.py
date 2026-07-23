from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class TrophyCog(commands.Cog):
    trophy = app_commands.Group(name="trophy", description="Awards and trophy showcase.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @trophy.command(name="award", description="Award a trophy to a player.")
    async def award(self, interaction: discord.Interaction, member: discord.Member, trophy_name: str, tournament_id: int | None = None):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            "INSERT INTO trophies(guild_id,user_id,trophy_name,tournament_id,awarded_at) VALUES(?,?,?,?,?)",
            (interaction.guild_id, member.id, trophy_name, tournament_id, utc_now()),
        )
        await interaction.response.send_message(f"🏆 Awarded **{trophy_name}** to {member.mention}.")

    @trophy.command(name="showcase", description="Show a player's trophies.")
    async def showcase(self, interaction: discord.Interaction, member: discord.Member):
        rows = await self.bot.db.fetchall(
            "SELECT * FROM trophies WHERE guild_id=? AND user_id=? ORDER BY id DESC",
            (interaction.guild_id, member.id),
        )
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🏆 {member.display_name} — Trophy Showcase",
                description="\n".join(f"• **{row['trophy_name']}**" for row in rows) or "No trophies yet.",
                color=discord.Color.gold(),
            )
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(TrophyCog(bot))
