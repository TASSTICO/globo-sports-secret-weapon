from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from challenge_badges import BADGES_BY_CODE, RARITY_ORDER, RARITY_STYLE
from database import utc_now
from visuals import rank_badge


def trophy_icon(name: str) -> str:
    value = name.casefold()
    if "champion" in value or "first place" in value:
        return "🏆"
    if "runner" in value or "second place" in value:
        return "🥈"
    if "third place" in value:
        return "🥉"
    if "mvp" in value:
        return "⭐"
    if "goal" in value or "golden boot" in value:
        return "⚽"
    if "assist" in value:
        return "🎯"
    if "defen" in value or "interception" in value:
        return "🛡️"
    if "save" in value or "keeper" in value:
        return "🧤"
    return "🏅"


def trophy_label(name: str) -> str:
    """Remove a stored display emoji so the cabinet adds exactly one icon."""
    cleaned = name.strip()
    for icon in ("🏆", "🥇", "🥈", "🥉", "🏅", "⭐", "⚽", "🎯", "🛡️", "🧤"):
        if cleaned.startswith(icon):
            return cleaned[len(icon):].lstrip(" —-·")
    return cleaned


class CareerCog(commands.Cog):
    career = app_commands.Group(
        name="career", description="Persistent player career profiles."
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @career.command(name="profile", description="Show a player's approved career totals.")
    async def profile(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ):
        member = member or interaction.user
        profile = await self.bot.db.fetchone(
            "SELECT * FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, member.id),
        )
        totals = await self.bot.db.fetchone(
            """SELECT COUNT(DISTINCT match_id) matches,
                      COALESCE(SUM(goals),0) goals,
                      COALESCE(SUM(assists),0) assists,
                      COALESCE(SUM(interceptions),0) interceptions,
                      COALESCE(SUM(saves),0) saves,
                      COALESCE(SUM(mvps),0) mvps,
                      COALESCE(SUM(win),0) wins
               FROM career_match_stats WHERE guild_id=? AND user_id=?""",
            (interaction.guild_id, member.id),
        )
        event_totals = await self.bot.db.fetchone(
            """SELECT COUNT(DISTINCT s.tournament_id) events,
                      COALESCE(SUM(s.performance_points),0) points
               FROM player_event_stats s
               JOIN tournaments t ON t.id=s.tournament_id
               WHERE t.guild_id=? AND s.user_id=?""",
            (interaction.guild_id, member.id),
        )
        trophies = await self.bot.db.fetchall(
            """SELECT tr.*, t.name AS tournament_name
               FROM trophies tr
               LEFT JOIN tournaments t ON t.id=tr.tournament_id
               WHERE tr.guild_id=? AND tr.user_id=?
               ORDER BY tr.id DESC""",
            (interaction.guild_id, member.id),
        )
        details = await self.bot.db.fetchone(
            "SELECT * FROM player_card_details WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, member.id),
        )
        ranking = await self.bot.db.fetchone(
            """SELECT t.id AS tournament_id,t.name AS tournament_name,
                      pr.rank_number
               FROM tournaments t
               JOIN roster_members rm ON rm.tournament_id=t.id
               LEFT JOIN placement_rankings pr
                 ON pr.tournament_id=t.id AND pr.user_id=rm.user_id
               WHERE t.guild_id=? AND rm.user_id=?
               ORDER BY t.id DESC LIMIT 1""",
            (interaction.guild_id, member.id),
        )
        challenge = await self.bot.db.fetchone(
            "SELECT * FROM challenge_player_stats WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, member.id),
        )
        badges = await self.bot.db.fetchall(
            """SELECT a.badge_code,a.rarity,MIN(a.created_at) earned_at
               FROM badge_award_events a
               WHERE a.guild_id=? AND a.user_id=? AND a.event_type='APPLY'
                 AND NOT EXISTS(
                   SELECT 1 FROM badge_award_events r
                   WHERE r.reverses_event_id=a.id AND r.event_type='REVERSE'
                 )
               GROUP BY a.badge_code,a.rarity""",
            (interaction.guild_id, member.id),
        )
        recent_matches = await self.bot.db.fetchall(
            """SELECT c.match_id,c.goals,c.assists,c.interceptions,c.saves,
                      c.mvps,c.win,c.approved_at,m.round_number,t.name AS tournament_name
               FROM career_match_stats c
               LEFT JOIN matches m ON m.id=c.match_id
               LEFT JOIN tournaments t ON t.id=m.tournament_id
               WHERE c.guild_id=? AND c.user_id=?
               ORDER BY c.approved_at DESC,c.match_id DESC LIMIT 5""",
            (interaction.guild_id, member.id),
        )

        matches = totals["matches"]
        losses = max(0, matches - totals["wins"])
        win_rate = round(totals["wins"] / matches * 100) if matches else 0
        rank_text = rank_badge(
            ranking["rank_number"] if ranking else None
        )
        embed = discord.Embed(
            title=f"🏆 {member.display_name} — Globo Career",
            description=(
                "Lifetime totals from **staff-approved Globo Sports matches**.\n"
                "Tournament and Ladder records are displayed separately."
            ),
            color=discord.Color.from_rgb(245, 183, 39),
        )
        embed.set_author(
            name="GLOBO SPORTS • OFFICIAL PLAYER PROFILE",
            icon_url=member.display_avatar.url,
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(
            name="🪪 Player Identity",
            value=(
                f"**Rematch:** "
                f"{profile['rematch_name'] if profile and profile['rematch_name'] else 'Not linked'}\n"
                f"**Top 25 Rank:** {rank_text}\n"
                f"**Career Hardware:** 🏆 **{len(trophies)}**"
            ),
            inline=False,
        )
        if details:
            embed.add_field(
                name="⚽ Player Card",
                value=(
                    f"📍 **Position:** {details['position']}\n"
                    f"🧬 **Playstyle:** {details['playstyle']}\n"
                    f"🔥 **Ego:** {details['ego']}\n"
                    f"⭐ **Class:** {details['player_class']}\n"
                    f"🎯 **Strength:** {details['primary_strength']}"
                ),
                inline=False,
            )
        embed.add_field(
            name="🏟️ Lifetime Event Record",
            value=(
                f"**Events:** {event_totals['events']}\n"
                f"**Matches:** {matches}\n"
                f"**Record:** {totals['wins']}W–{losses}L\n"
                f"**Win Rate:** {win_rate}%\n"
                f"**Performance Points:** {event_totals['points']}"
            ),
            inline=True,
        )
        embed.add_field(
            name="📊 Lifetime Event Stats",
            value=(
                f"⚽ Goals: **{totals['goals']}**\n"
                f"🎯 Assists: **{totals['assists']}**\n"
                f"🛡️ Interceptions: **{totals['interceptions']}**\n"
                f"🧤 Saves: **{totals['saves']}**\n"
                f"⭐ MVPs: **{totals['mvps']}**"
            ),
            inline=True,
        )
        if trophies:
            featured = []
            for trophy in trophies[:6]:
                context = (
                    f"\n└ *{trophy['tournament_name']}*"
                    if trophy["tournament_name"]
                    else ""
                )
                featured.append(
                    f"{trophy_icon(trophy['trophy_name'])} "
                    f"**{trophy_label(trophy['trophy_name'])}**{context}"
                )
            if len(trophies) > 6:
                featured.append(
                    f"✨ **+{len(trophies) - 6} more honors** · Use `/trophy showcase`"
                )
            cabinet = "\n\n".join(featured)
        else:
            cabinet = (
                "🔒 **The cabinet is ready.**\n"
                "Compete in official Globo Sports events to earn your first honor."
            )
        embed.add_field(
            name=f"🏛️ TROPHY CABINET · {len(trophies)} PIECES",
            value=cabinet,
            inline=False,
        )

        ladder_text = "No official ladder matches yet."
        if challenge:
            ladder_text = (
                f"**Record:** {challenge['wins']}W–{challenge['losses']}L\n"
                f"**Current Streak:** {challenge['current_streak']}\n"
                f"**Best Streak:** {challenge['best_streak']}\n"
                f"**Ranks Climbed:** {challenge['ranks_climbed']}"
            )
        embed.add_field(
            name="⚔️ Ladder Stats",
            value=ladder_text,
            inline=False,
        )
        featured_badges = sorted(
            (
                BADGES_BY_CODE[row["badge_code"]]
                for row in badges
                if row["badge_code"] in BADGES_BY_CODE
            ),
            key=lambda badge: (
                RARITY_ORDER[badge.rarity],
                badge.name.casefold(),
            ),
            reverse=True,
        )
        if featured_badges:
            badge_lines = [
                (
                    f"{RARITY_STYLE[badge.rarity][0]} {badge.emoji} "
                    f"**{badge.name}** · {badge.rarity.title()}"
                )
                for badge in featured_badges[:6]
            ]
            if len(featured_badges) > 6:
                badge_lines.append(
                    f"✨ **+{len(featured_badges) - 6} more** · Use `/badge showcase`"
                )
            badge_value = "\n".join(badge_lines)
        else:
            badge_value = (
                "🔒 No hidden Challenge badges discovered yet.\n"
                "Approved Ladder games can unlock them."
            )
        embed.add_field(
            name=f"🏅 HIDDEN BADGE VAULT · {len(featured_badges)}",
            value=badge_value,
            inline=False,
        )
        if recent_matches:
            history_lines = []
            for row in recent_matches:
                event_name = row["tournament_name"] or "Official Match"
                round_text = (
                    f"R{row['round_number']} · "
                    if row["round_number"] is not None
                    else ""
                )
                result = "W" if int(row["win"] or 0) else "L"
                history_lines.append(
                    f"**{result}** · {round_text}{event_name}\n"
                    f"└ ⚽{row['goals']} 🎯{row['assists']} 🛡️{row['interceptions']} "
                    f"🧤{row['saves']} ⭐{row['mvps']}"
                )
            embed.add_field(
                name="🕰️ RECENT MATCH HISTORY",
                value="\n\n".join(history_lines)[:1024],
                inline=False,
            )
        card_link = None
        if profile:
            card_link = profile["card_message_url"] or profile["player_card_url"]
        if card_link:
            embed.url = card_link
            embed.add_field(
                name="🔗 Official Card",
                value=f"[Open the published player card]({card_link})",
                inline=False,
            )
        embed.set_footer(
            text="Globo Sports • Lifetime event history • Ladder statistics tracked separately"
        )
        await interaction.response.send_message(embed=embed, delete_after=120)

    @career.command(
        name="record-match",
        description="Record approved per-player stats for a completed match.",
    )
    async def record_match(
        self,
        interaction: discord.Interaction,
        match_id: int,
        member: discord.Member,
        goals: app_commands.Range[int, 0, 99] = 0,
        assists: app_commands.Range[int, 0, 99] = 0,
        interceptions: app_commands.Range[int, 0, 999] = 0,
        saves: app_commands.Range[int, 0, 999] = 0,
        mvps: app_commands.Range[int, 0, 99] = 0,
    ):
        if not await require_staff(interaction):
            return
        match = await self.bot.db.fetchone(
            """SELECT m.*,t.guild_id FROM matches m
               JOIN tournaments t ON t.id=m.tournament_id
               WHERE m.id=? AND m.status='completed'""",
            (match_id,),
        )
        roster = (
            await self.bot.db.fetchone(
                "SELECT team_id FROM roster_members WHERE tournament_id=? AND user_id=?",
                (match["tournament_id"], member.id),
            )
            if match
            else None
        )
        if (
            not match
            or not roster
            or roster["team_id"] not in (match["team1_id"], match["team2_id"])
        ):
            await interaction.response.send_message(
                "Completed match or participating player not found.", ephemeral=True
            )
            return
        won = int(
            (
                roster["team_id"] == match["team1_id"]
                and match["team1_score"] > match["team2_score"]
            )
            or (
                roster["team_id"] == match["team2_id"]
                and match["team2_score"] > match["team1_score"]
            )
        )
        await self.bot.db.execute(
            """INSERT INTO career_match_stats(
               match_id,guild_id,user_id,team_id,goals,assists,interceptions,
               saves,mvps,win,approved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(match_id,user_id) DO UPDATE SET
               goals=excluded.goals,assists=excluded.assists,
               interceptions=excluded.interceptions,saves=excluded.saves,
               mvps=excluded.mvps,win=excluded.win,
               approved_at=excluded.approved_at""",
            (
                match_id, match["guild_id"], member.id, roster["team_id"],
                goals, assists, interceptions, saves, mvps, won, utc_now(),
            ),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "career.record_match",
            f"match={match_id}; player={member.id}",
        )
        await interaction.response.send_message(
            "Approved career ledger updated.", ephemeral=True
        )

    @career.command(
        name="add-alias", description="Add a searchable historical alias to a player."
    )
    async def add_alias(
        self, interaction: discord.Interaction, member: discord.Member, alias: str
    ):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """INSERT INTO player_aliases(guild_id,user_id,alias,created_at)
               VALUES(?,?,?,?) ON CONFLICT(guild_id,alias)
               DO UPDATE SET user_id=excluded.user_id""",
            (interaction.guild_id, member.id, alias.strip()[:100], utc_now()),
        )
        await interaction.response.send_message("Career alias saved.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(CareerCog(bot))
