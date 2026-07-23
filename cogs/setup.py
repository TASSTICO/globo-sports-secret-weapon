from __future__ import annotations

import re
import unicodedata

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff


CATEGORY_PREFIXES = {
    "position": {
        "position",
        "positions",
        "pos",
    },
    "playstyle": {
        "playstyle",
        "playstyles",
        "style",
    },
    "ego": {
        "ego",
        "ego profile",
        "ego profiles",
    },
    "primary_strength": {
        "primary strength",
        "primary strengths",
        "strength",
        "strengths",
    },
}

ROLE_ALIASES = {
    "position": {
        "gk", "goalkeeper", "keeper",
        "defender", "defence", "defense",
        "midfielder", "midfield",
        "forward", "attacker", "attack",
        "flexible", "utility",
    },
    "playstyle": {
        "sniper", "predator", "phantom", "destroyer",
        "architect", "conductor", "link", "visionary",
        "mirror", "engine", "tactician", "anchor",
        "titan", "web", "sovereign", "ice man",
        "iceman", "brick wall", "brickwall",
    },
    "ego": {
        "free", "free ego",
        "restricted", "restricted ego",
        "world", "world ego",
        "self", "self ego",
    },
    "primary_strength": {
        "vision", "visionary", "field vision",
        "finishing", "pace", "dribbling", "passing",
        "positioning", "defending", "defence", "defense",
        "ball control", "crossing", "tackling",
        "aerial ability", "aerial",
        "shot stopping", "shot stopping gk",
        "goalkeeping", "goalkeeper", "gk",
        "communication", "creating space", "space creation",
    },
}


def normalize(value: str) -> str:
    """Convert stylized Unicode role text into comparable plain text."""
    value = unicodedata.normalize("NFKC", value)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(
        character
        for character in value
        if not unicodedata.combining(character)
    )
    value = value.replace("┃", " ").replace("•", " ").replace("—", " ")
    value = re.sub(r"[^a-zA-Z0-9 ]+", " ", value)
    return " ".join(value.lower().split())


def split_role_name(role_name: str) -> tuple[str, str]:
    """
    Return normalized prefix and value.

    Examples:
      POSITION • GK -> ("position", "gk")
      PRIMARY STRENGTH • GOALKEEPING ->
          ("primary strength", "goalkeeping")
    """
    normalized = normalize(role_name)

    for category, prefixes in CATEGORY_PREFIXES.items():
        for prefix in sorted(prefixes, key=len, reverse=True):
            if normalized == prefix:
                return prefix, ""
            if normalized.startswith(prefix + " "):
                return prefix, normalized[len(prefix):].strip()

    return "", normalized


def category_for(role_name: str) -> str | None:
    normalized = normalize(role_name)
    prefix, value = split_role_name(role_name)

    # Strongest signal: the visible category prefix used in Globo roles.
    for category, prefixes in CATEGORY_PREFIXES.items():
        if prefix in prefixes:
            return category

    # Fallback for roles that contain only the option name.
    matches = []
    for category, aliases in ROLE_ALIASES.items():
        if normalized in aliases or value in aliases:
            matches.append(category)

    # "GK" can be both position and strength. Without a prefix, prefer position.
    if len(matches) > 1 and "position" in matches:
        return "position"

    return matches[0] if len(matches) == 1 else None


class SetupCog(commands.Cog):
    setup_group = app_commands.Group(
        name="setup",
        description="Configure roles and server settings.",
    )
    settings_group = app_commands.Group(
        name="settings",
        description="Configure channels and roles.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @setup_group.command(
        name="scan-roles",
        description="Scan and save all Globo player-profile role IDs.",
    )
    async def scan_roles(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        await self.bot.db.execute(
            "DELETE FROM role_config WHERE guild_id=?",
            (interaction.guild_id,),
        )

        found: dict[str, list[discord.Role]] = {
            "position": [],
            "playstyle": [],
            "ego": [],
            "primary_strength": [],
        }
        unrecognized: list[discord.Role] = []

        for role in interaction.guild.roles:
            if role.is_default() or role.managed:
                continue

            category = category_for(role.name)
            if category:
                found[category].append(role)
                await self.bot.db.execute(
                    """
                    INSERT OR REPLACE INTO role_config(
                        guild_id,category,role_id,role_name
                    )
                    VALUES(?,?,?,?)
                    """,
                    (
                        interaction.guild_id,
                        category,
                        role.id,
                        role.name,
                    ),
                )
            else:
                normalized = normalize(role.name)
                if any(
                    word in normalized
                    for word in (
                        "position",
                        "playstyle",
                        "ego",
                        "strength",
                    )
                ):
                    unrecognized.append(role)

        embed = discord.Embed(
            title="🔎 Globo Role Scan",
            color=discord.Color.green(),
        )

        labels = {
            "position": "📍 Positions",
            "playstyle": "🔥 Playstyles",
            "ego": "🧠 Ego Profiles",
            "primary_strength": "⭐ Primary Strengths",
        }

        for category, roles in found.items():
            embed.add_field(
                name=f"{labels[category]} ({len(roles)})",
                value=(
                    "\n".join(role.mention for role in roles)[:1024]
                    or "⚠️ None found"
                ),
                inline=False,
            )

        if unrecognized:
            embed.add_field(
                name="⚠️ Profile-like roles not recognized",
                value="\n".join(
                    f"`{role.name}`"
                    for role in unrecognized[:20]
                )[:1024],
                inline=False,
            )

        embed.set_footer(
            text=(
                f"Scanned {len(interaction.guild.roles)} total server roles. "
                "Run /setup diagnose-roles for plain-text diagnostics."
            )
        )

        await interaction.followup.send(embed=embed, ephemeral=True)

    @setup_group.command(
        name="diagnose-roles",
        description="Show how the bot interprets each profile-related role.",
    )
    async def diagnose_roles(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if not await require_staff(interaction):
            return

        lines = []
        for role in interaction.guild.roles:
            if role.is_default() or role.managed:
                continue

            normalized = normalize(role.name)
            category = category_for(role.name)

            if category or any(
                word in normalized
                for word in (
                    "position",
                    "playstyle",
                    "ego",
                    "strength",
                )
            ):
                lines.append(
                    f"• `{role.name}`\n"
                    f"  → `{normalized}`\n"
                    f"  → **{category or 'NOT RECOGNIZED'}**"
                )

        if not lines:
            text = (
                "No profile-like roles were visible to the bot.\n\n"
                "Confirm the bot is in this server and can use slash commands."
            )
        else:
            text = "\n".join(lines)

        chunks = [
            text[index:index + 3900]
            for index in range(0, len(text), 3900)
        ]

        await interaction.response.send_message(
            embed=discord.Embed(
                title="🧪 Role Recognition Diagnostics",
                description=chunks[0],
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

        for chunk in chunks[1:]:
            await interaction.followup.send(
                embed=discord.Embed(
                    description=chunk,
                    color=discord.Color.blurple(),
                ),
                ephemeral=True,
            )

    @setup_group.command(
        name="map-role",
        description="Manually assign one Discord role to a profile category.",
    )
    @app_commands.choices(
        category=[
            app_commands.Choice(name="Position", value="position"),
            app_commands.Choice(name="Playstyle", value="playstyle"),
            app_commands.Choice(name="Ego", value="ego"),
            app_commands.Choice(
                name="Primary Strength",
                value="primary_strength",
            ),
        ]
    )
    async def map_role(
        self,
        interaction: discord.Interaction,
        category: app_commands.Choice[str],
        role: discord.Role,
    ) -> None:
        if not await require_staff(interaction):
            return

        await self.bot.db.execute(
            """
            INSERT OR REPLACE INTO role_config(
                guild_id,category,role_id,role_name
            )
            VALUES(?,?,?,?)
            """,
            (
                interaction.guild_id,
                category.value,
                role.id,
                role.name,
            ),
        )

        await interaction.response.send_message(
            (
                f"✅ {role.mention} mapped to "
                f"**{category.name}**."
            ),
            ephemeral=True,
        )

    @setup_group.command(
        name="role-report",
        description="Show the profile roles currently stored by the bot.",
    )
    async def role_report(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM role_config
            WHERE guild_id=?
            ORDER BY category, role_name
            """,
            (interaction.guild_id,),
        )

        grouped = {
            "position": [],
            "playstyle": [],
            "ego": [],
            "primary_strength": [],
        }

        for row in rows:
            grouped.setdefault(
                row["category"],
                [],
            ).append(
                f"<@&{row['role_id']}>"
            )

        labels = {
            "position": "📍 Positions",
            "playstyle": "🔥 Playstyles",
            "ego": "🧠 Ego Profiles",
            "primary_strength": "⭐ Primary Strengths",
        }

        embed = discord.Embed(
            title="📋 Stored Player Role Configuration",
            color=discord.Color.blurple(),
        )

        for category, roles in grouped.items():
            embed.add_field(
                name=(
                    f"{labels.get(category, category.title())} "
                    f"({len(roles)})"
                ),
                value=(
                    "\n".join(roles)[:1024]
                    or "None stored"
                ),
                inline=False,
            )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

    @settings_group.command(
        name="set-channel",
        description="Set a channel used by the bot.",
    )
    async def set_channel(
        self,
        interaction: discord.Interaction,
        purpose: str,
        channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return

        valid = {
            "registration",
            "checkin",
            "announcements",
        }
        purpose = purpose.lower().strip()

        if purpose not in valid:
            await interaction.response.send_message(
                "❌ Use registration, checkin, or announcements.",
                ephemeral=True,
            )
            return

        await self.bot.db.set_setting(
            interaction.guild_id,
            f"{purpose}_channel_id",
            str(channel.id),
        )
        await interaction.response.send_message(
            f"✅ {purpose.title()} channel set to {channel.mention}.",
            ephemeral=True,
        )

    @settings_group.command(
        name="set-role",
        description="Set the staff or competitor role.",
    )
    async def set_role(
        self,
        interaction: discord.Interaction,
        purpose: str,
        role: discord.Role,
    ) -> None:
        if not await require_staff(interaction):
            return

        valid = {"staff", "competitor"}
        purpose = purpose.lower().strip()

        if purpose not in valid:
            await interaction.response.send_message(
                "❌ Use staff or competitor.",
                ephemeral=True,
            )
            return

        await self.bot.db.set_setting(
            interaction.guild_id,
            f"{purpose}_role_id",
            str(role.id),
        )
        await interaction.response.send_message(
            f"✅ {purpose.title()} role set to {role.mention}.",
            ephemeral=True,
        )

    @settings_group.command(
        name="show",
        description="Show saved channels and roles.",
    )
    async def show(
        self,
        interaction: discord.Interaction,
    ) -> None:
        keys = [
            "registration_channel_id",
            "checkin_channel_id",
            "announcements_channel_id",
            "staff_role_id",
            "competitor_role_id",
        ]
        values = {
            key: await self.bot.db.get_setting(
                interaction.guild_id,
                key,
            )
            for key in keys
        }

        embed = discord.Embed(
            title="⚙️ Globo Settings",
            color=discord.Color.blurple(),
        )

        for key, value in values.items():
            if key.endswith("_channel_id"):
                shown = f"<#{value}>" if value else "Not set"
            else:
                shown = f"<@&{value}>" if value else "Not set"

            embed.add_field(
                name=(
                    key.replace("_id", "")
                    .replace("_", " ")
                    .title()
                ),
                value=shown,
                inline=False,
            )

        await interaction.response.send_message(
            embed=embed,
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SetupCog(bot))
