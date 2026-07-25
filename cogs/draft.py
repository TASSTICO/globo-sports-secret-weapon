from __future__ import annotations
import json

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class DraftCog(commands.Cog):
    draft = app_commands.Group(name="draft", description="Captain draft management.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @draft.command(name="start", description="Start a draft using team IDs in pick order.")
    async def start(self, interaction: discord.Interaction, tournament_id: int, team_ids_csv: str):
        if not await require_staff(interaction):
            return
        try:
            order = [int(x.strip()) for x in team_ids_csv.split(",") if x.strip()]
        except ValueError:
            await interaction.response.send_message("❌ Use comma-separated team IDs.", ephemeral=True)
            return
        await self.bot.db.execute(
            """
            INSERT INTO draft_state(tournament_id,current_pick,status,pick_order,updated_at)
            VALUES(?,0,'active',?,?)
            ON CONFLICT(tournament_id) DO UPDATE SET current_pick=0,status='active',pick_order=excluded.pick_order,updated_at=excluded.updated_at
            """,
            (tournament_id, json.dumps(order), utc_now()),
        )
        await interaction.response.send_message("✅ Draft started.", ephemeral=True)

    @draft.command(name="pick", description="Record the next draft pick.")
    async def pick(self, interaction: discord.Interaction, tournament_id: int, member: discord.Member):
        state = await self.bot.db.fetchone("SELECT * FROM draft_state WHERE tournament_id=?", (tournament_id,))
        if not state or state["status"] != "active":
            await interaction.response.send_message("❌ Draft is not active.", ephemeral=True)
            return
        order = json.loads(state["pick_order"])
        if not order:
            await interaction.response.send_message("❌ Draft order is empty.", ephemeral=True)
            return
        team_id = order[state["current_pick"] % len(order)]
        team = await self.bot.db.fetchone("SELECT * FROM teams WHERE id=?", (team_id,))
        if not team or team["captain_id"] != interaction.user.id:
            await interaction.response.send_message("❌ It is not your pick.", ephemeral=True)
            return
        existing = await self.bot.db.fetchone("SELECT * FROM draft_picks WHERE tournament_id=? AND user_id=?", (tournament_id, member.id))
        if existing:
            await interaction.response.send_message("❌ Player already drafted.", ephemeral=True)
            return
        pick_no = state["current_pick"] + 1
        player_cog = self.bot.get_cog("PlayerCog")
        position = (
            await player_cog.registered_position(member)
            if player_cog else None
        )
        if not position:
            await interaction.response.send_message(
                "That player must choose exactly one Position role before being drafted.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "INSERT INTO draft_picks(tournament_id,pick_number,team_id,user_id,display_name,picked_at) VALUES(?,?,?,?,?,?)",
            (tournament_id, pick_no, team_id, member.id, member.display_name, utc_now()),
        )
        await self.bot.db.execute(
            "INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub) VALUES(?,?,?,?,?,0)",
            (tournament_id, team_id, member.id, member.display_name, position),
        )
        await self.bot.db.execute("UPDATE draft_state SET current_pick=?,updated_at=? WHERE tournament_id=?", (pick_no, utc_now(), tournament_id))
        await interaction.response.send_message(f"✅ {team['emoji']} **{team['name']}** selected {member.mention}.")

    @draft.command(name="status", description="Show draft progress.")
    async def status(self, interaction: discord.Interaction, tournament_id: int):
        picks = await self.bot.db.fetchall(
            """
            SELECT d.*,t.name AS team_name,t.emoji AS team_emoji
            FROM draft_picks d JOIN teams t ON t.id=d.team_id
            WHERE d.tournament_id=? ORDER BY d.pick_number
            """,
            (tournament_id,),
        )
        await interaction.response.send_message(
            "\n".join(f"`{row['pick_number']}` {row['team_emoji']} {row['team_name']} — <@{row['user_id']}>" for row in picks) or "No picks yet."
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(DraftCog(bot))
