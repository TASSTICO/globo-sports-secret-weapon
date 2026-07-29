from __future__ import annotations

import asyncio
import json
import re
import unicodedata

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


READY_ROLE_NAME = "🎙️ Club Voice Access"
VOICE_CATEGORY_NAME = "🎙️ CLUB VOICE"
ONBOARDING_VOICE_NAME = "🎧┃ONBOARDING-HELP"
STAFF_NAMES = {
    "owner",
    "director",
    "commissioner",
    "administrator",
    "admin",
    "moderator",
    "event staff",
    "tournament admin",
}


def normalized(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^a-zA-Z0-9 ]+", " ", value).lower().split())


class VoiceAccessCog(commands.Cog):
    voice = app_commands.Group(
        name="voice-access",
        description="Safely configure Globo voice-channel eligibility.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._member_locks: dict[tuple[int, int], asyncio.Lock] = {}

    async def _setting_int(self, guild_id: int, key: str) -> int | None:
        value = await self.bot.db.get_setting(guild_id, key)
        return int(value) if value and value.isdigit() else None

    def _find_role(self, guild: discord.Guild, names: set[str]) -> discord.Role | None:
        return next(
            (role for role in guild.roles if normalized(role.name) in names),
            None,
        )

    async def _private_voice_ids(self, guild_id: int) -> set[int]:
        rows = await self.bot.db.fetchall(
            """SELECT voice_channel_id FROM team_headquarters
               WHERE guild_id=? AND voice_channel_id IS NOT NULL
               UNION
               SELECT voice_channel_id FROM match_rooms
               WHERE guild_id=? AND voice_channel_id IS NOT NULL""",
            (guild_id, guild_id),
        )
        return {int(row["voice_channel_id"]) for row in rows}

    async def _resolve(
        self,
        guild: discord.Guild,
    ) -> tuple[
        discord.CategoryChannel | None,
        discord.VoiceChannel | None,
        list[discord.VoiceChannel],
        discord.Role | None,
        discord.Role | None,
        list[discord.Role],
    ]:
        category_id = await self._setting_int(guild.id, "club_voice_category_id")
        category = guild.get_channel(category_id) if category_id else None
        if not isinstance(category, discord.CategoryChannel):
            category = next(
                (
                    item for item in guild.categories
                    if normalized(item.name) in {
                        "club pitches",
                        "globo pitches",
                        "club voice",
                    }
                ),
                None,
            )
        onboarding_id = await self._setting_int(
            guild.id,
            "onboarding_help_voice_channel_id",
        )
        onboarding = guild.get_channel(onboarding_id) if onboarding_id else None
        if not isinstance(onboarding, discord.VoiceChannel):
            onboarding = next(
                (
                    channel for channel in guild.voice_channels
                    if normalized(channel.name) in {
                        "onboarding help",
                        "help desk",
                    }
                ),
                None,
            )
        private_ids = await self._private_voice_ids(guild.id)
        public = [
            channel for channel in guild.voice_channels
            if channel.category == category
            and channel.id not in private_ids
            and channel != onboarding
            and normalized(channel.name) not in {
                "tournament lobby",
                "match voice",
                "team voice",
            }
        ]
        ready_id = await self._setting_int(guild.id, "club_voice_access_role_id")
        ready = guild.get_role(ready_id) if ready_id else None
        if ready is None:
            ready = self._find_role(guild, {"club voice access"})
        unverified = self._find_role(
            guild,
            {"unverified", "unverified player"},
        )
        staff = [
            role for role in guild.roles
            if normalized(role.name) in STAFF_NAMES
        ]
        return category, onboarding, public, ready, unverified, staff

    @staticmethod
    def _snapshot(channel: discord.abc.GuildChannel) -> dict:
        entries = []
        for target, overwrite in channel.overwrites.items():
            allow, deny = overwrite.pair()
            entries.append(
                {
                    "target_id": target.id,
                    "target_type": (
                        "role" if isinstance(target, discord.Role) else "member"
                    ),
                    "allow": allow.value,
                    "deny": deny.value,
                }
            )
        return {"channel_id": channel.id, "entries": entries}

    async def _sync_member(
        self,
        member: discord.Member,
        ready: discord.Role | None = None,
    ) -> bool:
        if member.bot:
            return False
        key = (member.guild.id, member.id)
        async with self._member_locks.setdefault(key, asyncio.Lock()):
            if ready is None:
                ready_id = await self._setting_int(
                    member.guild.id,
                    "club_voice_access_role_id",
                )
                ready = member.guild.get_role(ready_id) if ready_id else None
            if ready is None:
                return False
            verified = self._find_role(member.guild, {"verified player"})
            cardholder = self._find_role(
                member.guild,
                {"cardholder", "player cardholder"},
            )
            eligible = bool(
                verified
                and cardholder
                and verified in member.roles
                and cardholder in member.roles
            )
            changed = False
            try:
                if eligible and ready not in member.roles:
                    await member.add_roles(
                        ready,
                        reason="Completed Globo voice eligibility",
                    )
                    changed = True
                elif not eligible and ready in member.roles:
                    await member.remove_roles(
                        ready,
                        reason="Globo voice eligibility no longer complete",
                    )
                    changed = True
            except (discord.Forbidden, discord.HTTPException):
                return False
            return changed

    @commands.Cog.listener()
    async def on_member_update(
        self,
        before: discord.Member,
        after: discord.Member,
    ) -> None:
        if before.roles != after.roles:
            await self._sync_member(after)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            ready_id = await self._setting_int(
                guild.id,
                "club_voice_access_role_id",
            )
            ready = guild.get_role(ready_id) if ready_id else None
            if ready:
                for member in guild.members:
                    await self._sync_member(member, ready)

    @voice.command(name="preview", description="Preview the safe voice restructure.")
    async def preview(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        category, onboarding, public, ready, unverified, staff = (
            await self._resolve(interaction.guild)
        )
        private_ids = await self._private_voice_ids(interaction.guild_id)
        embed = discord.Embed(
            title="🧪 VOICE ACCESS RESTRUCTURE — PREVIEW",
            description="No Discord permissions were changed.",
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="Targets",
            value=(
                f"Category: **{category.name if category else VOICE_CATEGORY_NAME + ' (create)'}**\n"
                f"Onboarding Help: **{onboarding.name if onboarding else ONBOARDING_VOICE_NAME + ' (create)'}**\n"
                f"Community voice channels: **{len(public)}**\n"
                f"Private team/match channels excluded: **{len(private_ids)}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="Roles",
            value=(
                f"Derived access: **{ready.name if ready else READY_ROLE_NAME + ' (create)'}**\n"
                f"Unverified: **{unverified.name if unverified else 'MISSING'}**\n"
                f"Preserved staff roles: **{len(staff)}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="Policy",
            value=(
                "Unverified → Onboarding Help only\n"
                "Verified Player + Cardholder → Club voice\n"
                "Private team/match rooms → untouched\n"
                "No moderation powers are granted"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @voice.command(name="apply", description="Apply the reviewed voice restructure.")
    async def apply(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild = interaction.guild
        bot_member = guild.me
        if (
            not bot_member
            or not bot_member.guild_permissions.manage_channels
            or not bot_member.guild_permissions.manage_roles
        ):
            await interaction.followup.send(
                "❌ Globo needs **Manage Channels** and **Manage Roles**.",
                ephemeral=True,
            )
            return
        async with self._guild_locks.setdefault(guild.id, asyncio.Lock()):
            category, onboarding, public, ready, unverified, staff = (
                await self._resolve(guild)
            )
            if unverified is None:
                await interaction.followup.send(
                    "❌ The Unverified role is missing. No permissions changed.",
                    ephemeral=True,
                )
                return
            created_channels: list[int] = []
            if ready is None:
                ready = await guild.create_role(
                    name=READY_ROLE_NAME,
                    colour=discord.Color.from_rgb(52, 152, 219),
                    reason="Globo voice-access conjunction role",
                )
            if ready >= bot_member.top_role:
                await interaction.followup.send(
                    "❌ Move Globo above the Club Voice Access role.",
                    ephemeral=True,
                )
                return
            if category is None:
                category = await guild.create_category(
                    VOICE_CATEGORY_NAME,
                    reason="Globo voice-access architecture",
                )
                created_channels.append(category.id)
            if onboarding is None:
                onboarding = await category.create_voice_channel(
                    ONBOARDING_VOICE_NAME,
                    reason="Globo onboarding voice support",
                )
                created_channels.append(onboarding.id)
            if not public:
                for name in ("⚽┃CLUBHOUSE", "📣┃GROUP-UP", "🌙┃CHILL-ROOM"):
                    channel = await category.create_voice_channel(
                        name,
                        reason="Globo community voice architecture",
                    )
                    public.append(channel)
                    created_channels.append(channel.id)

            targets = [onboarding, *public]
            snapshot = {
                "created_at": utc_now(),
                "actor_id": interaction.user.id,
                "created_channel_ids": created_channels,
                "channels": [self._snapshot(channel) for channel in targets],
            }
            await self.bot.db.set_setting(
                guild.id,
                "voice_access_snapshot_latest",
                json.dumps(snapshot, separators=(",", ":")),
            )

            everyone = guild.default_role
            staff_overwrite = discord.PermissionOverwrite(
                view_channel=True,
                connect=True,
                speak=True,
            )
            await onboarding.set_permissions(
                everyone,
                view_channel=False,
                connect=False,
            )
            await onboarding.set_permissions(
                unverified,
                view_channel=True,
                connect=True,
                speak=True,
            )
            await onboarding.set_permissions(
                ready,
                view_channel=True,
                connect=True,
                speak=True,
            )
            for role in staff:
                await onboarding.set_permissions(role, overwrite=staff_overwrite)

            for channel in public:
                await channel.set_permissions(
                    everyone,
                    view_channel=False,
                    connect=False,
                )
                await channel.set_permissions(
                    unverified,
                    view_channel=False,
                    connect=False,
                )
                await channel.set_permissions(
                    ready,
                    view_channel=True,
                    connect=True,
                    speak=True,
                    stream=True,
                    use_voice_activation=True,
                )
                for role in staff:
                    await channel.set_permissions(
                        role,
                        overwrite=staff_overwrite,
                    )

            await self.bot.db.set_setting(
                guild.id,
                "club_voice_access_role_id",
                str(ready.id),
            )
            await self.bot.db.set_setting(
                guild.id,
                "club_voice_category_id",
                str(category.id),
            )
            await self.bot.db.set_setting(
                guild.id,
                "onboarding_help_voice_channel_id",
                str(onboarding.id),
            )
            await self.bot.db.set_setting(
                guild.id,
                "public_club_voice_channel_ids",
                ",".join(str(channel.id) for channel in public),
            )
            updated = 0
            for member in guild.members:
                updated += int(await self._sync_member(member, ready))
            await self.bot.db.audit(
                guild.id,
                interaction.user.id,
                "voice_access.applied",
                f"category={category.id};public={len(public)};members={updated}",
            )
            await interaction.followup.send(
                "✅ Voice access architecture applied.\n"
                f"• Onboarding Help: {onboarding.mention}\n"
                f"• Community VCs gated: **{len(public)}**\n"
                f"• Member access roles reconciled: **{updated}**\n"
                "• Private team/match rooms were untouched.",
                ephemeral=True,
            )

    @voice.command(name="rollback", description="Restore the last voice permission snapshot.")
    async def rollback(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        raw = await self.bot.db.get_setting(
            interaction.guild_id,
            "voice_access_snapshot_latest",
        )
        if not raw:
            await interaction.followup.send(
                "❌ No voice-access snapshot is available.",
                ephemeral=True,
            )
            return
        snapshot = json.loads(raw)
        restored = 0
        failed = 0
        async with self._guild_locks.setdefault(
            interaction.guild_id,
            asyncio.Lock(),
        ):
            for channel_data in snapshot.get("channels", []):
                channel = interaction.guild.get_channel(
                    int(channel_data["channel_id"])
                )
                if not isinstance(
                    channel,
                    (
                        discord.TextChannel,
                        discord.VoiceChannel,
                        discord.StageChannel,
                        discord.CategoryChannel,
                    ),
                ):
                    failed += 1
                    continue
                overwrites = {}
                for entry in channel_data["entries"]:
                    target = (
                        interaction.guild.get_role(int(entry["target_id"]))
                        if entry["target_type"] == "role"
                        else interaction.guild.get_member(int(entry["target_id"]))
                    )
                    if target is None:
                        continue
                    overwrites[target] = discord.PermissionOverwrite.from_pair(
                        discord.Permissions(int(entry["allow"])),
                        discord.Permissions(int(entry["deny"])),
                    )
                try:
                    await channel.edit(
                        overwrites=overwrites,
                        reason="Rollback Globo voice-access restructure",
                    )
                    restored += 1
                except (discord.Forbidden, discord.HTTPException):
                    failed += 1
            await self.bot.db.audit(
                interaction.guild_id,
                interaction.user.id,
                "voice_access.rolled_back",
                f"restored={restored};failed={failed}",
            )
        await interaction.followup.send(
            f"↩️ Restored **{restored}** channel snapshots; "
            f"**{failed}** require manual review.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(VoiceAccessCog(bot))
