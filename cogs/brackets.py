from __future__ import annotations

import asyncio
from collections import defaultdict

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class BracketCog(commands.Cog):
    bracket = app_commands.Group(name="bracket", description="Automated elimination brackets.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def _create_round(self, tournament_id: int, teams: list[int], round_number: int) -> int:
        phase = "final" if len(teams) <= 2 else "elimination"
        event = await self.bot.db.fetchone(
            "SELECT best_of FROM tournaments WHERE id=?", (tournament_id,)
        )
        best_of = int(event["best_of"]) if event else 3
        phase_row = await self.bot.db.fetchone(
            "SELECT id FROM event_phases WHERE tournament_id=? AND phase_key=?",
            (tournament_id, f"{phase}_{round_number}"),
        )
        if phase_row:
            phase_id = phase_row["id"]
        else:
            phase_id = await self.bot.db.execute(
                """INSERT INTO event_phases(
                   tournament_id,phase_key,phase_order,format,best_of,status,
                   configuration,created_at)
                   VALUES(?,?,?,?,?,'active','{}',?)""",
                (
                    tournament_id, f"{phase}_{round_number}", round_number,
                    "single_elimination", best_of, utc_now(),
                ),
            )
        round_id = await self.bot.db.execute(
            """INSERT INTO bracket_rounds(tournament_id,round_number,phase,status,created_at)
               VALUES(?,?,?,'active',?)""", (tournament_id, round_number, phase, utc_now()))
        position = 0
        for index in range(0, len(teams), 2):
            position += 1
            team1 = teams[index]
            team2 = teams[index + 1] if index + 1 < len(teams) else None
            match_id = await self.bot.db.execute(
                """INSERT INTO bracket_matches(bracket_round_id,tournament_id,position,team1_id,team2_id,
                   status,created_at) VALUES(?,?,?,?,?,'scheduled',?)""",
                (round_id, tournament_id, position, team1, team2, utc_now()))
            if team2 is None:
                await self.bot.db.execute(
                    """UPDATE bracket_matches SET winner_id=?,status='completed',completed_at=? WHERE id=?""",
                    (team1, utc_now(), match_id))
            else:
                await self.bot.db.execute(
                    """INSERT INTO matches(
                       tournament_id,round_number,team1_id,team2_id,best_of,
                       status,schedule_order,phase_id,bracket_match_id,
                       evidence_state,lifecycle_state)
                       VALUES(?,?,?,?,?,'scheduled',?,?,?,?,?)""",
                    (
                        tournament_id, round_number, team1, team2, best_of,
                        position, phase_id, match_id, "missing", "scheduled",
                    ),
                )
        return round_id

    async def _advance(self, tournament_id: int) -> int | None:
        current = await self.bot.db.fetchone(
            "SELECT * FROM bracket_rounds WHERE tournament_id=? AND status='active' ORDER BY round_number DESC LIMIT 1",
            (tournament_id,))
        if not current:
            return None
        pending = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM bracket_matches WHERE bracket_round_id=? AND status!='completed'",
            (current["id"],))
        if pending["total"]:
            return None
        await self.bot.db.execute("UPDATE bracket_rounds SET status='completed',completed_at=? WHERE id=?",
                                  (utc_now(), current["id"]))
        await self.bot.db.execute(
            """UPDATE event_phases SET status='completed',completed_at=?
               WHERE tournament_id=? AND phase_order=?""",
            (utc_now(), tournament_id, current["round_number"]),
        )
        event = await self.bot.db.fetchone("SELECT format FROM tournaments WHERE id=?", (tournament_id,))
        max_losses = 1
        active = await self.bot.db.fetchall(
            """SELECT team_id,losses,seed FROM bracket_entries
               WHERE tournament_id=? AND losses<? ORDER BY losses,seed""", (tournament_id, max_losses))
        if len(active) <= 1:
            champion = active[0]["team_id"] if active else None
            await self.bot.db.execute("UPDATE tournaments SET status='completed' WHERE id=?", (tournament_id,))
            return champion
        await self._create_round(tournament_id, [row["team_id"] for row in active], current["round_number"] + 1)
        return None

    @bracket.command(name="generate", description="Generate a single- or double-elimination bracket from team IDs.")
    async def generate(self, interaction: discord.Interaction, tournament_id: int,
                       seeded_team_ids: str = ""):
        if not await require_staff(interaction):
            return
        async with self._locks[tournament_id]:
            event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=?", (tournament_id,))
            if not event or event["format"].replace("-", "_") != "single_elimination":
                await interaction.response.send_message(
                    "Only audited `single_elimination` brackets are currently enabled. "
                    "Double elimination remains disabled until a true winners/losers "
                    "bracket passes production tests.", ephemeral=True)
                return
            existing = await self.bot.db.fetchone(
                "SELECT COUNT(*) total FROM bracket_rounds WHERE tournament_id=?", (tournament_id,))
            if existing["total"]:
                await interaction.response.send_message("A bracket already exists for this event.", ephemeral=True)
                return
            teams = await self.bot.db.fetchall("SELECT id FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
            default_ids = [row["id"] for row in teams]
            try:
                ids = [int(value.strip()) for value in seeded_team_ids.split(",") if value.strip()] or default_ids
            except ValueError:
                await interaction.response.send_message("Seeds must be comma-separated team IDs.", ephemeral=True)
                return
            if len(ids) < 2 or sorted(ids) != sorted(default_ids):
                await interaction.response.send_message("Seeds must contain every event team exactly once.", ephemeral=True)
                return
            for seed, team_id in enumerate(ids, 1):
                await self.bot.db.execute(
                    "INSERT INTO bracket_entries(tournament_id,team_id,seed) VALUES(?,?,?)",
                    (tournament_id, team_id, seed))
            await self._create_round(tournament_id, ids, 1)
            await self._advance(tournament_id)
            await self.bot.db.audit(interaction.guild_id, interaction.user.id, "bracket.generate", str(tournament_id))
        await interaction.response.send_message(f"Bracket generated for {len(ids)} teams.", ephemeral=True)

    @bracket.command(name="report", description="Approve an elimination result and advance the bracket.")
    async def report(self, interaction: discord.Interaction, bracket_match_id: int,
                     team1_score: app_commands.Range[int, 0, 99], team2_score: app_commands.Range[int, 0, 99]):
        if not await require_staff(interaction):
            return
        match = await self.bot.db.fetchone(
            """SELECT b.*,t.best_of FROM bracket_matches b JOIN tournaments t ON t.id=b.tournament_id
               WHERE b.id=?""", (bracket_match_id,))
        if not match:
            await interaction.response.send_message("Bracket match not found.", ephemeral=True)
            return
        async with self._locks[match["tournament_id"]]:
            match = await self.bot.db.fetchone("SELECT * FROM bracket_matches WHERE id=?", (bracket_match_id,))
            event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=?", (match["tournament_id"],))
            needed = event["best_of"] // 2 + 1
            if (match["status"] == "completed" or not match["team1_id"] or not match["team2_id"]
                    or team1_score == team2_score or max(team1_score, team2_score) != needed):
                await interaction.response.send_message(
                    f"Invalid or completed match. Best-of-{event['best_of']} requires {needed} wins.", ephemeral=True)
                return
            winner = match["team1_id"] if team1_score > team2_score else match["team2_id"]
            loser = match["team2_id"] if winner == match["team1_id"] else match["team1_id"]
            await self.bot.db.execute(
                """UPDATE bracket_matches SET winner_id=?,loser_id=?,team1_score=?,team2_score=?,status='completed',
                   reported_by=?,approved_by=?,completed_at=? WHERE id=?""",
                (winner, loser, team1_score, team2_score, interaction.user.id, interaction.user.id,
                 utc_now(), bracket_match_id))
            await self.bot.db.execute(
                """UPDATE matches SET team1_score=?,team2_score=?,status='completed',
                   lifecycle_state='official',approved_by=?
                   WHERE bracket_match_id=?""",
                (
                    team1_score, team2_score, interaction.user.id,
                    bracket_match_id,
                ),
            )
            await self.bot.db.execute(
                "UPDATE bracket_entries SET losses=losses+1 WHERE tournament_id=? AND team_id=?",
                (match["tournament_id"], loser))
            champion = await self._advance(match["tournament_id"])
            await self.bot.db.audit(interaction.guild_id, interaction.user.id, "bracket.report", str(bracket_match_id))
        champion_team = await self.bot.db.fetchone("SELECT name,emoji FROM teams WHERE id=?", (champion,)) if champion else None
        message = (f"Result approved. Champion: {champion_team['emoji']} **{champion_team['name']}**"
                   if champion_team else "Result approved; bracket advanced when the round completed.")
        await interaction.response.send_message(message, ephemeral=True)

    @bracket.command(name="view", description="Show the active elimination round.")
    async def view(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """SELECT b.*,a.name team1_name,c.name team2_name,r.round_number FROM bracket_matches b
               JOIN bracket_rounds r ON r.id=b.bracket_round_id
               LEFT JOIN teams a ON a.id=b.team1_id LEFT JOIN teams c ON c.id=b.team2_id
               WHERE b.tournament_id=? ORDER BY r.round_number,b.position""", (tournament_id,))
        lines = [f"R{row['round_number']} M{row['id']}: {row['team1_name'] or 'BYE'} vs {row['team2_name'] or 'BYE'} — {row['status']}"
                 for row in rows]
        await interaction.response.send_message("\n".join(lines)[-3900:] if lines else "No bracket exists.")


async def setup(bot: commands.Bot):
    await bot.add_cog(BracketCog(bot))
