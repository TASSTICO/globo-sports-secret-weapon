from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_commissioner
from database import utc_now


class CommissionerView(discord.ui.View):
    def __init__(self, cog: "CommissionerCog", tournament_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.tournament_id = tournament_id
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id:
                item.custom_id = f"{item.custom_id}:{tournament_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await require_commissioner(interaction)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary,
                       custom_id="globo:commissioner:refresh")
    async def refresh(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.edit_message(
            embed=await self.cog.build_dashboard(self.tournament_id), view=self)

    @discord.ui.button(label="Pending Work", emoji="📋", style=discord.ButtonStyle.secondary,
                       custom_id="globo:commissioner:pending")
    async def pending(self, interaction: discord.Interaction, _: discord.ui.Button):
        reviews = await self.cog.bot.db.fetchall(
            """SELECT s.id,s.match_id,s.confidence FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id WHERE m.tournament_id=? AND s.status='pending' LIMIT 20""",
            (self.tournament_id,))
        replacements = await self.cog.bot.db.fetchall(
            "SELECT display_name,preferred_positions FROM replacement_queue WHERE tournament_id=? AND status='waiting' LIMIT 20",
            (self.tournament_id,))
        text = ["**Scoreboard reviews**"]
        text += [f"Submission {r['id']} · match {r['match_id']} · {r['confidence']:.0%}" for r in reviews]
        text += ["", "**Replacement queue**"]
        text += [f"{r['display_name']} · {r['preferred_positions']}" for r in replacements]
        await interaction.response.send_message("\n".join(text)[:3900], ephemeral=True)

    @discord.ui.button(label="Backup", emoji="💾", style=discord.ButtonStyle.success,
                       custom_id="globo:commissioner:backup")
    async def backup(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        destination = await self.cog.bot.db.backup(reason="dashboard")
        await interaction.followup.send(f"Verified backup created: `{destination}`", ephemeral=True)


class CommissionerCog(commands.Cog):
    commissioner = app_commands.Group(name="commissioner", description="Executive operations dashboard.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self):
        rows = await self.bot.db.fetchall("SELECT tournament_id,message_id FROM dashboard_panels")
        for row in rows:
            if row["tournament_id"]:
                self.bot.add_view(CommissionerView(self, row["tournament_id"]), message_id=row["message_id"])

    async def build_dashboard(self, tournament_id: int) -> discord.Embed:
        event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=?", (tournament_id,))
        if not event:
            return discord.Embed(title="Event not found", color=discord.Color.red())
        queries = {
            "teams": "SELECT COUNT(*) total FROM teams WHERE tournament_id=?",
            "roster": "SELECT COUNT(*) total FROM roster_members WHERE tournament_id=? AND is_sub=0",
            "registered": "SELECT COUNT(*) total FROM registrations WHERE tournament_id=?",
            "checked": "SELECT COUNT(*) total FROM checkins WHERE tournament_id=? AND status='checked_in'",
            "matches": "SELECT COUNT(*) total FROM matches WHERE tournament_id=?",
            "completed": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='completed'",
            "stats": "SELECT COUNT(*) total FROM player_event_stats WHERE tournament_id=?",
            "replacements": "SELECT COUNT(*) total FROM replacement_queue WHERE tournament_id=? AND status='waiting'",
            "live": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='live'",
            "reported": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='reported'",
            "reviews": """SELECT COUNT(*) total FROM scoreboard_submissions s JOIN matches m ON m.id=s.match_id
                         WHERE m.tournament_id=? AND s.status='pending'""",
            "delivery_failures": "SELECT COUNT(*) total FROM announcement_deliveries WHERE tournament_id=? AND status='failed'",
        }
        counts = {}
        for key, sql in queries.items():
            counts[key] = (await self.bot.db.fetchone(sql, (tournament_id,)))["total"]
        limit = {"1v1": 1, "3v3": 3, "5v5": 5}.get(event["mode"].lower(), 5)
        invalid = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM (SELECT team_id FROM roster_members WHERE tournament_id=? AND is_sub=0
               GROUP BY team_id HAVING COUNT(*)<>?)""", (tournament_id, limit))
        embed = discord.Embed(title=f"🎛️ {event['name']} — Executive Dashboard", color=discord.Color.blurple())
        embed.add_field(name="Status", value=event["status"].upper(), inline=True)
        embed.add_field(name="Teams", value=f"{counts['teams']}/{event['max_teams']}", inline=True)
        embed.add_field(name="Rostered", value=str(counts["roster"]), inline=True)
        embed.add_field(name="Registered / Checked In", value=f"{counts['registered']} / {counts['checked']}")
        embed.add_field(name="Matches", value=f"{counts['completed']}/{counts['matches']}")
        embed.add_field(name="Live / Reported", value=f"{counts['live']} / {counts['reported']}")
        embed.add_field(name="Reviews / Replacements", value=f"{counts['reviews']} / {counts['replacements']}")
        embed.add_field(name="Stats Entered", value=f"{counts['stats']}/{counts['roster']}")
        readiness = []
        if counts["teams"] < 2: readiness.append("Create at least two teams")
        if invalid["total"]: readiness.append(f"Correct {invalid['total']} invalid roster(s) for {event['mode']}")
        if counts["matches"] == 0: readiness.append("Create a schedule or bracket")
        if counts["reviews"]: readiness.append(f"Review {counts['reviews']} scoreboard submission(s)")
        if counts["delivery_failures"]: readiness.append(f"Fix {counts['delivery_failures']} failed announcement(s)")
        embed.add_field(name="Operational Readiness",
                        value="✅ Ready" if not readiness else "\n".join(f"• {x}" for x in readiness), inline=False)
        embed.set_footer(text=f"Updated {utc_now()}")
        return embed

    @commissioner.command(name="dashboard", description="Show or publish the interactive event dashboard.")
    async def dashboard(self, interaction: discord.Interaction, tournament_id: int, publish: bool = False):
        if not await require_commissioner(interaction):
            return
        view = CommissionerView(self, tournament_id)
        await interaction.response.send_message(
            embed=await self.build_dashboard(tournament_id), view=view, ephemeral=not publish)
        if publish:
            message = await interaction.original_response()
            await self.bot.db.execute(
                """INSERT INTO dashboard_panels(guild_id,channel_id,message_id,tournament_id,updated_at)
                   VALUES(?,?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,
                   message_id=excluded.message_id,tournament_id=excluded.tournament_id,updated_at=excluded.updated_at""",
                (interaction.guild_id, interaction.channel_id, message.id, tournament_id, utc_now()))
            self.bot.add_view(view, message_id=message.id)

    @commissioner.command(name="backup", description="Create and verify a database backup.")
    async def backup(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        destination = await self.bot.db.backup(reason="commissioner")
        await interaction.followup.send(f"✅ Backup created: `{destination}`", ephemeral=True)

    @commissioner.command(
        name="evidence-override",
        description="Certify a series result while leaving a missing game's stats blank.",
    )
    async def evidence_override(
        self,
        interaction: discord.Interaction,
        match_id: int,
        missing_game_number: app_commands.Range[int, 1, 3],
        known_winner_team_id: int,
        reason: str,
        evidence_basis: str,
        confirmation: str,
    ):
        if not await require_commissioner(interaction):
            return
        required = f"OVERRIDE MATCH {match_id}"
        if confirmation.strip().upper() != required:
            await interaction.response.send_message(
                f"Confirmation must be exactly `{required}`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        backup = await self.bot.db.backup(reason=f"evidence_override_m{match_id}")
        try:
            exception_id = await self.bot.db.grant_series_result_exception(
                guild_id=interaction.guild_id,
                match_id=match_id,
                missing_game_number=missing_game_number,
                known_winner_team_id=known_winner_team_id,
                reason=reason,
                evidence_basis=evidence_basis,
                approved_by=interaction.user.id,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"Override blocked: {exc}\nBackup preserved: `{backup}`",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title=f"Match {match_id} — Series Result Certified",
            description=(
                f"Known winning team ID: `{known_winner_team_id}`\n"
                f"Missing evidence: Game {missing_game_number}\n\n"
                "The approved Best-of-3 result counts toward team standings. "
                "No score, goals, assists, interceptions, saves, MVPs, goal "
                "difference, or goals-scored values were invented for the "
                "missing game."
            ),
            color=discord.Color.orange(),
        )
        embed.add_field(name="Reason", value=reason[:1000], inline=False)
        embed.add_field(
            name="Status",
            value=(
                "Series result: **Official**\n"
                "Missing-game statistics: **Incomplete**\n"
                "Player performance order: **Provisional**"
            ),
            inline=False,
        )
        embed.set_footer(
            text=f"Evidence exception #{exception_id} • Reversible • Fully audited"
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @commissioner.command(
        name="revoke-evidence-override",
        description="Revoke a series-only missing-evidence ruling.",
    )
    async def revoke_evidence_override(
        self,
        interaction: discord.Interaction,
        exception_id: int,
        reason: str,
    ):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        backup = await self.bot.db.backup(reason=f"revoke_evidence_{exception_id}")
        try:
            await self.bot.db.revoke_series_result_exception(
                guild_id=interaction.guild_id,
                exception_id=exception_id,
                revoked_by=interaction.user.id,
                reason=reason,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"Revocation blocked: {exc}\nBackup preserved: `{backup}`",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Evidence exception `{exception_id}` revoked. The original audit "
            "record and backup remain preserved.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(CommissionerCog(bot))
