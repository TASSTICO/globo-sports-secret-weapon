from __future__ import annotations

import asyncio
from dataclasses import dataclass

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import AccessLevel, require_level, require_staff


@dataclass(frozen=True)
class RoleDefinition:
    name: str
    color: int
    purpose: str


PROGRESSION = (
    RoleDefinition("🌱 Rookie Member", 0x7CB342, "New member without a published Player Card."),
    RoleDefinition("🟢 Academy Player", 0x2ECC71, "Cardholder developing toward five approved matches."),
    RoleDefinition("🔵 Pitch Side Regular", 0x3498DB, "Five or more approved Globo Sports matches."),
    RoleDefinition("🟣 Club Veteran", 0x7E57C2, "Twenty-five or more approved matches."),
    RoleDefinition("🧩 Core Squad Member", 0x8E44AD, "Fifty or more approved matches."),
)

TEMPORARY = (
    RoleDefinition("🎫 Matchday Guest", 0xF1C40F, "Active tournament substitute or fill-in."),
)

RECOGNITION = (
    RoleDefinition("⚽ First Whistle Supporter", 0x2980B9, "Participant in Globo Sports' first official event."),
    RoleDefinition("🧠 Tactical Contributor", 0x9B59B6, "Recognized tactical, coaching, or analysis contribution."),
    RoleDefinition("📣 Crowd Voice", 0xE67E22, "Positive club organizer, promoter, or community voice."),
    RoleDefinition("📊 System Starter", 0x8E44AD, "Helped establish or test the original club systems."),
    RoleDefinition("🎥 Highlight Curator", 0xE67E22, "Consistently organizes quality Globo Sports media."),
    RoleDefinition("🏟️ Founding Core", 0x1ABC9C, "Founding contributor from the club's earliest era."),
    RoleDefinition("🏆 Club Immortal", 0xF1C40F, "Competitive Globo Sports Hall of Fame."),
    RoleDefinition("🌍 Immortal Supporter", 0x16A085, "Community-service Globo Sports Hall of Fame."),
    RoleDefinition("🏆 Club Icon", 0xE74C3C, "The club's highest lifetime distinction."),
)

ALL_DEFINITIONS = PROGRESSION + TEMPORARY + RECOGNITION
ROLE_BY_NAME = {item.name: item for item in ALL_DEFINITIONS}
PROGRESSION_NAMES = {item.name for item in PROGRESSION}
PRESTIGE_NAMES = {
    "🏟️ Founding Core",
    "🏆 Club Immortal",
    "🌍 Immortal Supporter",
    "🏆 Club Icon",
}


class RecognitionRoleTransformer(app_commands.Transformer):
    async def transform(
        self,
        interaction: discord.Interaction,
        value: str,
    ) -> str:
        return value

    async def autocomplete(
        self,
        interaction: discord.Interaction,
        value: str,
    ) -> list[app_commands.Choice[str]]:
        lowered = value.casefold()
        return [
            app_commands.Choice(name=item.name, value=item.name)
            for item in RECOGNITION
            if lowered in item.name.casefold()
        ][:25]


class ClubRolesCog(commands.Cog):
    club_roles = app_commands.Group(
        name="club-roles",
        description="Manage automated progression and club recognition roles.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.sync_lock = asyncio.Lock()
        self.background_tasks: set[asyncio.Task] = set()
        self.automatic_sync.start()

    def cog_unload(self) -> None:
        self.automatic_sync.cancel()
        for task in self.background_tasks:
            task.cancel()

    @staticmethod
    def setting_key(role_name: str) -> str:
        clean = "".join(
            character.lower() if character.isalnum() else "_"
            for character in role_name
        )
        return "club_role_" + "_".join(part for part in clean.split("_") if part)

    async def resolve_role(
        self,
        guild: discord.Guild,
        definition: RoleDefinition,
        *,
        create: bool = False,
    ) -> discord.Role | None:
        stored = await self.bot.db.get_setting(
            guild.id, self.setting_key(definition.name)
        )
        role = guild.get_role(int(stored)) if stored and stored.isdigit() else None
        if role is None:
            matches = [
                candidate for candidate in guild.roles
                if candidate.name.casefold() == definition.name.casefold()
            ]
            role = max(matches, key=lambda item: item.position) if matches else None
        if role is None and create:
            role = await guild.create_role(
                name=definition.name,
                color=discord.Color(definition.color),
                hoist=False,
                mentionable=False,
                reason="Globo Sports hybrid club-role system",
            )
        if role:
            await self.bot.db.set_setting(
                guild.id, self.setting_key(definition.name), str(role.id)
            )
        return role

    async def role_map(
        self,
        guild: discord.Guild,
        *,
        create: bool = False,
    ) -> dict[str, discord.Role]:
        result: dict[str, discord.Role] = {}
        for definition in ALL_DEFINITIONS:
            role = await self.resolve_role(guild, definition, create=create)
            if role:
                result[definition.name] = role
        return result

    @staticmethod
    def progression_for(matches: int, has_card: bool) -> str:
        if not has_card:
            return "🌱 Rookie Member"
        if matches >= 50:
            return "🧩 Core Squad Member"
        if matches >= 25:
            return "🟣 Club Veteran"
        if matches >= 5:
            return "🔵 Pitch Side Regular"
        return "🟢 Academy Player"

    async def member_facts(
        self,
        guild_id: int,
        user_id: int,
    ) -> tuple[bool, int, bool]:
        profile = await self.bot.db.fetchone(
            """SELECT card_message_url FROM player_profiles
               WHERE guild_id=? AND user_id=?""",
            (guild_id, user_id),
        )
        count = await self.bot.db.fetchone(
            """SELECT COUNT(DISTINCT match_id) total
               FROM career_match_stats WHERE guild_id=? AND user_id=?""",
            (guild_id, user_id),
        )
        guest = await self.bot.db.fetchone(
            """SELECT 1 present
               FROM roster_members r JOIN tournaments t ON t.id=r.tournament_id
               WHERE t.guild_id=? AND r.user_id=? AND r.is_sub=1
                 AND t.status NOT IN ('completed','archived','cancelled')
               LIMIT 1""",
            (guild_id, user_id),
        )
        return bool(profile and profile["card_message_url"]), int(count["total"]), bool(guest)

    async def sync_member(
        self,
        member: discord.Member,
        *,
        roles: dict[str, discord.Role] | None = None,
        reason: str = "Globo Sports automatic club-role progression",
    ) -> tuple[list[str], list[str]]:
        roles = roles or await self.role_map(member.guild)
        has_card, matches, is_guest = await self.member_facts(
            member.guild.id, member.id
        )
        target_name = self.progression_for(matches, has_card)
        target = roles.get(target_name)
        old_progression = [
            role for role in member.roles
            if role.name in PROGRESSION_NAMES and role.name != target_name
        ]
        additions: list[discord.Role] = []
        removals = list(old_progression)
        if target and target not in member.roles:
            additions.append(target)
        guest_role = roles.get("🎫 Matchday Guest")
        if guest_role:
            if is_guest and guest_role not in member.roles:
                additions.append(guest_role)
            elif not is_guest and guest_role in member.roles:
                removals.append(guest_role)
        changed: list[str] = []
        errors: list[str] = []
        if removals:
            try:
                await member.remove_roles(*removals, reason=reason)
                changed.extend(f"removed {role.name}" for role in removals)
            except (discord.Forbidden, discord.HTTPException) as exc:
                errors.append(f"remove failed: {type(exc).__name__}")
        if additions:
            try:
                await member.add_roles(*additions, reason=reason)
                changed.extend(f"added {role.name}" for role in additions)
            except (discord.Forbidden, discord.HTTPException) as exc:
                errors.append(f"add failed: {type(exc).__name__}")
        return changed, errors

    async def sync_guild(self, guild: discord.Guild) -> tuple[int, int]:
        async with self.sync_lock:
            roles = await self.role_map(guild)
            if len(roles) < len(PROGRESSION) + len(TEMPORARY):
                return 0, 0
            updated = 0
            failed = 0
            for member in guild.members:
                if member.bot:
                    continue
                changed, errors = await self.sync_member(member, roles=roles)
                updated += int(bool(changed))
                failed += int(bool(errors))
            return updated, failed

    def start_background_task(self, coroutine) -> None:
        task = asyncio.create_task(coroutine)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)

    async def finish_setup_sync(
        self,
        guild: discord.Guild,
        actor_id: int,
        progress_message: discord.WebhookMessage,
        connected: int,
        duplicate_names: list[str],
    ) -> None:
        try:
            updated, failed = await self.sync_guild(guild)
            await self.bot.db.audit(
                guild.id,
                actor_id,
                "club_roles.setup",
                f"connected={connected};updated={updated};failed={failed}",
            )
            duplicate_note = (
                "\n⚠️ Duplicate role names detected (not deleted automatically): "
                + ", ".join(duplicate_names)
                if duplicate_names else ""
            )
            await progress_message.edit(
                content=(
                    f"✅ **Hybrid club-role setup complete.**\n"
                    f"Connected: **{connected}/{len(ALL_DEFINITIONS)}** roles\n"
                    f"Members updated: **{updated}** · Errors: **{failed}**"
                    f"{duplicate_note}"
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            try:
                await progress_message.edit(
                    content=(
                        "⚠️ Roles were connected, but the background member sync "
                        f"stopped with **{type(exc).__name__}**. Run "
                        "`/club-roles sync` after checking the bot role hierarchy."
                    )
                )
            except discord.HTTPException:
                pass

    @tasks.loop(minutes=30)
    async def automatic_sync(self) -> None:
        for guild in self.bot.guilds:
            if self.sync_lock.locked():
                continue
            try:
                await self.sync_guild(guild)
            except Exception:
                # A scheduled sync must retry later rather than stop permanently.
                continue

    @automatic_sync.before_loop
    async def before_automatic_sync(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        if not member.bot:
            await self.sync_member(member)

    @club_roles.command(
        name="setup",
        description="Create or connect the official hybrid club roles.",
    )
    async def setup_roles(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        if not interaction.guild:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        roles = await self.role_map(interaction.guild, create=True)
        duplicate_names = []
        for definition in ALL_DEFINITIONS:
            matches = [
                role for role in interaction.guild.roles
                if role.name.casefold() == definition.name.casefold()
            ]
            if len(matches) > 1:
                duplicate_names.append(definition.name)
        if self.sync_lock.locked():
            await interaction.followup.send(
                "✅ Roles are connected. A server-wide role synchronization is "
                "already running, so another one was not started.",
                ephemeral=True,
            )
            return
        progress = await interaction.followup.send(
            f"✅ Connected **{len(roles)}/{len(ALL_DEFINITIONS)}** club roles.\n"
            "🔄 Member progression is now synchronizing in the background. "
            "This message will update when it finishes.",
            ephemeral=True,
            wait=True,
        )
        self.start_background_task(
            self.finish_setup_sync(
                interaction.guild,
                interaction.user.id,
                progress,
                len(roles),
                duplicate_names,
            )
        )

    @club_roles.command(
        name="sync",
        description="Recalculate one member or every member's automatic club role.",
    )
    async def sync_roles(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.sync_lock.locked():
            await interaction.followup.send(
                "🔄 A club-role synchronization is already running. Please wait "
                "for it to finish instead of starting a duplicate.",
                ephemeral=True,
            )
            return
        if member:
            changed, errors = await self.sync_member(member)
            result = (
                f"✅ Synced {member.mention}.\n"
                f"Changes: {', '.join(changed) or 'None'}\n"
                f"Errors: {', '.join(errors) or 'None'}"
            )
        else:
            updated, failed = await self.sync_guild(interaction.guild)
            result = f"✅ Club sync complete. Updated: **{updated}** · Errors: **{failed}**"
        await interaction.followup.send(result, ephemeral=True)

    @club_roles.command(
        name="award",
        description="Award an audited contribution or legacy distinction.",
    )
    @app_commands.describe(
        role_name="Choose a recognition role.",
        reason="Explain the member's contribution.",
    )
    async def award(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role_name: app_commands.Transform[str, RecognitionRoleTransformer],
        reason: app_commands.Range[str, 5, 300],
    ) -> None:
        if role_name not in ROLE_BY_NAME or role_name not in {
            item.name for item in RECOGNITION
        }:
            await interaction.response.send_message(
                "Choose one of the configured recognition roles.",
                ephemeral=True,
            )
            return
        required = (
            AccessLevel.COMMISSIONER
            if role_name in PRESTIGE_NAMES
            else AccessLevel.STAFF
        )
        if not await require_level(interaction, required):
            return
        role = await self.resolve_role(
            interaction.guild, ROLE_BY_NAME[role_name], create=True
        )
        if role in member.roles:
            await interaction.response.send_message(
                f"{member.mention} already has **{role.name}**.",
                ephemeral=True,
            )
            return
        await member.add_roles(role, reason=f"{interaction.user}: {reason}")
        await self.bot.db.audit(
            interaction.guild.id,
            interaction.user.id,
            "club_roles.award",
            f"user={member.id};role={role.name};reason={reason}",
        )
        await interaction.response.send_message(
            embed=discord.Embed(
                title="🏅 CLUB RECOGNITION AWARDED",
                description=(
                    f"{member.mention} received **{role.name}**.\n\n"
                    f"**Reason:** {reason}"
                ),
                color=role.color,
            )
        )

    @club_roles.command(
        name="revoke",
        description="Revoke a recognition role with an audit reason.",
    )
    async def revoke(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        role_name: app_commands.Transform[str, RecognitionRoleTransformer],
        reason: app_commands.Range[str, 5, 300],
    ) -> None:
        required = (
            AccessLevel.COMMISSIONER
            if role_name in PRESTIGE_NAMES
            else AccessLevel.STAFF
        )
        if not await require_level(interaction, required):
            return
        role = discord.utils.get(interaction.guild.roles, name=role_name)
        if not role or role not in member.roles:
            await interaction.response.send_message(
                f"{member.mention} does not have **{role_name}**.",
                ephemeral=True,
            )
            return
        await member.remove_roles(role, reason=f"{interaction.user}: {reason}")
        await self.bot.db.audit(
            interaction.guild.id,
            interaction.user.id,
            "club_roles.revoke",
            f"user={member.id};role={role.name};reason={reason}",
        )
        await interaction.response.send_message(
            f"✅ Removed **{role.name}** from {member.mention}.",
            ephemeral=True,
        )

    @club_roles.command(
        name="status",
        description="Show a member's automatic progression and recognition.",
    )
    async def status(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        member = member or interaction.user
        has_card, matches, is_guest = await self.member_facts(
            interaction.guild.id, member.id
        )
        recognition = [
            role.name for role in member.roles
            if role.name in {item.name for item in RECOGNITION}
        ]
        embed = discord.Embed(
            title=f"🏟️ {member.display_name} — Club Status",
            description=(
                f"**Progression:** {self.progression_for(matches, has_card)}\n"
                f"**Published Player Card:** {'✅' if has_card else '❌'}\n"
                f"**Approved matches:** {matches}\n"
                f"**Active matchday guest:** {'✅' if is_guest else '❌'}\n\n"
                "**Recognition**\n"
                + ("\n".join(f"• {name}" for name in recognition) or "None yet")
            ),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ClubRolesCog(bot))
