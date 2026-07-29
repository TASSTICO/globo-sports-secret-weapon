from __future__ import annotations

import asyncio
import hashlib

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now
from server_architecture import channel_id


class MatchPassportsCog(commands.Cog):
    passport = app_commands.Group(
        name="match-passport",
        description="Publish one canonical public record for an official series.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._match_locks: dict[tuple[int, int], asyncio.Lock] = {}

    async def build_match_passport(
        self,
        guild_id: int,
        match_id: int,
    ) -> tuple[discord.Embed, str, str]:
        match = await self.bot.db.fetchone(
            """SELECT m.*,t.guild_id,t.name tournament_name,
                      a.name team1_name,a.emoji team1_emoji,
                      b.name team2_name,b.emoji team2_emoji
               FROM matches m
               JOIN tournaments t ON t.id=m.tournament_id
               JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id
               WHERE m.id=? AND t.guild_id=?""",
            (match_id, guild_id),
        )
        if not match:
            raise ValueError("That match does not exist in this server.")

        evidence = await self.bot.db.fetchone(
            """SELECT
                 COUNT(*) received,
                 SUM(CASE WHEN state IN ('APPROVED','APPLIED','ARCHIVED')
                          THEN 1 ELSE 0 END) approved,
                 SUM(CASE WHEN state='ARCHIVED' THEN 1 ELSE 0 END) archived
               FROM competition_evidence
               WHERE match_id=? AND state NOT IN ('DUPLICATE','REJECTED','VOID')""",
            (match_id,),
        )
        stats = await self.bot.db.fetchone(
            """SELECT COUNT(*) total,
                      SUM(CASE WHEN status='approved' THEN 1 ELSE 0 END) approved,
                      (SELECT COUNT(*) FROM stat_scan_rows r
                       JOIN stat_scan_batches x ON x.id=r.batch_id
                       WHERE x.match_id=? AND r.user_id IS NULL) unresolved,
                      (SELECT COUNT(*) FROM stat_scan_rows r
                       JOIN stat_scan_batches x ON x.id=r.batch_id
                       WHERE x.match_id=?) player_rows
               FROM stat_scan_batches WHERE match_id=?""",
            (match_id, match_id, match_id),
        )
        conflicts = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM competition_evidence
               WHERE match_id=? AND state='NEEDS_REVIEW'""",
            (match_id,),
        )
        pending_result = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM scoreboard_submissions
               WHERE match_id=? AND status='pending'""",
            (match_id,),
        )
        exception = await self.bot.db.fetchone(
            """SELECT id FROM match_evidence_exceptions
               WHERE match_id=? AND revoked_at IS NULL LIMIT 1""",
            (match_id,),
        )

        score_known = (
            match["team1_score"] is not None
            and match["team2_score"] is not None
        )
        result_official = (
            score_known
            and match["status"] == "completed"
            and not int(pending_result["total"] or 0)
        )
        if score_known:
            first = int(match["team1_score"])
            second = int(match["team2_score"])
            if first > second:
                winner = f"{match['team1_emoji']} **{match['team1_name']} won**"
            elif second > first:
                winner = f"{match['team2_emoji']} **{match['team2_name']} won**"
            else:
                winner = "🤝 **Series drawn**"
            result_text = f"{winner}\nSeries score: **{first}–{second}**"
        else:
            result_text = "⏳ Series result has not been approved."

        received = int(evidence["received"] or 0)
        approved = int(evidence["approved"] or 0)
        archived = int(evidence["archived"] or 0)
        stats_total = int(stats["total"] or 0)
        stats_approved = int(stats["approved"] or 0)
        unresolved = int(stats["unresolved"] or 0)
        player_rows = int(stats["player_rows"] or 0)
        expected_games = (
            int(match["team1_score"] or 0) + int(match["team2_score"] or 0)
            if score_known else 0
        )
        evidence_complete = (
            expected_games > 0
            and received >= expected_games
            and archived >= expected_games
            and not int(conflicts["total"] or 0)
        )
        stats_complete = (
            stats_total > 0
            and stats_total == stats_approved
            and player_rows > 0
            and unresolved == 0
            and evidence_complete
        )
        state = (
            "official"
            if result_official and stats_complete
            else "provisional"
            if result_official
            else "review"
            if received
            else "live"
            if match["status"] == "live"
            else "scheduled"
        )
        colors = {
            "official": discord.Color.green(),
            "provisional": discord.Color.gold(),
            "review": discord.Color.orange(),
            "live": discord.Color.red(),
            "scheduled": discord.Color.blurple(),
        }
        embed = discord.Embed(
            title=f"🏟️ {match['tournament_name']} — MATCH PASSPORT",
            description=(
                f"**Round {match['round_number']}**\n"
                f"{match['team1_emoji']} **{match['team1_name']}**\n"
                f"### VS\n"
                f"{match['team2_emoji']} **{match['team2_name']}**"
            ),
            color=colors[state],
        )
        embed.add_field(name="🏆 Series Result", value=result_text, inline=False)
        embed.add_field(
            name="📸 Evidence Package",
            value=(
                f"Received: **{received}** · Approved: **{approved}** · "
                f"Archived: **{archived}**"
                + ("\n⚖️ Commissioner evidence ruling recorded." if exception else "")
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Player Statistics",
            value=(
                f"Approved game sheets: **{stats_approved}/{stats_total}**\n"
                + (
                    "✅ Player totals are official."
                    if stats_complete
                    else "⏳ Player totals remain under review."
                )
            ),
            inline=False,
        )
        embed.add_field(
            name="📍 Official Status",
            value={
                "official": "✅ SERIES AND PLAYER STATS OFFICIAL",
                "provisional": "🟡 SERIES OFFICIAL · PLAYER STATS PROVISIONAL",
                "review": "🟠 STAFF REVIEW IN PROGRESS",
                "live": "🔴 LIVE",
                "scheduled": "⚪ SCHEDULED",
            }[state],
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports · One series · One evidence package · One official record"
        )
        digest = hashlib.sha256(
            repr(
                (
                    match_id, match["tournament_name"], match["round_number"],
                    match["team1_name"], match["team1_emoji"],
                    match["team2_name"], match["team2_emoji"],
                    match["status"], match["team1_score"],
                    match["team2_score"], received, approved, archived,
                    expected_games, stats_total, stats_approved, unresolved,
                    player_rows, bool(exception), int(conflicts["total"] or 0),
                    state,
                )
            ).encode()
        ).hexdigest()
        return embed, digest, state

    async def refresh_match(self, guild_id: int, match_id: int) -> bool:
        async with self._match_locks.setdefault(
            (guild_id, match_id), asyncio.Lock()
        ):
            row = await self.bot.db.fetchone(
                """SELECT * FROM match_passports
                   WHERE guild_id=? AND match_id=?""",
                (guild_id, match_id),
            )
            channel = self.bot.get_channel(
                int(row["channel_id"])
                if row and row["channel_id"]
                else channel_id("match_passports")
            )
            if not isinstance(channel, discord.TextChannel):
                return False
            embed, digest, public_state = await self.build_match_passport(
                guild_id, match_id
            )
            message = None
            if row and row["message_id"]:
                try:
                    message = await channel.fetch_message(int(row["message_id"]))
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    message = None
            try:
                if message is None:
                    message = await channel.send(embed=embed)
                elif digest != row["content_hash"] or (
                    public_state != row["public_state"]
                ):
                    await message.edit(embed=embed)
                await self.bot.db.execute(
                    """INSERT INTO match_passports(
                           guild_id,passport_key,competition_type,tournament_id,
                           match_id,channel_id,message_id,public_state,
                           content_hash,created_at,updated_at)
                       SELECT ?,?,'tournament',m.tournament_id,m.id,?,?,?,?,?,?
                       FROM matches m WHERE m.id=?
                       ON CONFLICT(passport_key) DO UPDATE SET
                           channel_id=excluded.channel_id,
                           message_id=excluded.message_id,
                           public_state=excluded.public_state,
                           content_hash=excluded.content_hash,
                           updated_at=excluded.updated_at""",
                    (
                        guild_id, f"match:{match_id}", channel.id, message.id,
                        public_state, digest, utc_now(), utc_now(), match_id,
                    ),
                )
                return True
            except (discord.Forbidden, discord.HTTPException) as exc:
                await self.bot.db.audit(
                    guild_id, 0, "match_passport.refresh_failed",
                    f"match={match_id};error={type(exc).__name__}",
                )
                return False

    @passport.command(
        name="publish",
        description="Publish or refresh the canonical Passport for one series.",
    )
    async def publish(
        self,
        interaction: discord.Interaction,
        match_id: int,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        destination = channel or interaction.channel
        if not isinstance(destination, discord.TextChannel):
            await interaction.followup.send(
                "Choose a standard text channel for the Match Passport.",
                ephemeral=True,
            )
            return
        try:
            embed, digest, public_state = await self.build_match_passport(
                interaction.guild_id, match_id
            )
        except ValueError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        existing = await self.bot.db.fetchone(
            "SELECT * FROM match_passports WHERE guild_id=? AND match_id=?",
            (interaction.guild_id, match_id),
        )
        message = None
        if existing and existing["channel_id"] and existing["message_id"]:
            old_channel = interaction.guild.get_channel(
                int(existing["channel_id"])
            )
            if isinstance(old_channel, discord.TextChannel):
                try:
                    message = await old_channel.fetch_message(
                        int(existing["message_id"])
                    )
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    message = None
        if message:
            await message.edit(embed=embed)
        else:
            message = await destination.send(embed=embed)
        await self.bot.db.execute(
            """INSERT INTO match_passports(
                   guild_id,passport_key,competition_type,tournament_id,
                   match_id,channel_id,message_id,public_state,content_hash,
                   created_at,updated_at)
               SELECT ?,?,'tournament',m.tournament_id,m.id,?,?,?, ?,?,?
               FROM matches m WHERE m.id=?
               ON CONFLICT(passport_key) DO UPDATE SET
                   channel_id=excluded.channel_id,
                   message_id=excluded.message_id,
                   public_state=excluded.public_state,
                   content_hash=excluded.content_hash,
                   updated_at=excluded.updated_at""",
            (
                interaction.guild_id, f"match:{match_id}",
                message.channel.id, message.id,
                public_state,
                digest, utc_now(), utc_now(), match_id,
            ),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "match_passport.published",
            f"match={match_id};message={message.id}",
        )
        await interaction.followup.send(
            f"✅ Match Passport ready: {message.jump_url}",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(MatchPassportsCog(bot))
