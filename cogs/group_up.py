from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_staff
from server_architecture import GLOBO_GUILD_ID, channel_id


DEFAULT_GROUP_UP_CHANNEL_ID = channel_id("group_up")
CLUBHOUSE_CHANNEL_ID = channel_id("clubhouse")
STAFF_LOG_CHANNEL_ID = channel_id("staff_feed")
ROLE_NAME = "⚽ Group Up Ping"
EASTERN = ZoneInfo("America/New_York")
DISCORD_BULK_DELETE_WINDOW = timedelta(days=13, hours=23)
MAX_CLEANUP_MESSAGES = 500
GROUP_UP_PING_COOLDOWN = timedelta(minutes=5)
PITCH_NAME_HINTS = (
    "barca", "neo tokyo", "the yard", "yard",
    "parkside", "rooftop", "live", "pitch",
)
PITCH_EXCLUDE_HINTS = (
    "onboarding", "help", "waiting", "booth", "staff", "clubhouse",
)


class GroupUpView(discord.ui.View):
    def __init__(self, cog: "GroupUpCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="Enable Pings",
        emoji="🔔",
        style=discord.ButtonStyle.success,
        custom_id="globo:group-up:enable",
    )
    async def enable(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.change_role(interaction, enabled=True)

    @discord.ui.button(
        label="Disable Pings",
        emoji="🔕",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:group-up:disable",
    )
    async def disable(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.change_role(interaction, enabled=False)

    @discord.ui.button(
        label="Summon Players",
        emoji="📣",
        style=discord.ButtonStyle.primary,
        custom_id="globo:group-up:active-pitch",
    )
    async def active_pitch(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.ping_active_pitch(interaction)



class ChannelCleanupConfirmView(discord.ui.View):
    def __init__(
        self,
        cog: "GroupUpCog",
        requester_id: int,
        channel: discord.TextChannel,
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.requester_id = requester_id
        self.channel = channel

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Only the staff member who opened this confirmation can use it.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="Confirm Cleanup",
        emoji="🧹",
        style=discord.ButtonStyle.danger,
    )
    async def confirm(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if self.channel.id in self.cog.active_cleanups:
            await interaction.followup.send(
                f"A cleanup is already running in {self.channel.mention}.",
                ephemeral=True,
            )
            return
        for item in self.children:
            item.disabled = True
        await interaction.edit_original_response(view=self)
        await interaction.followup.send(
            f"🧹 Cleanup started in {self.channel.mention}. Pinned messages are "
            f"protected. Up to {MAX_CLEANUP_MESSAGES} recent messages will be "
            "removed safely; older messages are left alone to prevent Discord "
            "rate-limit flooding.",
            ephemeral=True,
        )
        self.cog.start_manual_cleanup(
            interaction.guild,
            self.channel,
            interaction.user.id,
            interaction,
        )
        self.stop()

    @discord.ui.button(
        label="Cancel",
        emoji="✖️",
        style=discord.ButtonStyle.secondary,
    )
    async def cancel(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content="Cleanup cancelled. Nothing was deleted.",
            embed=None,
            view=self,
        )
        self.stop()


class GroupUpCog(commands.Cog):
    group_up = app_commands.Group(
        name="group-up",
        description="Manage the optional Group Up notification role.",
    )
    clean = app_commands.Group(
        name="clean",
        description="Safely clean Discord channels.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.active_cleanups: set[int] = set()
        self.background_tasks: set[asyncio.Task] = set()
        self.bot.add_view(GroupUpView(self))
        self.bootstrap_panel.start()
        self.midnight_cleanup.start()

    def cog_unload(self) -> None:
        self.bootstrap_panel.cancel()
        self.midnight_cleanup.cancel()

    async def get_or_create_role(self, guild: discord.Guild) -> discord.Role:
        configured = await self.bot.db.get_setting(guild.id, "group_up_role_id")
        role = guild.get_role(int(configured)) if configured else None
        if role is None:
            role = discord.utils.get(guild.roles, name=ROLE_NAME)
        if role is None:
            role = await guild.create_role(
                name=ROLE_NAME,
                mentionable=True,
                reason="Globo Sports self-service Group Up notifications",
            )
        elif not role.mentionable:
            await role.edit(
                mentionable=True,
                reason="Allow players to use the Group Up notification role",
            )
        await self.bot.db.set_setting(guild.id, "group_up_role_id", str(role.id))
        return role

    @staticmethod
    def panel_embed(role: discord.Role) -> discord.Embed:
        embed = discord.Embed(
            title="⚽ GLOBO SPORTS — GROUP UP NOTIFICATIONS",
            description=(
                "Want to know when players are forming a team or looking for games?\n\n"
                f"Select **🔔 Enable Pings** to receive {role.mention}.\n"
                "Select **🔕 Disable Pings** whenever you want to stop notifications."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="📣 Starting a group",
            value=(
                f"Mention {role.mention} instead of `@everyone`.\n"
                "Include the mode, number of open spots, and when you are playing."
            ),
            inline=False,
        )
        embed.add_field(
            name="📝 Easy format",
            value=(
                "**Mode:** 5v5\n"
                "**Open spots:** 2\n"
                "**Starting:** Now\n"
                "**Join:** Reply here or enter the voice channel"
            ),
            inline=False,
        )
        embed.add_field(
            name="📣 Summon Players",
            value=(
                "If players are already in a pitch voice channel, press "
                "**Summon Players**. Globo Bot will ping only players who "
                "enabled notifications and show the active pitch plus who is inside."
            ),
            inline=False,
        )
        embed.set_footer(text="Globo Sports • Optional notifications • Change anytime")
        return embed

    async def publish_panel(
        self, guild: discord.Guild, channel: discord.TextChannel
    ) -> discord.Message:
        role = await self.get_or_create_role(guild)
        saved = await self.bot.db.get_setting(guild.id, "group_up_panel_message_id")
        message = None
        if saved:
            try:
                message = await channel.fetch_message(int(saved))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        if message:
            await message.edit(embed=self.panel_embed(role), view=GroupUpView(self))
        else:
            message = await channel.send(
                embed=self.panel_embed(role), view=GroupUpView(self)
            )
            await self.bot.db.set_setting(
                guild.id, "group_up_panel_message_id", str(message.id)
            )
        await self.bot.db.set_setting(
            guild.id, "group_up_channel_id", str(channel.id)
        )
        return message

    @staticmethod
    def _normalized_name(value: str) -> str:
        import re

        return " ".join(
            re.sub(r"[^a-z0-9]+", " ", value.casefold()).split()
        )

    def active_pitch_channels(
        self,
        guild: discord.Guild,
    ) -> list[discord.VoiceChannel | discord.StageChannel]:
        channels: list[discord.VoiceChannel | discord.StageChannel] = []
        for channel in [*guild.voice_channels, *guild.stage_channels]:
            name = self._normalized_name(channel.name)
            category_name = (
                self._normalized_name(channel.category.name)
                if channel.category
                else ""
            )
            combined = f"{category_name} {name}".strip()
            if any(hint in combined for hint in PITCH_EXCLUDE_HINTS):
                continue
            if any(hint in combined for hint in PITCH_NAME_HINTS):
                human_members = [member for member in channel.members if not member.bot]
                if human_members:
                    channels.append(channel)
        channels.sort(
            key=lambda item: (
                len([member for member in item.members if not member.bot]),
                item.position,
            ),
            reverse=True,
        )
        return channels

    async def ping_active_pitch(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message(
                "This button only works inside Globo Sports.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        role = await self.get_or_create_role(interaction.guild)
        configured = await self.bot.db.get_setting(
            interaction.guild.id, "group_up_channel_id"
        )
        destination_id = int(configured) if configured else DEFAULT_GROUP_UP_CHANNEL_ID
        destination = interaction.guild.get_channel(destination_id)
        if not isinstance(destination, discord.TextChannel):
            await interaction.followup.send(
                "I cannot find the Group Up text channel.",
                ephemeral=True,
            )
            return

        now = datetime.now(timezone.utc)
        cooldown_key = f"group_up_active_pitch_ping_last:{interaction.guild.id}"
        last_value = await self.bot.db.get_setting(interaction.guild.id, cooldown_key)
        if last_value:
            try:
                last = datetime.fromisoformat(last_value)
                remaining = GROUP_UP_PING_COOLDOWN - (
                    now - last.astimezone(timezone.utc)
                )
                if remaining.total_seconds() > 0:
                    await interaction.followup.send(
                        "📣 Active pitch ping is cooling down. Try again in "
                        f"**{int(remaining.total_seconds() // 60) + 1} minute(s)**.",
                        ephemeral=True,
                    )
                    return
            except ValueError:
                pass

        active = self.active_pitch_channels(interaction.guild)
        if not active:
            await interaction.followup.send(
                "No active pitch voice channel has players in it right now.",
                ephemeral=True,
            )
            return
        pitch = active[0]
        players = [member for member in pitch.members if not member.bot]
        player_lines = "\n".join(f"• {member.mention}" for member in players[:20])
        if len(players) > 20:
            player_lines += f"\n• +{len(players) - 20} more"
        embed = discord.Embed(
            title="📣 GLOBO SPORTS — ACTIVE PITCH",
            description=(
                f"{role.mention}\n\n"
                f"**{len(players)} player(s)** are currently active in {pitch.mention}."
            ),
            color=discord.Color.green(),
            timestamp=now,
        )
        embed.add_field(name="🎙️ Active Pitch", value=pitch.mention, inline=True)
        embed.add_field(name="👥 Players Inside", value=str(len(players)), inline=True)
        embed.add_field(
            name="⚽ Current Players",
            value=player_lines or "No players found.",
            inline=False,
        )
        embed.set_footer(text="Globo Sports • Only opt-in Group Up players are pinged")
        await destination.send(
            content=role.mention,
            embed=embed,
            allowed_mentions=discord.AllowedMentions(
                roles=[role],
                users=False,
                everyone=False,
            ),
        )
        await self.bot.db.set_setting(
            interaction.guild.id,
            cooldown_key,
            now.isoformat(),
        )
        await self.bot.db.audit(
            interaction.guild.id,
            interaction.user.id,
            "group_up.active_pitch_ping",
            f"pitch_id={pitch.id};players={len(players)};role_id={role.id}",
        )
        await interaction.followup.send(
            f"📣 Summoned players to {pitch.mention} with **{len(players)}** player(s).",
            ephemeral=True,
        )

    async def change_role(
        self, interaction: discord.Interaction, *, enabled: bool
    ) -> None:
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "This button only works inside Globo Sports.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            role = await self.get_or_create_role(interaction.guild)
            if enabled:
                if role not in interaction.user.roles:
                    await interaction.user.add_roles(
                        role, reason="Player enabled Group Up notifications"
                    )
                text = f"🔔 Enabled! You will now receive {role.mention} notifications."
            else:
                if role in interaction.user.roles:
                    await interaction.user.remove_roles(
                        role, reason="Player disabled Group Up notifications"
                    )
                text = "🔕 Disabled. You will no longer receive Group Up notifications."
            await interaction.followup.send(text, ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send(
                "⚠️ I cannot manage that role. Staff must move my bot role above it.",
                ephemeral=True,
            )
        except discord.HTTPException:
            await interaction.followup.send(
                "⚠️ Discord did not complete that change. Please try again.",
                ephemeral=True,
            )

    @tasks.loop(count=1)
    async def bootstrap_panel(self) -> None:
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return
        configured = await self.bot.db.get_setting(guild.id, "group_up_channel_id")
        channel_id = int(configured) if configured else DEFAULT_GROUP_UP_CHANNEL_ID
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            logging.error("Group Up channel %s is unavailable.", channel_id)
            return
        try:
            await self.publish_panel(guild, channel)
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Could not publish the Group Up notification panel.")

    @bootstrap_panel.before_loop
    async def before_bootstrap_panel(self) -> None:
        await self.bot.wait_until_ready()

    async def clean_channel(
        self, guild: discord.Guild, channel: discord.TextChannel
    ) -> int:
        panel_id_text = await self.bot.db.get_setting(
            guild.id, "group_up_panel_message_id"
        )
        panel_id = int(panel_id_text) if panel_id_text else None

        def removable(message: discord.Message) -> bool:
            return not message.pinned and message.id != panel_id

        cutoff = discord.utils.utcnow() - DISCORD_BULK_DELETE_WINDOW
        deleted = await channel.purge(
            limit=MAX_CLEANUP_MESSAGES,
            after=cutoff,
            check=removable,
            bulk=True,
            reason="Scheduled nightly Group Up channel cleanup",
        )
        await self.bot.db.audit(
            guild.id,
            self.bot.user.id if self.bot.user else 0,
            "automation.group_up_midnight_cleanup",
            f"channel_id={channel.id}; deleted={len(deleted)}",
        )
        return len(deleted)

    async def clean_selected_channel(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        actor_id: int,
    ) -> int:
        cutoff = discord.utils.utcnow() - DISCORD_BULK_DELETE_WINDOW
        deleted = await channel.purge(
            limit=MAX_CLEANUP_MESSAGES,
            after=cutoff,
            check=lambda message: not message.pinned,
            bulk=True,
            reason=f"Staff-requested channel cleanup by {actor_id}",
        )
        await self.bot.db.audit(
            guild.id,
            actor_id,
            "staff.channel_cleanup",
            f"channel_id={channel.id}; deleted={len(deleted)}; pinned_preserved=true",
        )
        return len(deleted)

    def start_manual_cleanup(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        actor_id: int,
        interaction: discord.Interaction,
    ) -> None:
        self.active_cleanups.add(channel.id)
        task = asyncio.create_task(
            self.run_manual_cleanup(guild, channel, actor_id, interaction)
        )
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    async def run_manual_cleanup(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        actor_id: int,
        interaction: discord.Interaction,
    ) -> None:
        try:
            deleted = await self.clean_selected_channel(guild, channel, actor_id)
            text = (
                f"✅ Cleanup complete in {channel.mention}: **{deleted}** "
                "message(s) deleted; pinned messages preserved."
            )
            try:
                await interaction.followup.send(text, ephemeral=True)
            except discord.HTTPException:
                pass
            staff_log = guild.get_channel(STAFF_LOG_CHANNEL_ID)
            if isinstance(staff_log, discord.TextChannel):
                await staff_log.send(text)
        except discord.Forbidden:
            try:
                await interaction.followup.send(
                    f"❌ Cleanup failed: I need **Manage Messages** in "
                    f"{channel.mention}.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
        except discord.HTTPException:
            logging.exception("Manual cleanup failed in channel %s.", channel.id)
            try:
                await interaction.followup.send(
                    f"❌ Discord could not finish cleaning {channel.mention}. "
                    "Run `/clean now` again to continue.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                pass
        finally:
            self.active_cleanups.discard(channel.id)

    @tasks.loop(minutes=1)
    async def midnight_cleanup(self) -> None:
        now = datetime.now(EASTERN)
        if now.hour != 0:
            return
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return
        today = now.date().isoformat()
        group_key = "group_up_cleanup_last_date"
        if await self.bot.db.get_setting(guild.id, group_key) != today:
            configured = await self.bot.db.get_setting(
                guild.id, "group_up_channel_id"
            )
            channel_id = (
                int(configured) if configured else DEFAULT_GROUP_UP_CHANNEL_ID
            )
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                logging.error(
                    "Nightly Group Up cleanup cannot find channel %s.", channel_id
                )
            else:
                try:
                    await self.clean_channel(guild, channel)
                    await self.bot.db.set_setting(guild.id, group_key, today)
                except (discord.Forbidden, discord.HTTPException):
                    logging.exception("Nightly Group Up channel cleanup failed.")

    @midnight_cleanup.before_loop
    async def before_midnight_cleanup(self) -> None:
        await self.bot.wait_until_ready()

    @group_up.command(
        name="setup",
        description="Create or refresh the Group Up notification panel.",
    )
    async def setup(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        destination = channel or interaction.guild.get_channel(
            DEFAULT_GROUP_UP_CHANNEL_ID
        )
        if not isinstance(destination, discord.TextChannel):
            await interaction.followup.send(
                "Choose a valid Group Up text channel.", ephemeral=True
            )
            return
        try:
            message = await self.publish_panel(interaction.guild, destination)
        except discord.Forbidden:
            await interaction.followup.send(
                "I need Manage Roles and permission to post in that channel.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"✅ Group Up panel ready: {message.jump_url}", ephemeral=True
        )

    @clean.command(
        name="now",
        description="Clean a selected channel while preserving pinned messages.",
    )
    async def clean_now(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return
        embed = discord.Embed(
            title="⚠️ Confirm Channel Cleanup",
            description=(
                f"Clean up to **{MAX_CLEANUP_MESSAGES} recent unpinned "
                f"messages** from {channel.mention}?\n\n"
                "Pinned messages and messages older than Discord's bulk-delete "
                "window will remain. This cannot be undone."
            ),
            color=discord.Color.red(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=ChannelCleanupConfirmView(self, interaction.user.id, channel),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(GroupUpCog(bot))
