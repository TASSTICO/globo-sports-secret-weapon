from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


def showcase_icon(name: str) -> str:
    value = name.casefold()
    if "champion" in value or "first place" in value:
        return "🏆"
    if "runner" in value or "second place" in value:
        return "🥈"
    if "third place" in value:
        return "🥉"
    if "mvp" in value:
        return "⭐"
    if "goal" in value or "golden boot" in value:
        return "⚽"
    if "assist" in value:
        return "🎯"
    if "defen" in value or "interception" in value:
        return "🛡️"
    if "save" in value or "keeper" in value:
        return "🧤"
    return "🏅"


class TrophyCog(commands.Cog):
    trophy = app_commands.Group(name="trophy", description="Awards and trophy showcase.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def podium_standings(self, tournament_id: int):
        teams = await self.bot.db.fetchall(
            "SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,)
        )
        table = {
            team["id"]: {
                "team": team, "points": 0, "wins": 0, "losses": 0,
                "gf": 0, "ga": 0,
            }
            for team in teams
        }
        matches = await self.bot.db.fetchall(
            "SELECT * FROM matches WHERE tournament_id=? AND status='completed'",
            (tournament_id,),
        )
        head_to_head = {}
        for match in matches:
            first = table[match["team1_id"]]
            second = table[match["team2_id"]]
            first["gf"] += match["team1_score"]
            first["ga"] += match["team2_score"]
            second["gf"] += match["team2_score"]
            second["ga"] += match["team1_score"]
            if match["team1_score"] > match["team2_score"]:
                first["wins"] += 1
                second["losses"] += 1
                first["points"] += 3
                head_to_head[(match["team1_id"], match["team2_id"])] = match["team1_id"]
            else:
                second["wins"] += 1
                first["losses"] += 1
                second["points"] += 3
                head_to_head[(match["team1_id"], match["team2_id"])] = match["team2_id"]
        # Primary rules: points, goal difference, goals scored. Team ID is a
        # stable final fallback; direct head-to-head is reported for staff.
        ordered = sorted(
            table.values(),
            key=lambda row: (
                row["points"], row["gf"] - row["ga"], row["gf"], -row["team"]["id"]
            ),
            reverse=True,
        )
        return ordered, head_to_head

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
            """SELECT tr.*, t.name AS tournament_name
               FROM trophies tr
               LEFT JOIN tournaments t ON t.id=tr.tournament_id
               WHERE tr.guild_id=? AND tr.user_id=?
               ORDER BY tr.id DESC""",
            (interaction.guild_id, member.id),
        )
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🏆 {member.display_name} — Trophy Showcase",
                description="\n".join(
                    f"• **{row['trophy_name']}**" for row in rows
                ) or "No trophies yet.",
                color=discord.Color.gold(),
            ),
            delete_after=120,
        )

    @trophy.command(
        name="award-podium",
        description="Award the top three teams and create their Discord podium roles.",
    )
    async def award_podium(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction):
            return
        event = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        if not event:
            await interaction.response.send_message("Tournament not found.", ephemeral=True)
            return
        incomplete = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status!='completed'",
            (tournament_id,),
        )
        if incomplete["total"]:
            await interaction.response.send_message(
                f"Finish and approve all matches first. **{incomplete['total']}** remain.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        standings, _ = await self.podium_standings(tournament_id)
        if len(standings) < 3:
            await interaction.followup.send("At least three teams are required.", ephemeral=True)
            return
        podium = (
            ("🥇", "Champions", discord.Color.gold()),
            ("🥈", "Runner-Up", discord.Color.light_grey()),
            ("🥉", "Third Place", discord.Color.from_rgb(205, 127, 50)),
        )
        summary = []
        for place, (emoji, title, color) in enumerate(podium, 1):
            team = standings[place - 1]["team"]
            role_name = f"{emoji} {event['name']} • {title}"[:100]
            role = discord.utils.get(interaction.guild.roles, name=role_name)
            if role is None:
                role = await interaction.guild.create_role(
                    name=role_name,
                    color=color,
                    mentionable=True,
                    reason=f"Globo Sports tournament {tournament_id} podium",
                )
            roster = await self.bot.db.fetchall(
                "SELECT user_id,display_name FROM roster_members "
                "WHERE tournament_id=? AND team_id=? AND user_id IS NOT NULL",
                (tournament_id, team["id"]),
            )
            assigned = 0
            trophy_name = f"{emoji} {event['name']} — {title}"
            for player in roster:
                member = interaction.guild.get_member(player["user_id"])
                if member is None:
                    try:
                        member = await interaction.guild.fetch_member(player["user_id"])
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        continue
                try:
                    await member.add_roles(role, reason=f"Globo Sports #{place} tournament finish")
                    assigned += 1
                except (discord.Forbidden, discord.HTTPException):
                    continue
                existing = await self.bot.db.fetchone(
                    """SELECT id FROM trophies WHERE guild_id=? AND user_id=?
                       AND trophy_name=? AND tournament_id=?""",
                    (interaction.guild_id, member.id, trophy_name, tournament_id),
                )
                if not existing:
                    await self.bot.db.execute(
                        """INSERT INTO trophies(guild_id,user_id,trophy_name,tournament_id,awarded_at)
                           VALUES(?,?,?,?,?)""",
                        (interaction.guild_id, member.id, trophy_name, tournament_id, utc_now()),
                    )
            summary.append(
                f"{emoji} **{team['name']}** — {assigned} players received {role.mention}"
            )
        await self.bot.db.audit(
            interaction.guild_id, interaction.user.id, "trophy.award_podium",
            f"tournament={tournament_id}",
        )
        await interaction.followup.send(
            embed=discord.Embed(
                title="🏆 Tournament Podium Awarded",
                description="\n".join(summary),
                color=discord.Color.gold(),
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(TrophyCog(bot))
