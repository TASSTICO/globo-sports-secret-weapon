from __future__ import annotations

import asyncio
import json

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_commissioner
from database import utc_now
from server_architecture import CHANNELS


CATEGORY_LAYOUT: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "🌎 𝗦𝗧𝗔𝗥𝗧 𝗛𝗘𝗥𝗘",
        (
            "announcements",
            "event_calendar",
            "player_card_studio",
            "playstyle_guide",
            "strength_guide",
            "player_cards",
        ),
    ),
    (
        "🏟️ 𝗖𝗢𝗠𝗣𝗘𝗧𝗘",
        (
            "live_match_center",
            "rankings",
            "challenge_center",
            "tournament_performance",
            "submit_results",
        ),
    ),
    (
        "⚽ 𝗖𝗢𝗠𝗠𝗨𝗡𝗜𝗧𝗬",
        (
            "clubhouse",
            "group_up",
        ),
    ),
    (
        "🛡️ 𝗦𝗧𝗔𝗙𝗙 𝗢𝗣𝗘𝗥𝗔𝗧𝗜𝗢𝗡𝗦",
        (
            "commissioner_review",
            "staff_feed",
        ),
    ),
)

VERIFIED_DEFAULT_KEYS = (
    "announcements",
    "event_calendar",
    "live_match_center",
    "rankings",
    "challenge_center",
    "clubhouse",
    "group_up",
)

ONBOARDING_KEYS = (
    "player_card_studio",
    "playstyle_guide",
    "strength_guide",
)


def _category(guild: discord.Guild, name: str) -> discord.CategoryChannel | None:
    return discord.utils.get(guild.categories, name=name)


class ServerLayoutCog(commands.Cog):
    layout = app_commands.Group(
        name="server-layout",
        description="Safely organize the Globo Sports sidebar.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._locks: dict[int, asyncio.Lock] = {}

    def _resolved_channels(
        self, guild: discord.Guild
    ) -> list[tuple[str, discord.abc.GuildChannel]]:
        resolved = []
        for key, route in CHANNELS.items():
            channel = guild.get_channel(route.channel_id)
            if channel is not None:
                resolved.append((key, channel))
        return resolved

    @layout.command(
        name="preview",
        description="Preview the compact sidebar without changing Discord.",
    )
    async def preview(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        guild = interaction.guild
        resolved = dict(self._resolved_channels(guild))
        defaults = "\n".join(
            f"• {resolved[key].mention}" if key in resolved else f"• Missing `{key}`"
            for key in VERIFIED_DEFAULT_KEYS
        )
        onboarding = "\n".join(
            f"• {resolved[key].mention}" if key in resolved else f"• Missing `{key}`"
            for key in ONBOARDING_KEYS
        )
        embed = discord.Embed(
            title="🧭 COMPACT MEMBER VIEW — SAFE SETUP",
            description=(
                "Configure this through **Server Settings → Onboarding → "
                "Default Channels**. The bot will not move your architecture."
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="✅ Verified Player Default View",
            value=defaults,
            inline=False,
        )
        embed.add_field(
            name="🔎 Scouting / New Player Path",
            value=(
                onboarding
                + "\n• Keep the existing Dyno welcome channel in Scouting.\n"
                "• Hide Scouting from verified Cardholders after completion."
            ),
            inline=False,
        )
        embed.add_field(
            name="Protected Systems",
            value=(
                "Check-In stays in Tournament HQ. Crew Applications stay in their "
                "forum. Voice stays in Club Voice. Staff channels stay private."
            ),
            inline=False,
        )
        embed.add_field(
            name="Safety Contract",
            value=(
                "✅ Existing channel IDs, names, fonts, emojis, types, messages, "
                "pins, and permission overwrites remain unchanged.\n"
                "✅ No channel is moved, deleted, merged, renamed, or recreated."
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @layout.command(
        name="apply",
        description="Show the safe compact-view setup without moving channels.",
    )
    async def apply(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(
            "🛡️ **Physical channel moving has been retired for safety.**\n\n"
            "The compact view you requested is Discord's **Community Onboarding "
            "default-channel view**. It lets members see a concise sidebar while "
            "every existing channel, bot route, check-in panel, welcome message, "
            "crew application, and voice room remains in place.\n\n"
            "Open **Server Settings → Onboarding → Default Channels** and use the "
            "recommended channels shown by `/server-layout preview`.\n\n"
            "No Discord channels or permissions were changed.",
            ephemeral=True,
        )

    @layout.command(
        name="cleanup-empty",
        description="Remove only empty categories created by the retired layout.",
    )
    async def cleanup_empty(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        bot_member = guild.me
        if not bot_member or not bot_member.guild_permissions.manage_channels:
            await interaction.followup.send(
                "❌ Globo Sports Bot needs **Manage Channels**. Nothing changed.",
                ephemeral=True,
            )
            return
        removed = []
        retained = []
        for category_name, _keys in CATEGORY_LAYOUT:
            category = _category(guild, category_name)
            if category is None:
                continue
            if category.channels:
                retained.append(category.name)
                continue
            await category.delete(
                reason="Remove empty category from retired compact layout"
            )
            removed.append(category.name)
        await self.bot.db.audit(
            guild.id,
            interaction.user.id,
            "server_layout.empty_categories_cleaned",
            f"removed={removed};retained_nonempty={retained}",
        )
        await interaction.followup.send(
            "✅ Empty layout-category cleanup complete.\n"
            f"• Removed: **{len(removed)}**\n"
            f"• Kept because they contain channels: **{len(retained)}**\n"
            "No channel, message, permission, or bot route was changed.",
            ephemeral=True,
        )

    async def _restore_snapshot(self, guild: discord.Guild, snapshot: dict) -> int:
        restored = 0
        for item in sorted(snapshot.get("channels", []), key=lambda row: row["position"]):
            channel = guild.get_channel(int(item["channel_id"]))
            category_id = item.get("category_id")
            category = guild.get_channel(int(category_id)) if category_id else None
            if channel is None:
                continue
            try:
                await channel.edit(
                    category=category,
                    position=int(item["position"]),
                    sync_permissions=False,
                    reason="Globo server layout rollback",
                )
                restored += 1
            except (discord.Forbidden, discord.HTTPException):
                continue
        return restored

    @layout.command(
        name="rollback",
        description="Restore the channel placement saved before the last apply.",
    )
    async def rollback(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw = await self.bot.db.get_setting(
            interaction.guild_id,
            "server_layout_snapshot_latest",
        )
        if not raw:
            await interaction.followup.send(
                "❌ No server-layout snapshot is available.",
                ephemeral=True,
            )
            return
        async with self._locks.setdefault(interaction.guild_id, asyncio.Lock()):
            restored = await self._restore_snapshot(interaction.guild, json.loads(raw))
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "server_layout.rolled_back",
            f"restored={restored}",
        )
        await interaction.followup.send(
            f"↩️ Restored **{restored}** routed channels to their saved placement.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ServerLayoutCog(bot))
