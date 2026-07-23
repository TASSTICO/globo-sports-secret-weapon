from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class Top25Cog(commands.Cog):
    top25 = app_commands.Group(name="top25", description="Top 25 ladder challenges.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @top25.command(name="challenge", description="Challenge a player up to three ranks above.")
    async def challenge(self, interaction: discord.Interaction, defender: discord.Member):
        challenger = await self.bot.db.fetchone(
            "SELECT * FROM placement_rankings WHERE user_id=? AND rank_number IS NOT NULL ORDER BY generated_at DESC LIMIT 1",
            (interaction.user.id,),
        )
        target = await self.bot.db.fetchone(
            "SELECT * FROM placement_rankings WHERE user_id=? AND rank_number IS NOT NULL ORDER BY generated_at DESC LIMIT 1",
            (defender.id,),
        )
        if not challenger or not target:
            await interaction.response.send_message("❌ Both players must currently be ranked.", ephemeral=True)
            return
        if not (1 <= challenger["rank_number"] - target["rank_number"] <= 3):
            await interaction.response.send_message("❌ You may challenge only 1–3 ranks above.", ephemeral=True)
            return
        active = await self.bot.db.fetchone(
            "SELECT * FROM challenges WHERE status IN ('pending','accepted') AND (challenger_id=? OR defender_id=? OR challenger_id=? OR defender_id=?)",
            (interaction.user.id, interaction.user.id, defender.id, defender.id),
        )
        if active:
            await interaction.response.send_message("❌ One of these players already has an active challenge.", ephemeral=True)
            return
        challenge_id = await self.bot.db.execute(
            "INSERT INTO challenges(guild_id,challenger_id,defender_id,challenger_rank,defender_rank,status,created_at) VALUES(?,?,?,?,?,'pending',?)",
            (interaction.guild_id, interaction.user.id, defender.id, challenger["rank_number"], target["rank_number"], utc_now()),
        )
        await interaction.response.send_message(f"⚔️ Challenge `{challenge_id}` issued to {defender.mention}.")

    @top25.command(name="accept", description="Accept a pending challenge.")
    async def accept(self, interaction: discord.Interaction, challenge_id: int):
        row = await self.bot.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        if not row or row["defender_id"] != interaction.user.id or row["status"] != "pending":
            await interaction.response.send_message("❌ Challenge not available.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE challenges SET status='accepted' WHERE id=?", (challenge_id,))
        await interaction.response.send_message("✅ Challenge accepted.")

    @top25.command(name="complete", description="Complete a challenge and update ranks.")
    async def complete(self, interaction: discord.Interaction, challenge_id: int, winner: discord.Member):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        if not row or row["status"] not in ("pending", "accepted"):
            await interaction.response.send_message("❌ Challenge not active.", ephemeral=True)
            return
        if winner.id == row["challenger_id"]:
            # Swap challenger and defender rank numbers in latest placement table
            challenger = await self.bot.db.fetchone(
                "SELECT * FROM placement_rankings WHERE user_id=? AND rank_number=? ORDER BY generated_at DESC LIMIT 1",
                (row["challenger_id"], row["challenger_rank"]),
            )
            defender = await self.bot.db.fetchone(
                "SELECT * FROM placement_rankings WHERE user_id=? AND rank_number=? ORDER BY generated_at DESC LIMIT 1",
                (row["defender_id"], row["defender_rank"]),
            )
            if challenger and defender:
                await self.bot.db.execute(
                    "UPDATE placement_rankings SET rank_number=-1 WHERE tournament_id=? AND display_name=?",
                    (challenger["tournament_id"], challenger["display_name"]),
                )
                await self.bot.db.execute(
                    "UPDATE placement_rankings SET rank_number=? WHERE tournament_id=? AND display_name=?",
                    (row["challenger_rank"], defender["tournament_id"], defender["display_name"]),
                )
                await self.bot.db.execute(
                    "UPDATE placement_rankings SET rank_number=? WHERE tournament_id=? AND display_name=?",
                    (row["defender_rank"], challenger["tournament_id"], challenger["display_name"]),
                )
        await self.bot.db.execute("UPDATE challenges SET status='completed',completed_at=? WHERE id=?", (utc_now(), challenge_id))
        await interaction.response.send_message("🏆 Challenge completed and ladder updated.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Top25Cog(bot))
