from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands, tasks

from challenge_badges import (
    BADGES,
    BADGES_BY_CODE,
    LADDER_PLAYERS_PER_GAME,
    RARITY_ORDER,
    RARITY_STYLE,
)
from checks import require_staff
from config import settings
from database import utc_now
from server_architecture import channel_id


log = logging.getLogger(__name__)
NUMERIC_FIELDS = ("goals", "assists", "interceptions", "saves", "mvps")


def _json_object(value: str) -> dict:
    cleaned = value.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("The image reader did not return a JSON object.")
    result = json.loads(cleaned[start : end + 1])
    if not isinstance(result, dict):
        raise ValueError("The image reader returned an invalid result.")
    return result


class ChallengeBadgeCog(commands.Cog):
    badge = app_commands.Group(
        name="badge",
        description="Hidden Challenge Ladder achievements.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.announcement_worker.start()

    async def cog_unload(self) -> None:
        self.announcement_worker.cancel()

    async def _roster_context(self, challenge_id: int) -> tuple[int, dict[int, dict]]:
        challenge = await self.bot.db.fetchone(
            "SELECT guild_id FROM challenges WHERE id=?",
            (challenge_id,),
        )
        if not challenge:
            raise ValueError("Challenge not found.")
        guild_id = int(challenge["guild_id"])
        rows = await self.bot.db.fetchall(
            """SELECT r.user_id,r.side,r.squad_role,p.rematch_name
               FROM ladder_challenge_roster_members r
               LEFT JOIN player_profiles p
                 ON p.guild_id=? AND p.user_id=r.user_id
               WHERE r.challenge_id=? AND r.active=1
               ORDER BY r.side,r.squad_role,r.user_id""",
            (guild_id, challenge_id),
        )
        aliases = await self.bot.db.fetchall(
            "SELECT user_id,alias FROM player_aliases WHERE guild_id=?",
            (guild_id,),
        )
        alias_map: dict[int, list[str]] = defaultdict(list)
        for row in aliases:
            alias_map[int(row["user_id"])].append(str(row["alias"]))
        guild = self.bot.get_guild(guild_id)
        roster: dict[int, dict] = {}
        for row in rows:
            user_id = int(row["user_id"])
            names = [str(row["rematch_name"] or "").strip()]
            member = guild.get_member(user_id) if guild else None
            if member:
                names.extend((member.display_name, member.name))
            names.extend(alias_map.get(user_id, []))
            roster[user_id] = {
                "user_id": user_id,
                "side": str(row["side"]),
                "role": str(row["squad_role"]),
                "names": sorted({name for name in names if name}, key=str.casefold),
            }
        if not roster:
            raise ValueError("The challenge squad roster is empty.")
        return guild_id, roster

    async def extract_package_stats(self, package_id: int) -> str:
        """Stage per-game OCR rows; official totals remain unchanged until approval."""
        if not settings.openai_api_key:
            return "⚠️ Badge scan unavailable: screenshot-stat API is not configured."
        package = await self.bot.db.fetchone(
            "SELECT * FROM ladder_evidence_packages WHERE id=?",
            (package_id,),
        )
        if not package:
            return "⚠️ Badge scan unavailable: evidence package not found."
        items = await self.bot.db.fetchall(
            """SELECT id,game_number,source_url FROM ladder_evidence_items
               WHERE package_id=? ORDER BY game_number""",
            (package_id,),
        )
        guild_id, roster = await self._roster_context(int(package["challenge_id"]))
        roster_text = "\n".join(
            (
                f"user_id={player['user_id']} side={player['side']} "
                f"names={json.dumps(player['names'], ensure_ascii=False)}"
            )
            for player in roster.values()
        )
        content: list[dict] = [
            {
                "type": "input_text",
                "text": (
                    "Read each supplied Rematch scoreboard as a separate game. "
                    "Return only visible player rows. Columns are Goal, Assist, Pass, "
                    "Interception, Save, and Score; ignore Pass, Score, jersey-number "
                    "boxes, and Total match rows. MVP is 1 only when visibly marked. "
                    "Match names only to this locked challenge roster and return the "
                    "provided numeric user_id. Never invent a player or value. If a row "
                    "is unreadable, omit it for staff correction.\n"
                    f"LOCKED ROSTER:\n{roster_text}\n"
                    "Return JSON: {\"games\":[{\"game_number\":1,\"players\":["
                    "{\"user_id\":123,\"detected_name\":\"name\",\"goals\":0,"
                    "\"assists\":0,\"interceptions\":0,\"saves\":0,\"mvps\":0,"
                    "\"confidence\":0.0}]}]}."
                ),
            }
        ]
        content.extend(
            {
                "type": "input_image",
                "image_url": str(item["source_url"]),
                "detail": "high",
            }
            for item in items
        )
        try:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=settings.openai_api_key,
                timeout=90.0,
                max_retries=2,
            )
            response = await client.responses.create(
                model=settings.openai_vision_model,
                input=[{"role": "user", "content": content}],
            )
            parsed = _json_object(response.output_text)
        except Exception as exc:
            log.warning(
                "Challenge badge extraction failed for package %s: %s",
                package_id,
                exc,
            )
            return "⚠️ Per-game badge scan needs staff entry before achievements can unlock."

        item_by_game = {int(item["game_number"]): item for item in items}
        clean_rows: list[dict] = []
        seen: set[tuple[int, int]] = set()
        for game in parsed.get("games", []):
            try:
                game_number = int(game["game_number"])
            except (KeyError, TypeError, ValueError):
                continue
            evidence = item_by_game.get(game_number)
            if not evidence:
                continue
            for player in game.get("players", []):
                try:
                    user_id = int(player["user_id"])
                    values = {field: int(player[field]) for field in NUMERIC_FIELDS}
                    confidence = min(
                        1.0,
                        max(0.0, float(player.get("confidence", 0) or 0)),
                    )
                except (KeyError, TypeError, ValueError):
                    continue
                if (
                    user_id not in roster
                    or (game_number, user_id) in seen
                    or any(value < 0 or value > 99 for value in values.values())
                ):
                    continue
                seen.add((game_number, user_id))
                clean_rows.append(
                    {
                        "evidence_item_id": int(evidence["id"]),
                        "package_id": package_id,
                        "challenge_id": int(package["challenge_id"]),
                        "game_number": game_number,
                        "guild_id": guild_id,
                        "user_id": user_id,
                        "detected_name": str(player.get("detected_name", ""))[:100],
                        **values,
                        "confidence": confidence,
                    }
                )
        if not clean_rows:
            return "⚠️ Per-game badge scan found no safe player rows; staff correction is required."

        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                for row in clean_rows:
                    await db.execute(
                        """INSERT INTO ladder_game_stat_rows(
                           evidence_item_id,package_id,challenge_id,game_number,
                           guild_id,user_id,detected_name,goals,assists,
                           interceptions,saves,mvps,confidence,status,created_at,
                           updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)
                           ON CONFLICT(evidence_item_id,user_id) DO UPDATE SET
                           detected_name=excluded.detected_name,
                           goals=excluded.goals,assists=excluded.assists,
                           interceptions=excluded.interceptions,
                           saves=excluded.saves,mvps=excluded.mvps,
                           confidence=excluded.confidence,status='pending',
                           updated_at=excluded.updated_at
                           WHERE ladder_game_stat_rows.status='pending'""",
                        (
                            row["evidence_item_id"],
                            row["package_id"],
                            row["challenge_id"],
                            row["game_number"],
                            row["guild_id"],
                            row["user_id"],
                            row["detected_name"],
                            row["goals"],
                            row["assists"],
                            row["interceptions"],
                            row["saves"],
                            row["mvps"],
                            row["confidence"],
                            utc_now(),
                            utc_now(),
                        ),
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        # Registered substitutes are eligible squad members, but a 3v3
        # screenshot contains exactly three players per side. Counting the
        # entire locked roster made valid packages look incomplete whenever
        # either side registered a substitute.
        expected = LADDER_PLAYERS_PER_GAME * len(items)
        grouped: dict[int, list[str]] = defaultdict(list)
        for row in clean_rows:
            grouped[int(row["game_number"])].append(
                f"<@{row['user_id']}> · ⚽{row['goals']} 🎯{row['assists']} "
                f"🛡️{row['interceptions']} 🧤{row['saves']} ⭐{row['mvps']} "
                f"· {round(float(row['confidence']) * 100)}%"
            )
        review_lines = [
            f"**Game {game_number}**\n" + "\n".join(lines)
            for game_number, lines in sorted(grouped.items())
        ]
        lowest_confidence = min(float(row["confidence"]) for row in clean_rows)
        gate = (
            "✅ Ready for staff certification"
            if len(clean_rows) == expected and lowest_confidence >= 0.90
            else "⚠️ Correct incomplete or low-confidence rows before approval"
        )
        return (
            f"🏅 **Challenge stat review:** {len(clean_rows)}/{expected} player-game "
            f"rows · lowest confidence {round(lowest_confidence * 100)}%\n"
            f"{gate}\n\n"
            + "\n\n".join(review_lines)
        )[:3000]

    @badge.command(name="showcase", description="Show unlocked Challenge badges.")
    async def showcase(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        member = member or interaction.user
        rows = await self.bot.db.fetchall(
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
        by_tier: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            badge = BADGES_BY_CODE.get(str(row["badge_code"]))
            if badge:
                by_tier[badge.rarity].append(
                    f"{badge.emoji} **{badge.name}**\n└ *{badge.description}*"
                )
        highest = max(
            (RARITY_ORDER[tier] for tier in by_tier),
            default=0,
        )
        highest_name = next(
            (tier.title() for tier, value in RARITY_ORDER.items() if value == highest),
            "Unawakened",
        )
        embed = discord.Embed(
            title=f"🏅 {member.display_name} — Hidden Badge Vault",
            description=(
                f"**Unlocked:** {len(rows)} · **Highest Tier:** {highest_name}\n"
                "Badge requirements remain hidden. Approved Challenge games reveal them."
            ),
            color=discord.Color.from_rgb(
                *(self._tier_rgb(max(by_tier, key=lambda tier: RARITY_ORDER[tier])))
            )
            if by_tier
            else discord.Color.dark_grey(),
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        for tier in sorted(by_tier, key=lambda value: RARITY_ORDER[value], reverse=True):
            icon, _ = RARITY_STYLE[tier]
            embed.add_field(
                name=f"{icon} {tier.upper()} · {len(by_tier[tier])}",
                value="\n\n".join(sorted(by_tier[tier]))[:1024],
                inline=False,
            )
        if not rows:
            embed.add_field(
                name="🔒 Vault Sealed",
                value="Complete approved Ladder Challenge games to begin discovering badges.",
                inline=False,
            )
        embed.set_footer(
            text="Globo Sports • Hidden conditions • Evidence-backed unlocks"
        )
        await interaction.response.send_message(
            embed=embed,
            delete_after=120,
        )

    @staticmethod
    def _tier_rgb(tier: str) -> tuple[int, int, int]:
        color = int(RARITY_STYLE[tier][1])
        return ((color >> 16) & 255, (color >> 8) & 255, color & 255)

    @badge.command(
        name="review-game",
        description="Staff: correct one evidence-backed game stat line before approval.",
    )
    async def review_game(
        self,
        interaction: discord.Interaction,
        challenge_id: int,
        game_number: app_commands.Range[int, 1, 3],
        member: discord.Member,
        goals: app_commands.Range[int, 0, 99] = 0,
        assists: app_commands.Range[int, 0, 99] = 0,
        interceptions: app_commands.Range[int, 0, 99] = 0,
        saves: app_commands.Range[int, 0, 99] = 0,
        mvps: app_commands.Range[int, 0, 1] = 0,
    ) -> None:
        if not await require_staff(interaction):
            return
        item = await self.bot.db.fetchone(
            """SELECT i.id evidence_item_id,i.package_id,p.guild_id,p.status
               FROM ladder_evidence_items i
               JOIN ladder_evidence_packages p ON p.id=i.package_id
               WHERE p.challenge_id=? AND i.game_number=?
               ORDER BY p.revision DESC LIMIT 1""",
            (challenge_id, game_number),
        )
        participant = await self.bot.db.fetchone(
            """SELECT 1 FROM ladder_challenge_roster_members
               WHERE challenge_id=? AND user_id=? AND active=1""",
            (challenge_id, member.id),
        )
        if (
            not item
            or int(item["guild_id"]) != interaction.guild_id
            or item["status"] != "pending"
            or not participant
        ):
            await interaction.response.send_message(
                "❌ A pending archived game and active squad player are required.",
                ephemeral=True,
            )
            return
        now = utc_now()
        await self.bot.db.execute(
            """INSERT INTO ladder_game_stat_rows(
               evidence_item_id,package_id,challenge_id,game_number,guild_id,
               user_id,detected_name,goals,assists,interceptions,saves,mvps,
               confidence,status,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1.0,'pending',?,?)
               ON CONFLICT(evidence_item_id,user_id) DO UPDATE SET
               detected_name=excluded.detected_name,goals=excluded.goals,
               assists=excluded.assists,interceptions=excluded.interceptions,
                saves=excluded.saves,mvps=excluded.mvps,confidence=1.0,
                status='pending',updated_at=excluded.updated_at
                WHERE ladder_game_stat_rows.status='pending'""",
            (
                item["evidence_item_id"],
                item["package_id"],
                challenge_id,
                game_number,
                interaction.guild_id,
                member.id,
                member.display_name,
                goals,
                assists,
                interceptions,
                saves,
                mvps,
                now,
                now,
            ),
        )
        await interaction.response.send_message(
            f"✅ Game {game_number} stats saved for {member.mention}. "
            "They remain pending until the series is approved.",
            ephemeral=True,
        )

    async def dispatch_pending_announcements(self, guild_id: int | None = None) -> None:
        params: tuple = ()
        guild_filter = ""
        if guild_id is not None:
            guild_filter = "AND r.guild_id=?"
            params = (guild_id,)
        rows = await self.bot.db.fetchall(
            f"""SELECT r.*,a.badge_code,a.rarity
                FROM badge_announcement_receipts r
                JOIN badge_award_events a ON a.id=r.award_event_id
                WHERE r.status IN ('PENDING','FAILED') {guild_filter}
                ORDER BY r.created_at LIMIT 10""",
            params,
        )
        for row in rows:
            claim_token = uuid4().hex
            stale_before = (
                datetime.now(timezone.utc) - timedelta(minutes=5)
            ).isoformat()
            async with self.bot.db._write_lock:
                cursor = await self.bot.db.connection.execute(
                    """UPDATE badge_announcement_receipts
                       SET claim_token=?,claimed_at=?,updated_at=?
                       WHERE id=? AND status IN ('PENDING','FAILED')
                         AND (claim_token IS NULL OR claimed_at<?)""",
                    (
                        claim_token,
                        utc_now(),
                        utc_now(),
                        row["id"],
                        stale_before,
                    ),
                )
                await self.bot.db.connection.commit()
            if cursor.rowcount != 1:
                continue
            badge = BADGES_BY_CODE.get(str(row["badge_code"]))
            if not badge or not badge.announce_unlock:
                await self.bot.db.execute(
                    """UPDATE badge_announcement_receipts
                       SET status='SKIPPED',claim_token=NULL,claimed_at=NULL,
                           updated_at=? WHERE id=? AND claim_token=?""",
                    (utc_now(), row["id"], claim_token),
                )
                continue
            guild = self.bot.get_guild(int(row["guild_id"]))
            if not guild:
                await self.bot.db.execute(
                    """UPDATE badge_announcement_receipts
                       SET status='FAILED',claim_token=NULL,claimed_at=NULL,
                           attempt_count=attempt_count+1,
                           last_error='Guild unavailable',updated_at=?
                       WHERE id=? AND claim_token=?""",
                    (utc_now(), row["id"], claim_token),
                )
                continue
            announcement = guild.get_channel(channel_id("clubhouse"))
            if not isinstance(announcement, discord.abc.Messageable):
                await self.bot.db.execute(
                    """UPDATE badge_announcement_receipts
                       SET status='FAILED',attempt_count=attempt_count+1,
                           last_error='Clubhouse channel unavailable',
                           claim_token=NULL,claimed_at=NULL,updated_at=?
                       WHERE id=? AND claim_token=?""",
                    (utc_now(), row["id"], claim_token),
                )
                continue
            marker = f"Globo Badge • Receipt B{row['id']}"
            found = None
            try:
                async for message in announcement.history(limit=50):
                    if any(embed.footer.text == marker for embed in message.embeds if embed.footer):
                        found = message
                        break
            except (discord.Forbidden, discord.HTTPException):
                found = None
            if found:
                await self.bot.db.execute(
                    """UPDATE badge_announcement_receipts SET status='SENT',
                       channel_id=?,message_id=?,claim_token=NULL,claimed_at=NULL,
                       sent_at=?,updated_at=? WHERE id=? AND claim_token=?""",
                    (
                        announcement.id,
                        found.id,
                        utc_now(),
                        utc_now(),
                        row["id"],
                        claim_token,
                    ),
                )
                continue
            icon, color = RARITY_STYLE[badge.rarity]
            embed = discord.Embed(
                title=f"{icon} HIDDEN BADGE DISCOVERED",
                description=(
                    f"<@{row['user_id']}> unlocked\n\n"
                    f"{badge.emoji} **{badge.name}**\n"
                    f"**{badge.rarity.upper()} TIER**\n\n"
                    "The unlock condition remains classified."
                ),
                color=color,
            )
            embed.set_footer(text=marker)
            try:
                message = await announcement.send(embed=embed)
            except (discord.Forbidden, discord.HTTPException) as exc:
                await self.bot.db.execute(
                    """UPDATE badge_announcement_receipts
                       SET status='FAILED',attempt_count=attempt_count+1,
                           last_error=?,claim_token=NULL,claimed_at=NULL,
                           updated_at=? WHERE id=? AND claim_token=?""",
                    (str(exc)[:500], utc_now(), row["id"], claim_token),
                )
                continue
            await self.bot.db.execute(
                """UPDATE badge_announcement_receipts SET status='SENT',
                   channel_id=?,message_id=?,attempt_count=attempt_count+1,
                   claim_token=NULL,claimed_at=NULL,sent_at=?,updated_at=?
                   WHERE id=? AND claim_token=?""",
                (
                    announcement.id,
                    message.id,
                    utc_now(),
                    utc_now(),
                    row["id"],
                    claim_token,
                ),
            )

    async def dispatch_pending_private_badges(
        self,
        guild_id: int | None = None,
        challenge_id: int | None = None,
    ) -> None:
        """Deliver one restart-safe badge-unlock DM per player and challenge."""
        filters = [
            "status IN ('PENDING','FAILED')",
            "attempt_count<3",
        ]
        params: list[int] = []
        if guild_id is not None:
            filters.append("guild_id=?")
            params.append(int(guild_id))
        if challenge_id is not None:
            filters.append("challenge_id=?")
            params.append(int(challenge_id))
        groups = await self.bot.db.fetchall(
            f"""SELECT guild_id,challenge_id,user_id,MIN(created_at) AS queued_at
                FROM badge_private_delivery_receipts
                WHERE {' AND '.join(filters)}
                GROUP BY guild_id,challenge_id,user_id
                ORDER BY queued_at
                LIMIT 10""",
            tuple(params),
        )
        for group in groups:
            claim_token = uuid4().hex
            now = utc_now()
            stale_before = (
                datetime.now(timezone.utc) - timedelta(minutes=5)
            ).isoformat()
            async with self.bot.db._write_lock:
                cursor = await self.bot.db.connection.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET claim_token=?,claimed_at=?,updated_at=?
                       WHERE guild_id=? AND challenge_id=? AND user_id=?
                         AND status IN ('PENDING','FAILED')
                         AND attempt_count<3
                         AND (claim_token IS NULL OR claimed_at<?)""",
                    (
                        claim_token,
                        now,
                        now,
                        int(group["guild_id"]),
                        int(group["challenge_id"]),
                        int(group["user_id"]),
                        stale_before,
                    ),
                )
                await self.bot.db.connection.commit()
            if cursor.rowcount < 1:
                continue

            claimed = await self.bot.db.fetchall(
                """SELECT receipt.id AS receipt_id,award.id AS award_event_id,
                          award.badge_code,award.rarity
                   FROM badge_private_delivery_receipts receipt
                   JOIN badge_award_events award
                     ON award.id=receipt.award_event_id
                   WHERE receipt.claim_token=?
                     AND receipt.guild_id=? AND receipt.challenge_id=?
                     AND receipt.user_id=?
                     AND award.event_type='APPLY'
                     AND NOT EXISTS(
                         SELECT 1 FROM badge_award_events reversal
                         WHERE reversal.reverses_event_id=award.id
                           AND reversal.event_type='REVERSE'
                     )
                   ORDER BY award.id""",
                (
                    claim_token,
                    int(group["guild_id"]),
                    int(group["challenge_id"]),
                    int(group["user_id"]),
                ),
            )
            if not claimed:
                await self.bot.db.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET status='SKIPPED',claim_token=NULL,claimed_at=NULL,
                           last_error='Award was reversed before delivery',
                           updated_at=?
                       WHERE claim_token=?""",
                    (utc_now(), claim_token),
                )
                continue

            badges = []
            seen_codes: set[str] = set()
            for row in claimed:
                code = str(row["badge_code"])
                badge = BADGES_BY_CODE.get(code)
                if badge and code not in seen_codes:
                    badges.append(badge)
                    seen_codes.add(code)
            if not badges:
                await self.bot.db.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET status='SKIPPED',claim_token=NULL,claimed_at=NULL,
                           last_error='Badge definition unavailable',updated_at=?
                       WHERE claim_token=?""",
                    (utc_now(), claim_token),
                )
                continue

            user_id = int(group["user_id"])
            guild = self.bot.get_guild(int(group["guild_id"]))
            recipient = guild.get_member(user_id) if guild else None
            if recipient is None:
                recipient = self.bot.get_user(user_id)
            if recipient is None:
                try:
                    recipient = await self.bot.fetch_user(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    recipient = None
            if recipient is None:
                await self.bot.db.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET status=CASE WHEN attempt_count+1>=3
                                      THEN 'SKIPPED' ELSE 'FAILED' END,
                           attempt_count=attempt_count+1,
                           last_error='Player unavailable',
                           claim_token=NULL,claimed_at=NULL,updated_at=?
                       WHERE claim_token=?""",
                    (utc_now(), claim_token),
                )
                continue

            marker = (
                f"Globo Badge DM | C{int(group['challenge_id'])} | U{user_id}"
            )
            found = None
            try:
                dm_channel = recipient.dm_channel or await recipient.create_dm()
                async for message in dm_channel.history(limit=30):
                    if message.author.id != self.bot.user.id:
                        continue
                    if any(
                        embed.footer
                        and embed.footer.text == marker
                        for embed in message.embeds
                    ):
                        found = message
                        break
            except (discord.Forbidden, discord.HTTPException):
                found = None
            if found:
                await self.bot.db.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET status='SENT',message_id=?,attempt_count=attempt_count+1,
                           claim_token=NULL,claimed_at=NULL,sent_at=?,updated_at=?
                       WHERE claim_token=?""",
                    (found.id, utc_now(), utc_now(), claim_token),
                )
                continue

            lines = []
            for badge in sorted(
                badges,
                key=lambda item: (
                    RARITY_ORDER.get(item.rarity, 0),
                    item.name.casefold(),
                ),
                reverse=True,
            ):
                tier_icon, _ = RARITY_STYLE[badge.rarity]
                lines.append(
                    f"{tier_icon} {badge.emoji} **{badge.name}** "
                    f"- **{badge.rarity.upper()}**\n"
                    f"{badge.private_unlock_reason()}"
                )
            embed = discord.Embed(
                title=(
                    f"\U0001f3c5 CHALLENGE #{int(group['challenge_id'])} "
                    "- BADGES EARNED"
                ),
                description=(
                    "Your approved Ladder match added the following "
                    "badge unlocks to your Globo Sports profile:\n\n"
                    + "\n".join(lines)
                ),
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.add_field(
                name="\U0001f4cb Private Unlock Receipt",
                value=(
                    "You are shown exactly how each earned badge was unlocked. "
                    "Uncollected badge requirements remain hidden."
                ),
                inline=False,
            )
            embed.set_footer(text=marker)
            try:
                message = await self.bot.db.send_player_dm(
                    recipient,
                    embed=embed,
                    lifetime_hours=48,
                )
            except discord.Forbidden:
                await self.bot.db.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET status='SKIPPED',attempt_count=attempt_count+1,
                           last_error='Player DMs are closed',
                           claim_token=NULL,claimed_at=NULL,updated_at=?
                       WHERE claim_token=?""",
                    (utc_now(), claim_token),
                )
                continue
            except discord.HTTPException as exc:
                await self.bot.db.execute(
                    """UPDATE badge_private_delivery_receipts
                       SET status=CASE WHEN attempt_count+1>=3
                                      THEN 'SKIPPED' ELSE 'FAILED' END,
                           attempt_count=attempt_count+1,last_error=?,
                           claim_token=NULL,claimed_at=NULL,updated_at=?
                       WHERE claim_token=?""",
                    (str(exc)[:500], utc_now(), claim_token),
                )
                continue
            await self.bot.db.execute(
                """UPDATE badge_private_delivery_receipts
                   SET status='SENT',message_id=?,
                       attempt_count=attempt_count+1,
                       claim_token=NULL,claimed_at=NULL,sent_at=?,updated_at=?
                   WHERE claim_token=?""",
                (message.id, utc_now(), utc_now(), claim_token),
            )

    @tasks.loop(seconds=60)
    async def announcement_worker(self) -> None:
        try:
            await self.dispatch_pending_announcements()
            await self.dispatch_pending_private_badges()
            top25_cog = self.bot.get_cog("Top25Cog")
            if top25_cog:
                await top25_cog.refresh_latest_completed_recap_profiles()
        except Exception:
            log.exception("Challenge badge announcement worker failed")

    @announcement_worker.before_loop
    async def before_announcement_worker(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ChallengeBadgeCog(bot))
