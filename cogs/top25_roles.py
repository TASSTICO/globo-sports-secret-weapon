from __future__ import annotations

import asyncio
import hashlib
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_staff
from server_architecture import channel_id


TOP25_ROLE_NAME = "🔴┃TOP 25"
TOP25_ROLE_COLOR = 0xFF1F3D
TOP25_ROLE_SETTING = "top25_member_role_id"
RANK_ROLE_PREFIX = "🏆┃𝗥𝗔𝗡𝗞 #"
BOLD_DIGIT_TRANSLATION = str.maketrans("0123456789", "𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵")
MAX_DISCORD_ROLES = 250
PROJECTION_SIGNATURE_SETTING = "top25_projection_signature_v1"


def rank_role_name(rank: int) -> str:
    return f"{RANK_ROLE_PREFIX}{rank:02d}".translate(BOLD_DIGIT_TRANSLATION)


def rank_role_setting(rank: int) -> str:
    return f"top25_rank_role_{rank:02d}_id"


def standings_signature(tournament_id: int, rows) -> str:
    """Return a stable checksum for every current-rank surface."""
    payload = "|".join(
        (
            str(tournament_id),
            *(
                f"{int(row['rank_number']):02d}:"
                f"{int(row['user_id'])}:"
                f"{str(row['display_name'] or '').strip()}"
                for row in rows
            ),
        )
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class Top25RolesCog(commands.Cog):
    """Project authoritative ladder ranks into permissionless Discord roles."""

    top25_roles = app_commands.Group(
        name="top25-roles",
        description="Commissioner tools for Top 25 display and rank roles.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._sync_lock = asyncio.Lock()
        self.automatic_sync.start()

    def cog_unload(self) -> None:
        self.automatic_sync.cancel()

    async def _stored_role(
        self,
        guild: discord.Guild,
        *,
        setting: str,
        exact_name: str,
    ) -> discord.Role | None:
        stored = await self.bot.db.get_setting(guild.id, setting)
        if stored and str(stored).isdigit():
            role = guild.get_role(int(stored))
            if role is not None:
                return role
        matches = [
            role
            for role in guild.roles
            if role.name.casefold() == exact_name.casefold()
        ]
        if len(matches) > 1:
            raise RuntimeError(
                f"Duplicate Discord roles named {exact_name!r}; staff must remove the duplicate."
            )
        return matches[0] if matches else None

    async def _verified_role(self, guild: discord.Guild) -> discord.Role:
        stored = await self.bot.db.get_setting(guild.id, "player_role_id")
        if stored and str(stored).isdigit():
            role = guild.get_role(int(stored))
            if role is not None:
                return role
        matches = [
            role
            for role in guild.roles
            if role.name.casefold().endswith("verified player")
        ]
        if len(matches) != 1:
            raise RuntimeError(
                "The Verified Player role could not be resolved uniquely."
            )
        return matches[0]

    async def _official_ranks(self, guild_id: int):
        latest = await self.bot.db.fetchone(
            """
            SELECT p.tournament_id
              FROM placement_rankings p
              JOIN tournaments t ON t.id=p.tournament_id
             WHERE t.guild_id=?
             ORDER BY p.generated_at DESC,p.tournament_id DESC
             LIMIT 1
            """,
            (guild_id,),
        )
        if not latest:
            return None, []
        rows = await self.bot.db.fetchall(
            """
            SELECT p.rank_number,p.user_id,p.display_name
              FROM placement_rankings p
             WHERE p.tournament_id=?
               AND p.rank_number BETWEEN 1 AND 25
               AND p.user_id IS NOT NULL
             ORDER BY p.rank_number
            """,
            (latest["tournament_id"],),
        )
        ranks = [int(row["rank_number"]) for row in rows]
        users = [int(row["user_id"]) for row in rows]
        if len(ranks) != len(set(ranks)):
            raise RuntimeError("Duplicate Top 25 rank numbers were detected.")
        if len(users) != len(set(users)):
            raise RuntimeError("One player occupies multiple Top 25 ranks.")
        return int(latest["tournament_id"]), rows

    async def _resolve_controlled_roles(
        self,
        guild: discord.Guild,
        *,
        create: bool,
    ) -> tuple[discord.Role, dict[int, discord.Role]]:
        top_role = await self._stored_role(
            guild,
            setting=TOP25_ROLE_SETTING,
            exact_name=TOP25_ROLE_NAME,
        )
        rank_roles: dict[int, discord.Role] = {}
        for rank in range(1, 26):
            role = await self._stored_role(
                guild,
                setting=rank_role_setting(rank),
                exact_name=rank_role_name(rank),
            )
            if role is not None:
                rank_roles[rank] = role

        missing = int(top_role is None) + (25 - len(rank_roles))
        if missing and not create:
            raise RuntimeError(f"{missing} controlled Top 25 roles have not been created.")
        if len(guild.roles) + missing > MAX_DISCORD_ROLES:
            raise RuntimeError(
                f"Discord role capacity is insufficient: {len(guild.roles)} existing "
                f"+ {missing} required exceeds {MAX_DISCORD_ROLES}."
            )

        if top_role is None:
            top_role = await guild.create_role(
                name=TOP25_ROLE_NAME,
                color=discord.Color(TOP25_ROLE_COLOR),
                hoist=False,
                mentionable=False,
                permissions=discord.Permissions.none(),
                reason="Globo Sports Top 25 identity setup",
            )
        elif (
            top_role.color.value != TOP25_ROLE_COLOR
            or top_role.hoist
            or top_role.mentionable
            or top_role.permissions != discord.Permissions.none()
        ):
            top_role = await top_role.edit(
                color=discord.Color(TOP25_ROLE_COLOR),
                hoist=False,
                mentionable=False,
                permissions=discord.Permissions.none(),
                reason="Globo Sports Top 25 identity role correction",
            )
        await self.bot.db.set_setting(
            guild.id,
            TOP25_ROLE_SETTING,
            str(top_role.id),
        )

        for rank in range(1, 26):
            role = rank_roles.get(rank)
            if role is None:
                role = await guild.create_role(
                    name=rank_role_name(rank),
                    color=discord.Color.default(),
                    hoist=True,
                    mentionable=False,
                    permissions=discord.Permissions.none(),
                    reason="Globo Sports numbered ladder role setup",
                )
                rank_roles[rank] = role
            elif (
                role.name != rank_role_name(rank)
                or role.color.value != 0
                or not role.hoist
                or role.mentionable
                or role.permissions != discord.Permissions.none()
            ):
                role = await role.edit(
                    name=rank_role_name(rank),
                    color=discord.Color.default(),
                    hoist=True,
                    mentionable=False,
                    permissions=discord.Permissions.none(),
                    reason="Globo Sports numbered ladder display correction",
                )
                rank_roles[rank] = role
            await self.bot.db.set_setting(
                guild.id,
                rank_role_setting(rank),
                str(role.id),
            )
        return top_role, rank_roles

    async def _position_roles(
        self,
        guild: discord.Guild,
        top_role: discord.Role,
        rank_roles: dict[int, discord.Role],
    ) -> None:
        bot_member = guild.me
        if bot_member is None or not bot_member.guild_permissions.manage_roles:
            raise RuntimeError("Globo Sports Bot needs Manage Roles.")
        verified = await self._verified_role(guild)
        if verified >= bot_member.top_role:
            raise RuntimeError("Verified Player is above the Globo Sports Bot role.")

        # Discord groups members by their highest hoisted role. Each numbered
        # role is hoisted while the shared Verified Player and blood-red
        # identity roles are not. That lets the 25 rank roles remain below the
        # bot-managed role while still producing one member-list section per
        # rank. Rank #01 is highest and rank #25 is lowest.
        if verified.hoist:
            verified = await verified.edit(
                hoist=False,
                reason="Top 25 uses individual hoisted rank sections",
            )
        top_target = verified.position + 1
        if top_target >= bot_member.top_role.position:
            raise RuntimeError(
                "Move the Globo Sports Bot role above Verified Player so it "
                "can position the blood-red TOP 25 identity role."
            )
        rank_position_band = sorted(role.position for role in rank_roles.values())
        positions: dict[discord.Role, int] = {top_role: top_target}
        for index, rank in enumerate(range(25, 0, -1)):
            positions[rank_roles[rank]] = rank_position_band[index]
        await guild.edit_role_positions(
            positions=positions,
            reason="Globo Sports Top 25 role hierarchy synchronization",
        )
        if top_role.position <= verified.position:
            raise RuntimeError("TOP 25 could not be positioned above Verified Player.")
        if any(role >= bot_member.top_role for role in rank_roles.values()):
            raise RuntimeError("A numbered rank role is not below the bot role.")
        ordered = [rank_roles[rank].position for rank in range(1, 26)]
        if ordered != sorted(ordered, reverse=True):
            raise RuntimeError("Numbered rank roles are not ordered #01 through #25.")

    async def sync_guild(
        self,
        guild: discord.Guild,
        *,
        create: bool,
    ) -> dict[str, int]:
        async with self._sync_lock:
            tournament_id, rows = await self._official_ranks(guild.id)
            if tournament_id is None:
                return {"ranked": 0, "updated": 0, "missing_members": 0}

            top_role, rank_roles = await self._resolve_controlled_roles(
                guild,
                create=create,
            )
            await self._position_roles(guild, top_role, rank_roles)
            controlled_ids = {top_role.id, *(role.id for role in rank_roles.values())}
            desired = {
                int(row["user_id"]): int(row["rank_number"])
                for row in rows
            }
            candidate_ids = set(desired)
            for member in guild.members:
                if any(role.id in controlled_ids for role in member.roles):
                    candidate_ids.add(member.id)

            updated = 0
            missing_members = 0
            for user_id in sorted(candidate_ids):
                member = guild.get_member(user_id)
                if member is None:
                    try:
                        member = await guild.fetch_member(user_id)
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        missing_members += 1
                        continue
                desired_roles: set[int] = set()
                rank = desired.get(user_id)
                if rank is not None:
                    desired_roles = {top_role.id, rank_roles[rank].id}
                current_controlled = {
                    role.id for role in member.roles if role.id in controlled_ids
                }
                if current_controlled == desired_roles:
                    continue
                remove = [
                    role for role in member.roles
                    if role.id in current_controlled - desired_roles
                ]
                add = [
                    role for role in (top_role, *rank_roles.values())
                    if role.id in desired_roles - current_controlled
                ]
                if remove:
                    await member.remove_roles(
                        *remove,
                        reason="Globo Sports authoritative Top 25 role sync",
                    )
                if add:
                    await member.add_roles(
                        *add,
                        reason="Globo Sports authoritative Top 25 role sync",
                    )
                updated += 1
                await asyncio.sleep(0.15)

            await self.bot.db.audit(
                guild.id,
                self.bot.user.id if self.bot.user else guild.owner_id,
                "top25.roles_synced",
                (
                    f"tournament={tournament_id};ranked={len(rows)};"
                    f"updated={updated};missing_members={missing_members}"
                ),
            )
            return {
                "ranked": len(rows),
                "updated": updated,
                "missing_members": missing_members,
            }

    async def propagate_current_standings(
        self,
        guild: discord.Guild,
        *,
        force: bool = False,
    ) -> dict[str, object]:
        """Refresh the canonical live board once per authoritative rank version."""
        tournament_id, rows = await self._official_ranks(guild.id)
        if tournament_id is None:
            return {"updated": False, "reason": "no_ranking_set"}

        signature = standings_signature(tournament_id, rows)
        previous = await self.bot.db.get_setting(
            guild.id,
            PROJECTION_SIGNATURE_SETTING,
        )
        if not force and previous == signature:
            return {
                "updated": False,
                "reason": "already_current",
                "signature": signature,
            }

        top25 = self.bot.get_cog("Top25Cog")
        if top25 is None:
            raise RuntimeError("Top25Cog is unavailable; live standings were not refreshed.")

        # This edits the canonical live board. Historical tournament standings,
        # evidence archives, and completed challenge snapshots remain immutable.
        await top25.refresh_ladder_board(guild.id, force=True)
        await self.bot.db.set_setting(
            guild.id,
            PROJECTION_SIGNATURE_SETTING,
            signature,
        )
        await self.bot.db.audit(
            guild.id,
            self.bot.user.id if self.bot.user else guild.owner_id,
            "top25.standings_propagated",
            (
                f"tournament={tournament_id};ranked={len(rows)};"
                f"signature={signature[:12]}"
            ),
        )
        return {
            "updated": True,
            "reason": "refreshed",
            "signature": signature,
        }

    @top25_roles.command(
        name="sync",
        description="Create, position, and reconcile every Top 25 display role.",
    )
    async def sync(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.sync_guild(interaction.guild, create=True)
            propagation = await self.propagate_current_standings(
                interaction.guild,
                force=True,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ Top 25 role sync failed: {exc}", ephemeral=True)
            return
        await interaction.followup.send(
            (
                "✅ **Top 25 roles synchronized**\n"
                f"Ranked players: **{result['ranked']}**\n"
                f"Members updated: **{result['updated']}**\n"
                f"Members unavailable: **{result['missing_members']}**\n"
                f"Live standings refreshed: "
                f"**{'Yes' if propagation['updated'] else 'Already current'}**"
            ),
            ephemeral=True,
        )

    @top25_roles.command(
        name="status",
        description="Inspect current Top 25 role and ranking health.",
    )
    async def status(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            _, rows = await self._official_ranks(interaction.guild_id)
            top_role, rank_roles = await self._resolve_controlled_roles(
                interaction.guild,
                create=False,
            )
            verified = await self._verified_role(interaction.guild)
            hierarchy_ok = top_role.position > verified.position
            await interaction.followup.send(
                (
                    "🩸 **Top 25 Role Health**\n"
                    f"Official ranked players: **{len(rows)}/25**\n"
                    f"Numbered roles: **{len(rank_roles)}/25**\n"
                    f"Blood-red role above Verified Player: "
                    f"**{'Yes' if hierarchy_ok else 'No'}**"
                ),
                ephemeral=True,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ Role health failed: {exc}", ephemeral=True)

    @top25_roles.command(
        name="vacate",
        description="Staff: preserve history while removing a player from the live ladder.",
    )
    async def vacate(
        self,
        interaction: discord.Interaction,
        player: discord.Member,
        reason: str,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.bot.db.vacate_top25_rank(
                guild_id=interaction.guild_id,
                user_id=player.id,
                actor_id=interaction.user.id,
                reason=reason,
            )
            role_result = await self.sync_guild(interaction.guild, create=True)
            await self.propagate_current_standings(
                interaction.guild,
                force=True,
            )
            clubhouse = interaction.guild.get_channel(1520519462565052607)
            if clubhouse and hasattr(clubhouse, "send"):
                promoted = result.get("promoted")
                promotion_line = (
                    f"\n{promoted['display_name']} entered the ladder at "
                    f"**Rank #{promoted['rank']:02d}** based on the saved "
                    "Placement Tournament performance order."
                    if promoted
                    else ""
                )
                await clubhouse.send(
                    embed=discord.Embed(
                        title="🏆 TOP 25 LADDER UPDATE",
                        description=(
                            f"{player.mention} voluntarily vacated **Rank "
                            f"#{result['old_rank']:02d}**.\n"
                            "Every player below that position moved up one rank.\n"
                            f"**Open positions:** {25 - result['ranked_count']}"
                            f"{promotion_line}"
                        ),
                        color=discord.Color(TOP25_ROLE_COLOR),
                    )
                )
            await interaction.followup.send(
                (
                    f"✅ {player.mention} vacated **#{result['old_rank']:02d}**.\n"
                    f"Current filled positions: **{result['ranked_count']}/25**\n"
                    f"Role updates applied: **{role_result['updated']}** members."
                ),
                ephemeral=True,
            )
        except Exception as exc:
            await interaction.followup.send(f"❌ Rank vacancy failed: {exc}", ephemeral=True)

    @tasks.loop(minutes=30)
    async def automatic_sync(self) -> None:
        for guild in self.bot.guilds:
            try:
                await self.sync_guild(guild, create=True)
                await self.propagate_current_standings(guild)
            except Exception:
                logging.exception(
                    "Top 25 Discord role reconciliation failed for guild %s.",
                    guild.id,
                )

    @automatic_sync.before_loop
    async def before_automatic_sync(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Top25RolesCog(bot))
