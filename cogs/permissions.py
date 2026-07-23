from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import (
    AccessLevel,
    member_access_level,
    require_commissioner,
    require_owner,
)


ACCESS_MATRIX = {
    "Public / Player": (
        "/player lookup, /player search, /player eligibility, "
        "/playercard lookup, /availability set, /schedule view, "
        "/match schedule, /match standings, /stats leaderboard, "
        "/stats placement, /top25 challenge, /top25 accept, "
        "/trophy showcase, check-in buttons"
    ),
    "Rostered Player": (
        "/match report for their own scheduled match, "
        "check-in, future spot-release tools"
    ),
    "Captain": (
        "/draft pick when it is their turn, future team-ready "
        "and substitution-request tools"
    ),
    "Staff": (
        "Result approval, stats entry, roster administration, "
        "player-card linking, Vision review"
    ),
    "Commissioner": (
        "Event timing, event creation, schedule editing, "
        "publishing, locking, backups, final rankings"
    ),
    "Owner / Administrator": (
        "Permission-role configuration and system-level changes"
    ),
}


class PermissionsCog(commands.Cog):
    permissions = app_commands.Group(
        name="permissions",
        description="Globo 4.0 command access control.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @permissions.command(
        name="configure",
        description="Configure Player, Captain, Staff, and Commissioner roles.",
    )
    async def configure(
        self,
        interaction: discord.Interaction,
        player_role: discord.Role | None = None,
        captain_role: discord.Role | None = None,
        staff_role: discord.Role | None = None,
        commissioner_role: discord.Role | None = None,
    ) -> None:
        if not await require_owner(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        updates = {
            "player_role_id": player_role,
            "captain_role_id": captain_role,
            "staff_role_id": staff_role,
            "commissioner_role_id": commissioner_role,
        }

        changed = []

        for key, role in updates.items():
            if role is None:
                continue

            await self.bot.db.set_setting(
                interaction.guild_id,
                key,
                str(role.id),
            )
            changed.append(
                f"• **{key.replace('_role_id', '').title()}** — {role.mention}"
            )

        await interaction.followup.send(
            (
                "✅ **Globo command access updated**\n\n"
                + (
                    "\n".join(changed)
                    if changed
                    else "No role values were changed."
                )
            ),
            ephemeral=True,
        )

    @permissions.command(
        name="status",
        description="Show configured command-access roles.",
    )
    async def status(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        fields = []

        for label, key in (
            ("Player", "player_role_id"),
            ("Captain", "captain_role_id"),
            ("Staff", "staff_role_id"),
            ("Commissioner", "commissioner_role_id"),
        ):
            value = await self.bot.db.get_setting(
                interaction.guild_id,
                key,
            )
            fields.append(
                (
                    label,
                    f"<@&{value}>" if value else "Not configured",
                )
            )

        level = await member_access_level(interaction)

        embed = discord.Embed(
            title="🔐 Globo 4.0 Access Control",
            description=(
                f"Your effective access: **{level.name.title()}**"
            ),
            color=discord.Color.blurple(),
        )

        for label, value in fields:
            embed.add_field(
                name=label,
                value=value,
                inline=True,
            )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

    @permissions.command(
        name="matrix",
        description="Show which users may use each command category.",
    )
    async def matrix(
        self,
        interaction: discord.Interaction,
    ) -> None:
        embed = discord.Embed(
            title="🛡️ Globo 4.0 Command Access Matrix",
            color=discord.Color.gold(),
        )

        for level, commands_text in ACCESS_MATRIX.items():
            embed.add_field(
                name=level,
                value=commands_text[:1024],
                inline=False,
            )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
        )

    @permissions.command(
        name="test-member",
        description="Show a member's effective Globo access.",
    )
    async def test_member(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        if not await require_commissioner(interaction):
            return

        # Build a lightweight proxy interaction so role evaluation uses
        # the selected member while retaining guild/client context.
        original_user = interaction.user
        try:
            interaction._user = member  # discord.py internal cache
            level = await member_access_level(interaction)
        finally:
            interaction._user = original_user

        await interaction.response.send_message(
            (
                f"🔐 {member.mention}\n"
                f"Effective access: **{level.name.title()}**"
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PermissionsCog(bot))
