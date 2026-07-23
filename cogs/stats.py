from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


def points(goals: int, assists: int, interceptions: int, saves: int, wins: int, mvps: int) -> int:
    return goals*3 + assists*2 + interceptions + saves + wins*2 + mvps*2


class StatsCog(commands.Cog):
    stats = app_commands.Group(name="stats", description="Placement stats and rankings.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @stats.command(name="set", description="Enter one Discord member's event totals.")
    async def set_stats(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        member: discord.Member,
        goals: int = 0,
        assists: int = 0,
        interceptions: int = 0,
        saves: int = 0,
        wins: int = 0,
        mvps: int = 0,
    ):
        if not await require_staff(interaction):
            return
        roster = await self.bot.db.fetchone(
            "SELECT * FROM roster_members WHERE tournament_id=? AND user_id=?",
            (tournament_id, member.id),
        )
        if not roster:
            await interaction.response.send_message("❌ Member is not rostered.", ephemeral=True)
            return
        total = points(goals, assists, interceptions, saves, wins, mvps)
        await self.bot.db.execute(
            """
            INSERT INTO player_event_stats(tournament_id,team_id,user_id,display_name,goals,assists,interceptions,saves,wins,mvps,performance_points,updated_by,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(tournament_id,display_name) DO UPDATE SET
                goals=excluded.goals,assists=excluded.assists,interceptions=excluded.interceptions,
                saves=excluded.saves,wins=excluded.wins,mvps=excluded.mvps,
                performance_points=excluded.performance_points,updated_by=excluded.updated_by,updated_at=excluded.updated_at
            """,
            (tournament_id, roster["team_id"], member.id, member.display_name, goals, assists, interceptions, saves, wins, mvps, total, interaction.user.id, utc_now()),
        )
        await interaction.response.send_message(f"✅ Saved **{member.display_name}** — **{total} points**.", ephemeral=True)

    @stats.command(name="leaderboard", description="Show raw performance points.")
    async def leaderboard(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            "SELECT * FROM player_event_stats WHERE tournament_id=? ORDER BY performance_points DESC,goals DESC,assists DESC",
            (tournament_id,),
        )
        text = "\n".join(
            f"**{i}.** {row['display_name']} — **{row['performance_points']} pts**"
            for i, row in enumerate(rows, 1)
        ) or "No stats."
        await interaction.response.send_message(embed=discord.Embed(title="📊 Performance Leaderboard", description=text[:4000], color=discord.Color.gold()))

    @stats.command(name="calculate-placement", description="Generate the Top 25 from team finish and player points.")
    async def calculate(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction):
            return
        teams = await self.bot.db.fetchall("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
        if len(teams) != 6:
            await interaction.response.send_message("❌ Exactly six teams are required.", ephemeral=True)
            return
        # Calculate team standings from completed matches
        standing = {t["id"]: {"team": t, "pts": 0, "gd": 0, "gf": 0} for t in teams}
        matches = await self.bot.db.fetchall("SELECT * FROM matches WHERE tournament_id=? AND status='completed'", (tournament_id,))
        for m in matches:
            a, b = standing[m["team1_id"]], standing[m["team2_id"]]
            a["gf"] += m["team1_score"]; b["gf"] += m["team2_score"]
            a["gd"] += m["team1_score"] - m["team2_score"]
            b["gd"] += m["team2_score"] - m["team1_score"]
            if m["team1_score"] > m["team2_score"]:
                a["pts"] += 3
            else:
                b["pts"] += 3
        ordered = sorted(standing.values(), key=lambda x: (x["pts"], x["gd"], x["gf"]), reverse=True)
        roster_count = await self.bot.db.fetchone("SELECT COUNT(*) AS total FROM roster_members WHERE tournament_id=? AND is_sub=0", (tournament_id,))
        stats_count = await self.bot.db.fetchone("SELECT COUNT(*) AS total FROM player_event_stats WHERE tournament_id=?", (tournament_id,))
        if stats_count["total"] < roster_count["total"]:
            await interaction.response.send_message(
                f"❌ Stats missing. Entered {stats_count['total']} of {roster_count['total']} players.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute("DELETE FROM placement_rankings WHERE tournament_id=?", (tournament_id,))
        rank = 1
        for team_position, item in enumerate(ordered, 1):
            players = await self.bot.db.fetchall(
                "SELECT * FROM player_event_stats WHERE tournament_id=? AND team_id=? ORDER BY performance_points DESC,goals DESC,assists DESC,interceptions DESC,saves DESC",
                (tournament_id, item["team"]["id"]),
            )
            for player in players:
                rank_number = rank if team_position <= 5 else None
                await self.bot.db.execute(
                    "INSERT INTO placement_rankings(tournament_id,rank_number,team_position,team_id,user_id,display_name,performance_points,generated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (tournament_id, rank_number, team_position, item["team"]["id"], player["user_id"], player["display_name"], player["performance_points"], utc_now()),
                )
                if team_position <= 5:
                    rank += 1
        await interaction.response.send_message("✅ Top 25 placement generated.", ephemeral=True)

    @stats.command(name="placement", description="Show the saved Top 25 placement.")
    async def placement(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """
            SELECT p.*,t.emoji AS team_emoji
            FROM placement_rankings p JOIN teams t ON t.id=p.team_id
            WHERE p.tournament_id=?
            ORDER BY CASE WHEN p.rank_number IS NULL THEN 999 ELSE p.rank_number END
            """,
            (tournament_id,),
        )
        lines = []
        for row in rows:
            rank = f"#{row['rank_number']}" if row["rank_number"] else "Unranked"
            player = f"<@{row['user_id']}>" if row["user_id"] else row["display_name"]
            lines.append(f"**{rank}** — {row['team_emoji']} {player} — {row['performance_points']} pts")
        await interaction.response.send_message(embed=discord.Embed(title="🏆 Official Top 25 Placement", description="\n".join(lines)[:4000], color=discord.Color.gold()))


async def setup(bot: commands.Bot):
    await bot.add_cog(StatsCog(bot))
