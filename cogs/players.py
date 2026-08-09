from __future__ import annotations

import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from challenge_badges import BADGES_BY_CODE, RARITY_ORDER, RARITY_STYLE
from database import utc_now
from visuals import rank_badge


class PlayerCog(commands.Cog):
    player = app_commands.Group(name="player", description="Player profiles, cards, and career history.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._role_cleanup_locks: dict[tuple[int, int], asyncio.Lock] = {}

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        """Make each player-card role category mutually exclusive.

        Discord Onboarding and reaction-role bots add the new selection but do
        not consistently remove the previous one. The newest added role wins;
        unrelated roles are never touched.
        """
        if after.bot:
            return
        before_ids = {role.id for role in before.roles}
        added = [role for role in after.roles if role.id not in before_ids]
        if not added:
            return

        from cogs.setup import category_for

        configured_rows = await self.bot.db.fetchall(
            """SELECT role_id,category FROM role_config
               WHERE guild_id=?""",
            (after.guild.id,),
        )
        configured_categories = {
            int(row["role_id"]): row["category"]
            for row in configured_rows
        }

        def role_category(role: discord.Role) -> str | None:
            # Configured Discord role IDs are authoritative. Name inference is
            # retained only for newly created roles that staff have not scanned.
            return configured_categories.get(role.id) or category_for(role.name)

        added_by_category: dict[str, list[discord.Role]] = {}
        for role in added:
            category = role_category(role)
            if category in {
                "position", "playstyle", "ego", "primary_strength"
            }:
                added_by_category.setdefault(category, []).append(role)
        if not added_by_category:
            return

        bot_member = after.guild.me
        if (
            not bot_member
            or not bot_member.guild_permissions.manage_roles
        ):
            return

        key = (after.guild.id, after.id)
        lock = self._role_cleanup_locks.setdefault(key, asyncio.Lock())
        async with lock:
            removals: list[discord.Role] = []
            ambiguous: list[str] = []
            for category, new_roles in added_by_category.items():
                category_roles = [
                    role for role in after.roles
                    if role_category(role) == category
                ]
                if len(new_roles) == 1:
                    # A deliberate single replacement: the newest role wins.
                    selected = new_roles[0]
                    removals.extend(
                        role for role in category_roles if role.id != selected.id
                    )
                else:
                    # Onboarding added several answers simultaneously. Discord
                    # provides no click order, so never guess which one to keep.
                    old_roles = [
                        role for role in before.roles
                        if role_category(role) == category
                    ]
                    keep_id = old_roles[0].id if len(old_roles) == 1 else None
                    removals.extend(
                        role for role in category_roles if role.id != keep_id
                    )
                    ambiguous.append(category)

            editable = [
                role for role in removals
                if not role.managed and role < bot_member.top_role
            ]
            editable = list({role.id: role for role in editable}.values())
            blocked = [
                role for role in removals if role.id not in {r.id for r in editable}
            ]
            if editable:
                try:
                    await after.remove_roles(
                        *editable,
                        reason="Globo Sports: one player-card choice per category",
                    )
                    await self.bot.db.audit(
                        after.guild.id,
                        after.id,
                        "player_roles.exclusivity_enforced",
                        "removed=" + ",".join(str(role.id) for role in editable),
                    )
                except discord.HTTPException:
                    blocked.extend(editable)

            if ambiguous:
                labels = {
                    "position": "Position",
                    "ego": "Ego Profile",
                    "playstyle": "Playstyle",
                    "primary_strength": "Primary Strength",
                }
                links = {
                    "playstyle": (
                        "https://discord.com/channels/1513600555690234030/"
                        "1520604097336574055"
                    ),
                    "primary_strength": (
                        "https://discord.com/channels/1513600555690234030/"
                        "1522807902275108914"
                    ),
                }
                lines = []
                for category in ambiguous:
                    line = f"• **{labels[category]}** — select exactly one"
                    if category in links:
                        line += f": {links[category]}"
                    lines.append(line)
                try:
                    await self.bot.db.send_player_dm(
                        after,
                        "⚠️ **Your Globo Sports role selection included multiple "
                        "answers in one category.** I removed the ambiguous choices "
                        "instead of guessing.\n\n"
                        + "\n".join(lines)
                        + "\n\nFor Position or Ego Profile, reopen Server "
                        "Onboarding. Then return to Player Card Studio."
                    )
                except discord.HTTPException:
                    pass

            if blocked:
                await self.bot.db.audit(
                    after.guild.id,
                    after.id,
                    "player_roles.exclusivity_blocked",
                    "unmanageable=" + ",".join(str(role.id) for role in blocked),
                )

    async def role_summary(self, member: discord.Member) -> dict[str, list[str]]:
        from cogs.setup import category_for

        rows = await self.bot.db.fetchall(
            """
            SELECT category,role_id,role_name
            FROM role_config
            WHERE guild_id=?
            """,
            (member.guild.id,),
        )
        by_id = {
            row["role_id"]: (
                row["category"],
                row["role_name"],
            )
            for row in rows
        }

        result = {
            "position": [],
            "playstyle": [],
            "ego": [],
            "primary_strength": [],
        }

        for role in member.roles:
            if role.is_default():
                continue

            # Configured Discord IDs are authoritative. Name inference exists
            # only as a compatibility fallback for roles not scanned yet.
            if role.id in by_id:
                category, name = by_id[role.id]
            else:
                category = category_for(role.name)
                name = role.name

            if category:
                result.setdefault(category, []).append(name)

        return result

    async def registered_position(self, member: discord.Member) -> str | None:
        """Return the member's single canonical competition position."""
        from cogs.setup import split_role_name, normalize

        roles = await self.role_summary(member)
        values = roles.get("position", [])
        if len(values) != 1:
            return None
        raw = split_role_name(values[0])[1] or values[0]
        aliases = {
            "gk": "Goalkeeper",
            "goalkeeper": "Goalkeeper",
            "keeper": "Goalkeeper",
            "defender": "Defender",
            "defence": "Defender",
            "defense": "Defender",
            "midfielder": "Midfielder",
            "midfield": "Midfielder",
            "attacker": "Attacker",
            "attack": "Attacker",
        }
        return aliases.get(normalize(raw))

    @staticmethod
    def position_label(position: str | None) -> str:
        """Return the consistent emoji label used in player-facing messages."""
        labels = {
            "Goalkeeper": "🧤 Goalkeeper",
            "Defender": "🛡️ Defender",
            "Midfielder": "🧠 Midfielder",
            "Attacker": "⚔️ Attacker",
        }
        return labels.get(position or "", "⚠️ Position not selected")

    @player.command(name="register-card", description="Link a player's Rematch name and player-card post.")
    async def register_card(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        rematch_name: str,
        player_card_url: str,
        card_message_url: str | None = None,
    ):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """
            INSERT INTO player_profiles(guild_id,user_id,rematch_name,player_card_url,card_message_url,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(guild_id,user_id) DO UPDATE SET
                rematch_name=excluded.rematch_name,
                player_card_url=excluded.player_card_url,
                card_message_url=excluded.card_message_url,
                updated_at=excluded.updated_at
            """,
            (interaction.guild_id, member.id, rematch_name, player_card_url, card_message_url, utc_now(), utc_now()),
        )
        await interaction.response.send_message(f"✅ Player card linked for {member.mention}.", ephemeral=True)

    @player.command(name="lookup", description="Search a player's full Globo Sports profile.")
    async def lookup(self, interaction: discord.Interaction, member: discord.Member):
        profile = await self.bot.db.fetchone(
            "SELECT * FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, member.id),
        )
        roles = await self.role_summary(member)
        rank = await self.bot.db.fetchone(
            """
            SELECT p.* FROM placement_rankings p
            WHERE p.user_id=? AND p.rank_number IS NOT NULL
            ORDER BY p.generated_at DESC LIMIT 1
            """,
            (member.id,),
        )
        career = await self.bot.db.fetchone(
            """
            SELECT COUNT(DISTINCT tournament_id) events,
                   COALESCE(SUM(goals),0) goals,
                   COALESCE(SUM(assists),0) assists,
                   COALESCE(SUM(interceptions),0) interceptions,
                   COALESCE(SUM(saves),0) saves,
                   COALESCE(SUM(wins),0) wins,
                   COALESCE(SUM(mvps),0) mvps,
                   COALESCE(SUM(performance_points),0) points
            FROM player_event_stats WHERE user_id=?
            """,
            (member.id,),
        )
        trophies = await self.bot.db.fetchall(
            "SELECT trophy_name FROM trophies WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
            (interaction.guild_id, member.id),
        )
        badges = await self.bot.db.fetchall(
            """SELECT a.badge_code,a.rarity
               FROM badge_award_events a
               WHERE a.guild_id=? AND a.user_id=? AND a.event_type='APPLY'
                 AND NOT EXISTS(
                   SELECT 1 FROM badge_award_events r
                   WHERE r.reverses_event_id=a.id AND r.event_type='REVERSE'
                 )
               GROUP BY a.badge_code,a.rarity""",
            (interaction.guild_id, member.id),
        )
        embed = discord.Embed(title=f"🪪 {profile['rematch_name'] if profile and profile['rematch_name'] else member.display_name}", color=discord.Color.blurple())
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="Discord", value=member.mention, inline=False)
        embed.add_field(name="📍 Position", value=", ".join(roles["position"]) or "Not set", inline=True)
        embed.add_field(name="🔥 Playstyle", value=", ".join(roles["playstyle"]) or "Not set", inline=True)
        embed.add_field(name="🧠 Ego", value=", ".join(roles["ego"]) or "Not set", inline=True)
        embed.add_field(name="⭐ Primary Strength", value=", ".join(roles["primary_strength"]) or "Not set", inline=True)
        embed.add_field(
            name="🏆 Current Rank",
            value=rank_badge(rank["rank_number"] if rank else None),
            inline=True,
        )
        embed.add_field(name="📊 Career", value=(
            f"Events **{career['events']}** | Wins **{career['wins']}** | MVPs **{career['mvps']}**\n"
            f"⚽ {career['goals']} | 🎯 {career['assists']} | 🛡️ {career['interceptions']} | 🧤 {career['saves']}\n"
            f"Performance Points **{career['points']}**"
        ), inline=False)
        embed.add_field(name="🏅 Trophies", value="\n".join(f"• {row['trophy_name']}" for row in trophies) or "None yet", inline=False)
        unlocked = sorted(
            (
                BADGES_BY_CODE[row["badge_code"]]
                for row in badges
                if row["badge_code"] in BADGES_BY_CODE
            ),
            key=lambda badge: RARITY_ORDER[badge.rarity],
            reverse=True,
        )
        embed.add_field(
            name=f"🔐 Challenge Badges · {len(unlocked)}",
            value=(
                " · ".join(
                    f"{RARITY_STYLE[badge.rarity][0]} {badge.emoji} **{badge.name}**"
                    for badge in unlocked[:4]
                )
                + (
                    f"\n✨ +{len(unlocked) - 4} more · `/badge showcase`"
                    if len(unlocked) > 4
                    else ""
                )
            )
            or "No hidden badges discovered.",
            inline=False,
        )
        if profile and profile["player_card_url"]:
            embed.add_field(name="Player Card", value=f"[Open Player Card]({profile['player_card_url']})", inline=False)
        # Player lookups are public for quick reference, but automatically
        # disappear to keep active chat channels uncluttered.
        await interaction.response.send_message(embed=embed, delete_after=120)

    @player.command(name="search", description="Search players by Discord or Rematch name.")
    async def search(self, interaction: discord.Interaction, query: str):
        rows = await self.bot.db.fetchall(
            """
            SELECT * FROM player_profiles
            WHERE guild_id=? AND (lower(rematch_name) LIKE lower(?) OR CAST(user_id AS TEXT)=?)
            ORDER BY rematch_name LIMIT 20
            """,
            (interaction.guild_id, f"%{query.strip()}%", query.strip()),
        )
        if not rows:
            await interaction.response.send_message("❌ No player profile found.", ephemeral=True)
            return
        await interaction.response.send_message(
            "\n".join(f"<@{row['user_id']}> — **{row['rematch_name'] or 'Unnamed'}**" for row in rows),
            ephemeral=True,
        )

    @player.command(name="eligibility", description="Check all five competition eligibility steps.")
    async def eligibility(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        if not isinstance(member, discord.Member):
            return
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if onboarding:
            result = await onboarding.competition_eligibility(member)
            steps = result["steps"]
            names = {
                "position": "📍 Position",
                "ego": "🔥 Ego Profile",
                "playstyle": "🧬 Playstyle",
                "primary_strength": "🎯 Primary Strength",
                "player_card": "🪪 Published Player Card",
            }
            lines = [
                f"{'✅' if complete else '❌'} {names[key]}"
                for key, complete in steps.items()
            ]
            lines.append(
                f"{'✅' if result['has_cardholder'] else '❌'} 🪪 Cardholder access"
            )
            lines.append(
                f"{'✅' if result['has_verified'] else '❌'} 🟢 Verified Player access"
            )
            await interaction.response.send_message(
                (
                    "🏆 **Competition eligible**\n" if result["eligible"]
                    else "🔒 **Onboarding incomplete**\n"
                )
                + "\n".join(lines),
                ephemeral=True,
            )
            return
        roles = await self.role_summary(member)
        missing = [name.replace("_", " ").title() for name in ("position","playstyle","ego","primary_strength") if len(roles.get(name, [])) != 1]
        await interaction.response.send_message(
            "✅ Event eligible." if not missing else "❌ Missing or conflicting: " + ", ".join(missing),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(PlayerCog(bot))
