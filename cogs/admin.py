from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff


class AdminCog(commands.Cog):
    admin = app_commands.Group(
        name="admin",
        description="Bot health, diagnostics, and maintenance.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @admin.command(
        name="health",
        description="Check bot and database status.",
    )
    async def health(
        self,
        interaction: discord.Interaction,
    ) -> None:
        row = await self.bot.db.fetchone(
            "SELECT COUNT(*) AS total FROM tournaments"
        )
        await interaction.response.send_message(
            (
                "✅ Bot online\n"
                "✅ Database connected\n"
                f"🏆 Tournaments stored: {row['total']}\n"
                f"📡 Latency: {round(self.bot.latency * 1000)} ms"
            ),
            ephemeral=True,
        )

    @admin.command(
        name="modules",
        description="Show loaded modules and registered command groups.",
    )
    async def modules(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if not await require_staff(interaction):
            return

        loaded_cogs = sorted(self.bot.cogs.keys())

        guild = discord.Object(id=interaction.guild_id)
        commands_list = self.bot.tree.get_commands(guild=guild)
        command_names = sorted(
            command.name
            for command in commands_list
        )

        embed = discord.Embed(
            title="🧠 Globo Sports System Diagnostics",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name=f"Loaded Modules ({len(loaded_cogs)})",
            value=(
                "\n".join(
                    f"✅ {name}"
                    for name in loaded_cogs
                )[:1024]
                or "None"
            ),
            inline=False,
        )
        embed.add_field(
            name=f"Command Groups ({len(command_names)})",
            value=(
                "\n".join(
                    f"• /{name}"
                    for name in command_names
                )[:1024]
                or "None"
            ),
            inline=False,
        )
        embed.add_field(
            name="Database",
            value="✅ Connected",
            inline=True,
        )
        embed.add_field(
            name="Latency",
            value=f"{round(self.bot.latency * 1000)} ms",
            inline=True,
        )
        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
        )

    @admin.command(
        name="audit",
        description="Show recent staff actions.",
    )
    async def audit(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1, 20] = 10,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM audit_log
            WHERE guild_id=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (interaction.guild_id, limit),
        )

        if not rows:
            await interaction.followup.send(
                "No audit entries have been recorded.",
                ephemeral=True,
            )
            return

        lines = [
            (
                f"`{row['created_at'][:19]}` "
                f"<@{row['actor_id']}>\n"
                f"**{row['action']}** — {row['details']}"
            )
            for row in rows
        ]

        await interaction.followup.send(
            embed=discord.Embed(
                title="📋 Recent Staff Actions",
                description="\n\n".join(lines)[:4000],
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    @admin.command(name="preflight", description="Run production readiness checks for an event.")
    async def preflight(self, interaction: discord.Interaction, tournament_id: int) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        checks = []
        integrity = await self.bot.db.fetchone("PRAGMA integrity_check")
        checks.append((integrity[0] == "ok", f"Database integrity: {integrity[0]}"))
        event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=? AND guild_id=?",
                                           (tournament_id, interaction.guild_id))
        checks.append((bool(event), "Event belongs to this server"))
        teams = await self.bot.db.fetchone("SELECT COUNT(*) total FROM teams WHERE tournament_id=?", (tournament_id,))
        checks.append((teams["total"] >= 2, f"Teams configured: {teams['total']}"))
        if event:
            limit = {"1v1": 1, "3v3": 3, "5v5": 5}.get(event["mode"].lower(), 5)
            invalid = await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM (SELECT team_id FROM roster_members WHERE tournament_id=? AND is_sub=0
                   GROUP BY team_id HAVING COUNT(*)<>?)""", (tournament_id, limit))
            checks.append((invalid["total"] == 0, f"Mode-valid rosters: {teams['total'] - invalid['total']}/{teams['total']}"))
        panels = await self.bot.db.fetchall("SELECT * FROM panels WHERE tournament_id=?", (tournament_id,))
        missing_panels = sum(1 for panel in panels if not self.bot.get_channel(panel["channel_id"]))
        checks.append((missing_panels == 0, f"Saved panels reachable: {len(panels) - missing_panels}/{len(panels)}"))
        me = interaction.guild.me if interaction.guild else None
        permissions = interaction.channel.permissions_for(me) if me and interaction.channel else None
        checks.append((bool(permissions and permissions.send_messages and permissions.embed_links),
                       "Bot can send messages and embeds here"))
        failures = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM announcement_deliveries WHERE tournament_id=? AND status='failed'",
            (tournament_id,))
        checks.append((failures["total"] == 0, f"Failed scheduled announcements: {failures['total']}"))
        description = "\n".join(f"{'✅' if okay else '❌'} {label}" for okay, label in checks)
        await interaction.followup.send(
            embed=discord.Embed(title="Production Preflight", description=description,
                                color=discord.Color.green() if all(x[0] for x in checks) else discord.Color.orange()),
            ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCog(bot))
