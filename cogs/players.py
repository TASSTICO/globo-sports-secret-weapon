from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now
from visuals import rank_badge


class PlayerCog(commands.Cog):
    player = app_commands.Group(name="player", description="Player profiles, cards, and career history.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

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

            # Prefer the member's live Discord role name. This prevents stale
            # scan data or visually similar reaction emojis from causing a
            # correctly named role to be rejected or placed in the wrong
            # category. Saved role IDs remain a fallback for legacy roles.
            live_category = category_for(role.name)
            if live_category:
                category = live_category
                name = role.name
            elif role.id in by_id:
                category, name = by_id[role.id]
            else:
                category = None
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

    @player.command(name="eligibility", description="Check the four required role categories.")
    async def eligibility(self, interaction: discord.Interaction, member: discord.Member | None = None):
        member = member or interaction.user
        if not isinstance(member, discord.Member):
            return
        roles = await self.role_summary(member)
        missing = [name.replace("_", " ").title() for name in ("position","playstyle","ego","primary_strength") if len(roles.get(name, [])) != 1]
        await interaction.response.send_message(
            "✅ Event eligible." if not missing else "❌ Missing or conflicting: " + ", ".join(missing),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(PlayerCog(bot))
