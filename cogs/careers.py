from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class CareerCog(commands.Cog):
    career = app_commands.Group(name="career", description="Persistent player career profiles.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @career.command(name="profile", description="Show a player's approved career totals.")
    async def profile(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        profile = await self.bot.db.fetchone(
            "SELECT * FROM player_profiles WHERE guild_id=? AND user_id=?", (interaction.guild_id, member.id))
        totals = await self.bot.db.fetchone(
            """SELECT COUNT(DISTINCT match_id) matches,COALESCE(SUM(goals),0) goals,
               COALESCE(SUM(assists),0) assists,COALESCE(SUM(interceptions),0) interceptions,
               COALESCE(SUM(saves),0) saves,COALESCE(SUM(mvps),0) mvps,COALESCE(SUM(win),0) wins
               FROM career_match_stats WHERE guild_id=? AND user_id=?""", (interaction.guild_id, member.id))
        event_totals = await self.bot.db.fetchone(
            """SELECT COUNT(DISTINCT s.tournament_id) events,COALESCE(SUM(s.performance_points),0) points
               FROM player_event_stats s JOIN tournaments t ON t.id=s.tournament_id
               WHERE t.guild_id=? AND s.user_id=?""", (interaction.guild_id, member.id))
        trophies = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM trophies WHERE guild_id=? AND user_id=?", (interaction.guild_id, member.id))
        embed = discord.Embed(title=f"{member.display_name} · Career Profile", color=discord.Color.gold())
        embed.add_field(name="Rematch", value=(profile["rematch_name"] if profile and profile["rematch_name"] else "Not linked"))
        embed.add_field(name="Matches / Wins", value=f"{totals['matches']} / {totals['wins']}")
        embed.add_field(name="Events / Points", value=f"{event_totals['events']} / {event_totals['points']}")
        embed.add_field(name="Goals / Assists", value=f"{totals['goals']} / {totals['assists']}")
        embed.add_field(name="Interceptions / Saves", value=f"{totals['interceptions']} / {totals['saves']}")
        embed.add_field(name="MVPs / Trophies", value=f"{totals['mvps']} / {trophies['total']}")
        if profile and profile["player_card_url"]:
            embed.url = profile["player_card_url"]
        await interaction.response.send_message(embed=embed)

    @career.command(name="record-match", description="Record approved per-player stats for a completed match.")
    async def record_match(self, interaction: discord.Interaction, match_id: int, member: discord.Member,
                           goals: app_commands.Range[int, 0, 99] = 0,
                           assists: app_commands.Range[int, 0, 99] = 0,
                           interceptions: app_commands.Range[int, 0, 999] = 0,
                           saves: app_commands.Range[int, 0, 999] = 0,
                           mvps: app_commands.Range[int, 0, 99] = 0):
        if not await require_staff(interaction):
            return
        match = await self.bot.db.fetchone(
            """SELECT m.*,t.guild_id FROM matches m JOIN tournaments t ON t.id=m.tournament_id
               WHERE m.id=? AND m.status='completed'""", (match_id,))
        roster = await self.bot.db.fetchone(
            "SELECT team_id FROM roster_members WHERE tournament_id=? AND user_id=?",
            (match["tournament_id"], member.id)) if match else None
        if not match or not roster or roster["team_id"] not in (match["team1_id"], match["team2_id"]):
            await interaction.response.send_message("Completed match or participating player not found.", ephemeral=True)
            return
        won = int((roster["team_id"] == match["team1_id"] and match["team1_score"] > match["team2_score"]) or
                  (roster["team_id"] == match["team2_id"] and match["team2_score"] > match["team1_score"]))
        await self.bot.db.execute(
            """INSERT INTO career_match_stats(match_id,guild_id,user_id,team_id,goals,assists,
               interceptions,saves,mvps,win,approved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(match_id,user_id) DO UPDATE SET goals=excluded.goals,assists=excluded.assists,
               interceptions=excluded.interceptions,saves=excluded.saves,mvps=excluded.mvps,
               win=excluded.win,approved_at=excluded.approved_at""",
            (match_id, match["guild_id"], member.id, roster["team_id"], goals, assists,
             interceptions, saves, mvps, won, utc_now()),
        )
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "career.record_match",
                                f"match={match_id}; player={member.id}")
        await interaction.response.send_message("Approved career ledger updated.", ephemeral=True)

    @career.command(name="add-alias", description="Add a searchable historical alias to a player.")
    async def add_alias(self, interaction: discord.Interaction, member: discord.Member, alias: str):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """INSERT INTO player_aliases(guild_id,user_id,alias,created_at) VALUES(?,?,?,?)
               ON CONFLICT(guild_id,alias) DO UPDATE SET user_id=excluded.user_id""",
            (interaction.guild_id, member.id, alias.strip()[:100], utc_now()),
        )
        await interaction.response.send_message("Career alias saved.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(CareerCog(bot))
