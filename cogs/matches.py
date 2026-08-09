from __future__ import annotations

import asyncio
import discord
from discord import app_commands
from discord.ext import commands

from checks import require_match_participant, require_staff, serialized
from competition_integrity import protected_match_count


def round_robin(team_ids: list[int]) -> list[list[tuple[int, int]]]:
    teams = team_ids[:]
    if len(teams) % 2:
        teams.append(-1)
    rounds = []
    for _ in range(len(teams) - 1):
        pairs = []
        for i in range(len(teams) // 2):
            a, b = teams[i], teams[-1 - i]
            if a != -1 and b != -1:
                pairs.append((a, b))
        rounds.append(pairs)
        teams = [teams[0], teams[-1], *teams[1:-1]]
    return rounds


class MatchCog(commands.Cog):
    match = app_commands.Group(name="match", description="Generate and record matches.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._result_lock = asyncio.Lock()

    @match.command(name="generate-round-robin", description="Generate the full schedule.")
    async def generate(self, interaction: discord.Interaction, tournament_id: int, replace_existing: bool = False):
        if not await require_staff(interaction):
            return
        teams = await self.bot.db.fetchall("SELECT id FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
        if len(teams) < 2:
            await interaction.response.send_message("❌ Need at least two teams.", ephemeral=True)
            return
        if replace_existing:
            protected = await protected_match_count(
                self.bot.db, tournament_id
            )
            if protected:
                await interaction.response.send_message(
                    f"🔒 Schedule replacement blocked: **{protected}** match(es) "
                    "contain official evidence or statistics. Archive or void "
                    "them through the Commissioner workflow instead.",
                    ephemeral=True,
                )
                return
            await self.bot.db.execute("DELETE FROM matches WHERE tournament_id=?", (tournament_id,))
        event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=?", (tournament_id,))
        rounds = round_robin([row["id"] for row in teams])
        count = 0
        for round_no, pairs in enumerate(rounds, 1):
            for a, b in pairs:
                await self.bot.db.execute(
                    "INSERT INTO matches(tournament_id,round_number,team1_id,team2_id,best_of) VALUES(?,?,?,?,?)",
                    (tournament_id, round_no, a, b, event["best_of"] if event else 3),
                )
                count += 1
        await interaction.response.send_message(f"✅ Generated {count} matches across {len(rounds)} rounds.", ephemeral=True)

    @match.command(name="schedule", description="Show the match schedule.")
    async def schedule(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """
            SELECT m.*, t1.name AS team1_name, t1.emoji AS team1_emoji,
                   t2.name AS team2_name, t2.emoji AS team2_emoji
            FROM matches m
            JOIN teams t1 ON t1.id=m.team1_id
            JOIN teams t2 ON t2.id=m.team2_id
            WHERE m.tournament_id=?
            ORDER BY m.round_number,m.schedule_order,m.id
            """,
            (tournament_id,),
        )
        text = "\n".join(
            f"**Match {row['id']} — Round {row['round_number']}**\n{row['team1_emoji']} {row['team1_name']} vs {row['team2_emoji']} {row['team2_name']} — BO{row['best_of']} — {row['status']}"
            for row in rows
        ) or "No matches."
        await interaction.response.send_message(text[:4000])

    @match.command(name="report", description="Report a Best-of series result.")
    async def report(
        self,
        interaction: discord.Interaction,
        match_id: int,
        team1_score: app_commands.Range[int, 0, 99],
        team2_score: app_commands.Range[int, 0, 99],
        screenshot: discord.Attachment | None = None,
    ):
        if not await require_match_participant(
            interaction,
            match_id,
        ):
            return

        row = await self.bot.db.fetchone("SELECT * FROM matches WHERE id=?", (match_id,))
        wins_needed = row["best_of"] // 2 + 1 if row else 0
        if (not row or row["status"] == "completed" or team1_score == team2_score
                or max(team1_score, team2_score) != wins_needed
                or min(team1_score, team2_score) >= wins_needed):
            await interaction.response.send_message(
                f"Invalid result. A best-of-{row['best_of'] if row else '?'} ends when one team reaches {wins_needed} wins.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "UPDATE matches SET team1_score=?,team2_score=?,status='reported',reported_by=?,screenshot_url=? WHERE id=?",
            (team1_score, team2_score, interaction.user.id, screenshot.url if screenshot else None, match_id),
        )
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "match.report", str(match_id))
        await interaction.response.send_message("✅ Result reported and waiting for approval.", ephemeral=True)

    @match.command(name="approve", description="Staff: approve a reported match result.")
    @serialized("_result_lock")
    async def approve(self, interaction: discord.Interaction, match_id: int):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone("SELECT * FROM matches WHERE id=?", (match_id,))
        if not row or row["status"] != "reported":
            await interaction.response.send_message("❌ Match is not waiting for approval.", ephemeral=True)
            return
        await self.bot.db.execute(
            "UPDATE matches SET status='completed',approved_by=? WHERE id=?",
            (interaction.user.id, match_id),
        )
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "match.approve", str(match_id))
        await interaction.response.send_message("✅ Match approved. Standings updated.", ephemeral=True)

    @match.command(name="standings", description="Show team standings.")
    async def standings(self, interaction: discord.Interaction, tournament_id: int):
        teams = await self.bot.db.fetchall("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
        table = {row["id"]: {"name": row["name"], "emoji": row["emoji"], "p": 0, "w": 0, "l": 0, "pts": 0, "gf": 0, "ga": 0} for row in teams}
        matches = await self.bot.db.fetchall("SELECT * FROM matches WHERE tournament_id=? AND status='completed'", (tournament_id,))
        for match in matches:
            a, b = table[match["team1_id"]], table[match["team2_id"]]
            a["p"] += 1; b["p"] += 1
            a["gf"] += match["team1_score"]; a["ga"] += match["team2_score"]
            b["gf"] += match["team2_score"]; b["ga"] += match["team1_score"]
            if match["team1_score"] > match["team2_score"]:
                a["w"] += 1; a["pts"] += 3; b["l"] += 1
            else:
                b["w"] += 1; b["pts"] += 3; a["l"] += 1
        ordered = sorted(table.values(), key=lambda x: (x["pts"], x["gf"]-x["ga"], x["gf"]), reverse=True)
        lines = [
            f"**{i}.** {row['emoji']} {row['name']} — {row['pts']} pts | W{row['w']} L{row['l']} | GD {row['gf']-row['ga']:+}"
            for i, row in enumerate(ordered, 1)
        ]
        await interaction.response.send_message(embed=discord.Embed(title="📊 Standings", description="\n".join(lines), color=discord.Color.gold()))


async def setup(bot: commands.Bot):
    await bot.add_cog(MatchCog(bot))
