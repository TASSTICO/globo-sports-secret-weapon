from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
import json

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from checks import require_commissioner
from competition_operations import CompetitionOperations
from database import utc_now
from server_architecture import channel_id


MATCH_RESULTS_CHANNEL_ID = channel_id("submit_results")
LIVE_MATCH_CENTER_CHANNEL_ID = channel_id("live_match_center")
FALLBACK_MATCH_ARCHIVE_CHANNEL_ID = channel_id("commissioner_review")
MAX_RECOVERY_BYTES = 25 * 1024 * 1024
LEGACY_RESULTS_BOARD_IDS = (
    1530477155434106892,
    1531073411944550431,
)


class CommissionerView(discord.ui.View):
    def __init__(self, cog: "CommissionerCog", tournament_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.tournament_id = tournament_id
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id:
                item.custom_id = f"{item.custom_id}:{tournament_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await require_commissioner(interaction)

    @discord.ui.button(label="Refresh", emoji="🔄", style=discord.ButtonStyle.primary,
                       custom_id="globo:commissioner:refresh")
    async def refresh(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.edit_message(
            embed=await self.cog.build_dashboard(self.tournament_id), view=self)

    @discord.ui.button(label="Pending Work", emoji="📋", style=discord.ButtonStyle.secondary,
                       custom_id="globo:commissioner:pending")
    async def pending(self, interaction: discord.Interaction, _: discord.ui.Button):
        issues = await CompetitionOperations(
            self.cog.bot.db
        ).pending_work(
            guild_id=interaction.guild_id,
            tournament_id=self.tournament_id,
        )
        replacements = await self.cog.bot.db.fetchall(
            "SELECT display_name,preferred_positions FROM replacement_queue WHERE tournament_id=? AND status='waiting' LIMIT 20",
            (self.tournament_id,))
        text = ["**Commissioner Control Tower**"]
        text += (
            [
                f"{'🔴' if item.blocking_at_finalization else '🟠'} "
                f"**{item.count}** {item.label}"
                for item in issues
            ]
            or ["✅ No competition-integrity exceptions are waiting."]
        )
        text += ["", f"**Replacement queue — {len(replacements)}**"]
        text += [f"{r['display_name']} · {r['preferred_positions']}" for r in replacements]
        await interaction.response.send_message("\n".join(text)[:3900], ephemeral=True)

    @discord.ui.button(label="Backup", emoji="💾", style=discord.ButtonStyle.success,
                       custom_id="globo:commissioner:backup")
    async def backup(self, interaction: discord.Interaction, _: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        destination = await self.cog.bot.db.backup(reason="dashboard")
        await interaction.followup.send(f"Verified backup created: `{destination}`", ephemeral=True)


class CommissionerCog(commands.Cog):
    commissioner = app_commands.Group(name="commissioner", description="Executive operations dashboard.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _match_archive_channel(self, guild_id: int):
        configured = await self.bot.db.get_setting(
            guild_id, "match_log_channel_id"
        )
        archive_id = (
            int(configured)
            if configured
            else FALLBACK_MATCH_ARCHIVE_CHANNEL_ID
        )
        archive = self.bot.get_channel(archive_id)
        if archive is None:
            try:
                archive = await self.bot.fetch_channel(archive_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        return archive

    async def auto_archive_approved_evidence(
        self,
        guild_id: int,
        *,
        limit: int = 10,
        stat_batch_id: int | None = None,
    ) -> tuple[list[int], list[int]]:
        """Archive intact approved sources and delete intake only after proof."""
        archive = await self._match_archive_channel(guild_id)
        if not isinstance(archive, discord.abc.Messageable):
            return [], []
        batch_filter = ""
        params: list[int] = [guild_id]
        if stat_batch_id is not None:
            batch_filter = " AND stat_batch_id=?"
            params.append(stat_batch_id)
        params.append(limit)
        rows = await self.bot.db.fetchall(
            f"""SELECT * FROM competition_evidence
               WHERE guild_id=? AND competition_type='tournament'
                 AND state IN ('APPROVED','APPLIED')
                 AND archive_message_id IS NULL
                 {batch_filter}
               ORDER BY id LIMIT ?""",
            tuple(params),
        )
        archived_ids: list[int] = []
        failed_ids: list[int] = []
        source_messages: dict[
            tuple[int, int], discord.Message
        ] = {}
        for row in rows:
            source = self.bot.get_channel(int(row["source_channel_id"]))
            if source is None:
                try:
                    source = await self.bot.fetch_channel(
                        int(row["source_channel_id"])
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    source = None
            try:
                message = (
                    await source.fetch_message(int(row["source_message_id"]))
                    if source and hasattr(source, "fetch_message")
                    else None
                )
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                message = None
            if message is None:
                failed_ids.append(int(row["id"]))
                continue
            attachment = next(
                (
                    item
                    for item in message.attachments
                    if row["source_attachment_id"] is None
                    or item.id == int(row["source_attachment_id"])
                ),
                None,
            )
            if attachment is None:
                failed_ids.append(int(row["id"]))
                continue
            try:
                payload = await attachment.read(use_cached=True)
            except discord.HTTPException:
                failed_ids.append(int(row["id"]))
                continue
            digest = hashlib.sha256(payload).hexdigest()
            if row["content_hash"] and digest != row["content_hash"]:
                failed_ids.append(int(row["id"]))
                continue
            embed = discord.Embed(
                title=(
                    f"📁 Match {row['match_id']} — Verified Evidence"
                    if row["match_id"]
                    else f"📁 Evidence #{row['id']} — Verified"
                ),
                description=(
                    f"Evidence record: **#{row['id']}**\n"
                    f"Stat batch: **{row['stat_batch_id'] or 'N/A'}**\n"
                    "SHA-256 verified before permanent archival."
                ),
                color=discord.Color.green(),
            )
            embed.set_footer(
                text="Globo Sports • Automatic permanent evidence archive"
            )
            try:
                archived = await archive.send(
                    embed=embed,
                    file=discord.File(
                        BytesIO(payload),
                        filename=attachment.filename
                        or f"evidence-{row['id']}.png",
                    ),
                )
            except (discord.Forbidden, discord.HTTPException):
                failed_ids.append(int(row["id"]))
                continue
            if len(archived.attachments) != 1:
                failed_ids.append(int(row["id"]))
                continue
            try:
                archived_payload = await archived.attachments[0].read(
                    use_cached=True
                )
            except discord.HTTPException:
                failed_ids.append(int(row["id"]))
                continue
            if hashlib.sha256(archived_payload).hexdigest() != digest:
                failed_ids.append(int(row["id"]))
                continue
            permanent_url = archived.attachments[0].url
            now = utc_now()
            await self.bot.db.execute(
                """UPDATE competition_evidence
                   SET state='ARCHIVED',archive_channel_id=?,
                       archive_message_id=?,archived_at=?,updated_at=?,
                       attachment_url=?,quarantine_reasons='[]'
                   WHERE id=? AND archive_message_id IS NULL""",
                (
                    archive.id,
                    archived.id,
                    now,
                    now,
                    permanent_url,
                    row["id"],
                ),
            )
            await self.bot.db.execute(
                """INSERT OR REPLACE INTO evidence_archives(
                   source_message_id,guild_id,source_channel_id,
                   archive_channel_id,archive_message_id,match_id,archived_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    row["source_message_id"],
                    guild_id,
                    row["source_channel_id"],
                    archive.id,
                    archived.id,
                    row["match_id"],
                    now,
                ),
            )
            if row["stat_batch_id"]:
                batch = await self.bot.db.fetchone(
                    "SELECT image_urls FROM stat_scan_batches WHERE id=?",
                    (row["stat_batch_id"],),
                )
                if batch:
                    urls = json.loads(batch["image_urls"] or "[]")
                    old_base = row["attachment_url"].split("?", 1)[0]
                    urls = [
                        permanent_url
                        if value.split("?", 1)[0] == old_base
                        else value
                        for value in urls
                    ]
                    await self.bot.db.execute(
                        "UPDATE stat_scan_batches SET image_urls=? WHERE id=?",
                        (json.dumps(urls), row["stat_batch_id"]),
                    )
            await self.bot.db.execute(
                """UPDATE processed_match_images SET attachment_url=?
                   WHERE guild_id=? AND message_id=?
                     AND attachment_url LIKE ?""",
                (
                    permanent_url,
                    guild_id,
                    row["source_message_id"],
                    row["attachment_url"].split("?", 1)[0] + "%",
                ),
            )
            archived_ids.append(int(row["id"]))
            source_messages[
                (int(row["source_channel_id"]), int(row["source_message_id"]))
            ] = message

        for (source_channel_id, source_message_id), message in source_messages.items():
            remaining = await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM competition_evidence
                   WHERE guild_id=? AND source_channel_id=?
                     AND source_message_id=?
                     AND state!='ARCHIVED'""",
                (guild_id, source_channel_id, source_message_id),
            )
            registered = await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM competition_evidence
                   WHERE guild_id=? AND source_channel_id=?
                     AND source_message_id=?""",
                (guild_id, source_channel_id, source_message_id),
            )
            if (
                int(remaining["total"] or 0) == 0
                and int(registered["total"] or 0) == len(message.attachments)
            ):
                try:
                    await message.delete()
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    pass
        if archived_ids:
            await self.bot.db.audit(
                guild_id,
                0,
                "automation.evidence_archived",
                f"evidence_ids={archived_ids}",
            )
        return archived_ids, failed_ids

    async def relocate_results_boards(
        self,
        guild_id: int,
        *,
        actor_id: int,
    ) -> dict[str, int]:
        """Move known permanent boards out of screenshot intake, idempotently."""
        source = self.bot.get_channel(MATCH_RESULTS_CHANNEL_ID)
        destination = self.bot.get_channel(LIVE_MATCH_CENTER_CHANNEL_ID)
        if source is None:
            try:
                source = await self.bot.fetch_channel(MATCH_RESULTS_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                source = None
        if destination is None:
            try:
                destination = await self.bot.fetch_channel(
                    LIVE_MATCH_CENTER_CHANNEL_ID
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                destination = None
        if not hasattr(source, "fetch_message") or not isinstance(
            destination, discord.abc.Messageable
        ):
            return {"moved": 0, "already": 0, "missing": len(LEGACY_RESULTS_BOARD_IDS)}

        moved = 0
        already = 0
        missing = 0
        for source_id in LEGACY_RESULTS_BOARD_IDS:
            setting_key = f"results_board_relocated_{source_id}"
            destination_id = await self.bot.db.get_setting(guild_id, setting_key)
            if destination_id and hasattr(destination, "fetch_message"):
                try:
                    await destination.fetch_message(int(destination_id))
                    try:
                        leftover = await source.fetch_message(source_id)
                        try:
                            await leftover.unpin(
                                reason="Relocated to Live Match Center"
                            )
                        except (
                            discord.NotFound,
                            discord.Forbidden,
                            discord.HTTPException,
                        ):
                            pass
                        await leftover.delete()
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        pass
                    already += 1
                    continue
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    pass
            try:
                original = await source.fetch_message(source_id)
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                missing += 1
                continue
            files: list[discord.File] = []
            try:
                files = [
                    await attachment.to_file(use_cached=True)
                    for attachment in original.attachments
                ]
                relocated = await destination.send(
                    content=original.content or None,
                    embeds=original.embeds,
                    files=files,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                missing += 1
                continue
            if (
                len(relocated.embeds) != len(original.embeds)
                or len(relocated.attachments) != len(original.attachments)
            ):
                try:
                    await relocated.delete()
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    pass
                missing += 1
                continue
            await self.bot.db.set_setting(
                guild_id, setting_key, str(relocated.id)
            )
            try:
                await original.unpin(reason="Relocated to Live Match Center")
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                pass
            try:
                await original.delete()
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                # The permanent copy is verified; a leftover can be retried safely.
                pass
            moved += 1
        if moved:
            await self.bot.db.audit(
                guild_id,
                actor_id,
                "automation.results_boards_relocated",
                (
                    f"moved={moved};already={already};missing={missing};"
                    f"destination={LIVE_MATCH_CENTER_CHANNEL_ID}"
                ),
            )
        return {"moved": moved, "already": already, "missing": missing}

    async def prepare_results_channel(
        self,
        guild_id: int,
        *,
        actor_id: int,
        apply: bool,
    ) -> dict[str, int | bool]:
        """Reset completed-event intake without touching unsafe evidence."""
        active = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM tournaments
               WHERE guild_id=? AND status NOT IN ('completed','cancelled')""",
            (guild_id,),
        )
        if int(active["total"] or 0):
            return {
                "blocked": True,
                "bot_logs": 0,
                "archived_sources": 0,
                "preserved": 0,
                "panel": 0,
            }
        channel = self.bot.get_channel(MATCH_RESULTS_CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(MATCH_RESULTS_CHANNEL_ID)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("Submit Results is unavailable.")

        panel_setting = await self.bot.db.get_setting(
            guild_id, "results_intake_panel_message_id"
        )
        panel_id = int(panel_setting) if panel_setting else 0
        bot_logs: list[discord.Message] = []
        archived_sources: list[discord.Message] = []
        preserved = 0
        # Results is an intake surface, not a permanent archive. A bounded scan
        # prevents an old/high-volume channel from holding an interaction open.
        async for message in channel.history(limit=500):
            if message.pinned or message.id == panel_id:
                preserved += 1
                continue
            if message.author.id == self.bot.user.id and not message.attachments:
                bot_logs.append(message)
                continue
            if not message.attachments:
                preserved += 1
                continue
            evidence = await self.bot.db.fetchall(
                """SELECT state,archive_channel_id,archive_message_id,
                          archived_at,quarantine_reasons
                   FROM competition_evidence
                   WHERE guild_id=? AND source_channel_id=?
                     AND source_message_id=?""",
                (guild_id, channel.id, message.id),
            )
            if len(evidence) != len(message.attachments) or not evidence:
                preserved += 1
                continue
            try:
                safe = all(
                    row["state"] == "ARCHIVED"
                    and row["archive_channel_id"]
                    and row["archive_message_id"]
                    and row["archived_at"]
                    and json.loads(row["quarantine_reasons"] or "[]") == []
                    for row in evidence
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                safe = False
            if not safe:
                preserved += 1
                continue
            if not apply:
                archived_sources.append(message)
                continue
            verified = True
            for row in evidence:
                archive = self.bot.get_channel(int(row["archive_channel_id"]))
                if archive is None:
                    try:
                        archive = await self.bot.fetch_channel(
                            int(row["archive_channel_id"])
                        )
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        verified = False
                        break
                try:
                    archived_message = await asyncio.wait_for(
                        archive.fetch_message(int(row["archive_message_id"])),
                        timeout=5,
                    )
                except (
                    AttributeError,
                    asyncio.TimeoutError,
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    verified = False
                    break
                if not archived_message.attachments:
                    verified = False
                    break
            if verified:
                archived_sources.append(message)
            else:
                preserved += 1

        if not apply:
            return {
                "blocked": False,
                "bot_logs": len(bot_logs),
                "archived_sources": len(archived_sources),
                "preserved": preserved,
                "panel": panel_id,
            }
        await self.bot.db.backup(reason="prepare-results-channel")
        deleted_logs = 0
        deleted_sources = 0
        for message in bot_logs:
            try:
                await message.delete()
                deleted_logs += 1
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        for message in archived_sources:
            try:
                await message.delete()
                deleted_sources += 1
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        automatic_intake_guide = (
            "Upload every scoreboard screenshot from one Best-of series in "
            "**one message**. No slash command or form is required.\n\n"
            "**Automatic workflow**\n"
            "1. Upload 2 screenshots for a 2-0 series or 3 for a 2-1 series\n"
            "2. The bot identifies the event or active ladder challenge\n"
            "3. If needed, choose one clear routing/winner button\n"
            "4. Staff compares the extracted values and approves\n"
            "5. The bot archives evidence and updates official totals\n\n"
            "Adding `Match 4` or `Challenge #12` is optional but remains a "
            "supported fallback.\n\n"
            "Duplicate images are rejected automatically.\n"
            "Statistics, standings, and ranks change only after staff approval.\n"
            "Approved screenshots are preserved in the private evidence archive "
            "before their intake message is removed."
        )
        embed = discord.Embed(
            title="📸 GLOBO SPORTS — SUBMIT MATCH RESULTS",
            description=automatic_intake_guide if automatic_intake_guide else (
                "This channel is the automatic evidence intake for official events.\n\n"
                "**Captains — post only:**\n"
                "1️⃣ The match number\n"
                "2️⃣ Every end-of-game scoreboard screenshot from the Best-of series\n"
                "3️⃣ The series winner and final series score\n\n"
                "**Example**\n"
                "`Match 4 — Team A defeats Team D, 2–1`\n"
                "Attach all three scoreboard images to the same message.\n\n"
                "🤖 The bot connects the match, rejects duplicates, extracts player "
                "statistics, and creates a staff approval ticket automatically.\n"
                "🔒 Statistics and standings change only after staff approval.\n"
                "📁 Approved screenshots are preserved in the private evidence archive "
                "before their intake message is removed."
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="✅ Screenshot standard",
            value=(
                "Full scoreboard visible • Player names readable • Goals, assists, "
                "interceptions, saves, and MVP visible"
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports • Screenshot → extraction → staff approval → archive"
        )
        panel = await channel.send(embed=embed)
        try:
            await panel.pin(reason="Canonical automatic results-intake guide")
        except (discord.Forbidden, discord.HTTPException):
            pass
        await self.bot.db.set_setting(
            guild_id, "results_intake_panel_message_id", str(panel.id)
        )
        await self.bot.db.audit(
            guild_id,
            actor_id,
            "commissioner.prepare_results_channel",
            (
                f"bot_logs={deleted_logs};archived_sources={deleted_sources};"
                f"preserved={preserved};panel={panel.id}"
            ),
        )
        return {
            "blocked": False,
            "bot_logs": deleted_logs,
            "archived_sources": deleted_sources,
            "preserved": preserved,
            "panel": panel.id,
        }

    async def build_health_report(
        self,
        guild: discord.Guild,
        tournament_id: int | None = None,
    ) -> tuple[discord.Embed, bool]:
        checks: list[tuple[bool, str]] = []
        integrity = await self.bot.db.fetchone("PRAGMA quick_check")
        integrity_value = integrity[0] if integrity else "unavailable"
        checks.append((integrity_value == "ok", f"Database quick check: {integrity_value}"))
        foreign_keys = await self.bot.db.fetchall("PRAGMA foreign_key_check")
        checks.append((not foreign_keys, f"Foreign-key violations: {len(foreign_keys)}"))
        suffix = " AND tournament_id=?" if tournament_id else ""
        params = (tournament_id,) if tournament_id else ()
        failures = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM announcement_deliveries "
            "WHERE status='failed'" + suffix,
            params,
        )
        pending = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM competition_evidence "
            "WHERE state='NEEDS_REVIEW'" + suffix,
            params,
        )
        unarchived = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM competition_evidence "
            "WHERE state IN ('APPROVED','APPLIED') "
            "AND archive_message_id IS NULL" + suffix,
            params,
        )
        checks.extend(
            (
                (
                    int(failures["total"] or 0) == 0,
                    f"Failed Discord deliveries: {int(failures['total'] or 0)}",
                ),
                (
                    int(pending["total"] or 0) == 0,
                    f"Quarantined evidence: {int(pending['total'] or 0)}",
                ),
                (
                    int(unarchived["total"] or 0) == 0,
                    "Approved evidence awaiting archive: "
                    f"{int(unarchived['total'] or 0)}",
                ),
            )
        )
        ticket_tool = next(
            (
                member for member in guild.members
                if member.bot and "ticket tool" in member.display_name.lower()
            ),
            None,
        )
        support = next(
            (
                category for category in guild.categories
                if "player support" in category.name.lower()
            ),
            None,
        )
        if ticket_tool and support:
            permissions = support.permissions_for(ticket_tool)
            ready = (
                permissions.view_channel
                and permissions.send_messages
                and permissions.manage_channels
            )
            checks.append(
                (
                    ready,
                    "Ticket Tool → PLAYER SUPPORT: "
                    + ("ready" if ready else "missing channel permissions"),
                )
            )
        elif support:
            checks.append((False, "Ticket Tool bot member was not detected"))
        checks.append((len(self.bot.cogs) >= 30, f"Loaded bot modules: {len(self.bot.cogs)}"))
        healthy = all(ok for ok, _ in checks)
        embed = discord.Embed(
            title="🛡️ Globo Sports — Commissioner Health",
            description=(
                "✅ **Release gate passed.**"
                if healthy
                else "⚠️ **Action is required before consequential publication.**"
            ),
            color=discord.Color.green() if healthy else discord.Color.orange(),
        )
        embed.add_field(
            name="System checks",
            value="\n".join(
                f"{'✅' if ok else '❌'} {label}" for ok, label in checks
            )[:1024],
            inline=False,
        )
        embed.set_footer(text=f"Read-only health audit • {utc_now()}")
        return embed, healthy

    async def cog_load(self):
        rows = await self.bot.db.fetchall("SELECT tournament_id,message_id FROM dashboard_panels")
        for row in rows:
            if row["tournament_id"]:
                self.bot.add_view(CommissionerView(self, row["tournament_id"]), message_id=row["message_id"])

    async def build_dashboard(self, tournament_id: int) -> discord.Embed:
        event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=?", (tournament_id,))
        if not event:
            return discord.Embed(title="Event not found", color=discord.Color.red())
        queries = {
            "teams": "SELECT COUNT(*) total FROM teams WHERE tournament_id=?",
            "roster": "SELECT COUNT(*) total FROM roster_members WHERE tournament_id=? AND is_sub=0",
            "registered": "SELECT COUNT(*) total FROM registrations WHERE tournament_id=?",
            "checked": "SELECT COUNT(*) total FROM checkins WHERE tournament_id=? AND status='checked_in'",
            "matches": "SELECT COUNT(*) total FROM matches WHERE tournament_id=?",
            "completed": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='completed'",
            "stats": "SELECT COUNT(*) total FROM player_event_stats WHERE tournament_id=?",
            "replacements": "SELECT COUNT(*) total FROM replacement_queue WHERE tournament_id=? AND status='waiting'",
            "live": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='live'",
            "reported": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='reported'",
            "reviews": """SELECT COUNT(*) total FROM scoreboard_submissions s JOIN matches m ON m.id=s.match_id
                         WHERE m.tournament_id=? AND s.status='pending'""",
            "delivery_failures": "SELECT COUNT(*) total FROM announcement_deliveries WHERE tournament_id=? AND status='failed'",
        }
        counts = {}
        for key, sql in queries.items():
            counts[key] = (await self.bot.db.fetchone(sql, (tournament_id,)))["total"]
        limit = {"1v1": 1, "3v3": 3, "5v5": 5}.get(event["mode"].lower(), 5)
        invalid = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM (SELECT team_id FROM roster_members WHERE tournament_id=? AND is_sub=0
               GROUP BY team_id HAVING COUNT(*)<>?)""", (tournament_id, limit))
        embed = discord.Embed(title=f"🎛️ {event['name']} — Executive Dashboard", color=discord.Color.blurple())
        embed.add_field(name="Status", value=event["status"].upper(), inline=True)
        event_os = await self.bot.db.fetchone(
            """SELECT preset_key,lifecycle_state FROM event_preset_instances
               WHERE tournament_id=?""",
            (tournament_id,),
        )
        if event_os:
            embed.add_field(
                name="🏟️ Event OS",
                value=(
                    f"Preset: **{event_os['preset_key']}**\n"
                    f"Stage: **{event_os['lifecycle_state'].replace('_', ' ').title()}**"
                ),
                inline=True,
            )
        embed.add_field(name="Teams", value=f"{counts['teams']}/{event['max_teams']}", inline=True)
        embed.add_field(name="Rostered", value=str(counts["roster"]), inline=True)
        embed.add_field(name="Registered / Checked In", value=f"{counts['registered']} / {counts['checked']}")
        embed.add_field(name="Matches", value=f"{counts['completed']}/{counts['matches']}")
        embed.add_field(name="Live / Reported", value=f"{counts['live']} / {counts['reported']}")
        embed.add_field(name="Reviews / Replacements", value=f"{counts['reviews']} / {counts['replacements']}")
        embed.add_field(name="Stats Entered", value=f"{counts['stats']}/{counts['roster']}")
        readiness = []
        if counts["teams"] < 2: readiness.append("Create at least two teams")
        if invalid["total"]: readiness.append(f"Correct {invalid['total']} invalid roster(s) for {event['mode']}")
        if counts["matches"] == 0: readiness.append("Create a schedule or bracket")
        if counts["reviews"]: readiness.append(f"Review {counts['reviews']} scoreboard submission(s)")
        if counts["delivery_failures"]: readiness.append(f"Fix {counts['delivery_failures']} failed announcement(s)")
        embed.add_field(name="Operational Readiness",
                        value="✅ Ready" if not readiness else "\n".join(f"• {x}" for x in readiness), inline=False)
        embed.set_footer(text=f"Updated {utc_now()}")
        return embed

    @commissioner.command(name="dashboard", description="Show or publish the interactive event dashboard.")
    async def dashboard(self, interaction: discord.Interaction, tournament_id: int, publish: bool = False):
        if not await require_commissioner(interaction):
            return
        view = CommissionerView(self, tournament_id)
        await interaction.response.send_message(
            embed=await self.build_dashboard(tournament_id), view=view, ephemeral=not publish)
        if publish:
            message = await interaction.original_response()
            await self.bot.db.execute(
                """INSERT INTO dashboard_panels(guild_id,channel_id,message_id,tournament_id,updated_at)
                   VALUES(?,?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id,
                   message_id=excluded.message_id,tournament_id=excluded.tournament_id,updated_at=excluded.updated_at""",
                (interaction.guild_id, interaction.channel_id, message.id, tournament_id, utc_now()))
            self.bot.add_view(view, message_id=message.id)

    @commissioner.command(name="backup", description="Create and verify a database backup.")
    async def backup(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        destination = await self.bot.db.backup(reason="commissioner")
        await interaction.followup.send(f"✅ Backup created: `{destination}`", ephemeral=True)

    @commissioner.command(
        name="health",
        description="Check database, evidence, deliveries, modules and support permissions.",
    )
    async def health(
        self,
        interaction: discord.Interaction,
        tournament_id: int | None = None,
    ):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed, _ = await self.build_health_report(
            interaction.guild,
            tournament_id,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @commissioner.command(
        name="release-gate",
        description="Back up the database and run the production health gate.",
    )
    async def release_gate(
        self,
        interaction: discord.Interaction,
        tournament_id: int | None = None,
    ):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        backup = await self.bot.db.backup(reason="release-gate")
        embed, healthy = await self.build_health_report(
            interaction.guild,
            tournament_id,
        )
        embed.add_field(name="Verified backup", value=f"`{backup}`", inline=False)
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "commissioner.release_gate",
            f"passed={int(healthy)};tournament={tournament_id or 0}",
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @commissioner.command(
        name="recover-evidence",
        description="Recover approved evidence deleted before its private archive copy.",
    )
    async def recover_evidence(
        self,
        interaction: discord.Interaction,
        evidence_id: int | None = None,
    ):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        backup = await self.bot.db.backup(reason="recover-evidence")
        params: tuple = ()
        suffix = ""
        if evidence_id is not None:
            suffix = " AND id=?"
            params = (evidence_id,)
        rows = await self.bot.db.fetchall(
            """SELECT * FROM competition_evidence
               WHERE state IN ('APPROVED','APPLIED')
                 AND archive_message_id IS NULL"""
            + suffix
            + " ORDER BY id",
            params,
        )
        if not rows:
            await interaction.followup.send(
                f"✅ No approved evidence needs recovery.\nBackup: `{backup}`",
                ephemeral=True,
            )
            return
        archive = await self._match_archive_channel(interaction.guild_id)
        if not isinstance(archive, discord.abc.Messageable):
            await interaction.followup.send(
                "❌ The configured private Evidence Archive is unavailable. No database "
                f"records were changed.\nBackup: `{backup}`",
                ephemeral=True,
            )
            return

        recovered: list[int] = []
        failed: list[str] = []
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for row in rows:
                payload: bytes | None = None
                filename = row["original_filename"] or f"evidence-{row['id']}.png"
                content_type = ""
                source = self.bot.get_channel(int(row["source_channel_id"]))
                if source is None:
                    try:
                        source = await self.bot.fetch_channel(
                            int(row["source_channel_id"])
                        )
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        source = None
                if source is not None and hasattr(source, "fetch_message"):
                    try:
                        message = await source.fetch_message(
                            int(row["source_message_id"])
                        )
                        attachment = next(
                            (
                                item for item in message.attachments
                                if row["source_attachment_id"] is None
                                or item.id == int(row["source_attachment_id"])
                            ),
                            None,
                        )
                        if attachment is not None:
                            payload = await attachment.read(use_cached=True)
                            filename = attachment.filename or filename
                            content_type = attachment.content_type or ""
                    except (
                        discord.NotFound,
                        discord.Forbidden,
                        discord.HTTPException,
                    ):
                        pass
                if payload is None:
                    try:
                        async with session.get(row["attachment_url"]) as response:
                            if response.status == 200:
                                payload = await response.read()
                                content_type = response.headers.get(
                                    "Content-Type", ""
                                )
                    except (aiohttp.ClientError, TimeoutError):
                        payload = None
                if (
                    not payload
                    or len(payload) > MAX_RECOVERY_BYTES
                    or (
                        content_type
                        and not content_type.casefold().startswith("image/")
                    )
                ):
                    failed.append(
                        f"Evidence #{row['id']} (Match {row['match_id']}) — "
                        "attachment is no longer downloadable"
                    )
                    continue
                embed = discord.Embed(
                    title=(
                        f"📁 Match {row['match_id']} — Recovered Evidence"
                        if row["match_id"]
                        else f"📁 Evidence #{row['id']} — Recovered"
                    ),
                    description=(
                        f"Evidence record: **#{row['id']}**\n"
                        f"Stat batch: **{row['stat_batch_id'] or 'N/A'}**\n"
                        "The original results-channel message was deleted before "
                        "archival. This verified copy was recovered from the saved "
                        "Discord attachment."
                    ),
                    color=discord.Color.green(),
                )
                embed.set_footer(text="Globo Sports • Permanent staff evidence archive")
                try:
                    archived = await archive.send(
                        embed=embed,
                        file=discord.File(BytesIO(payload), filename=filename),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    failed.append(
                        f"Evidence #{row['id']} (Match {row['match_id']}) — "
                        "Discord archive upload failed"
                    )
                    continue
                if not archived.attachments:
                    failed.append(
                        f"Evidence #{row['id']} (Match {row['match_id']}) — "
                        "archive verification failed"
                    )
                    continue
                permanent_url = archived.attachments[0].url
                now = utc_now()
                await self.bot.db.execute(
                    """UPDATE competition_evidence
                       SET state='ARCHIVED',archive_channel_id=?,
                           archive_message_id=?,archived_at=?,updated_at=?,
                           attachment_url=?,quarantine_reasons='[]'
                       WHERE id=? AND archive_message_id IS NULL""",
                    (
                        archive.id,
                        archived.id,
                        now,
                        now,
                        permanent_url,
                        row["id"],
                    ),
                )
                if row["stat_batch_id"]:
                    batch = await self.bot.db.fetchone(
                        "SELECT image_urls FROM stat_scan_batches WHERE id=?",
                        (row["stat_batch_id"],),
                    )
                    if batch:
                        urls = json.loads(batch["image_urls"] or "[]")
                        old_base = row["attachment_url"].split("?", 1)[0]
                        urls = [
                            permanent_url
                            if value.split("?", 1)[0] == old_base
                            else value
                            for value in urls
                        ]
                        await self.bot.db.execute(
                            "UPDATE stat_scan_batches SET image_urls=? WHERE id=?",
                            (json.dumps(urls), row["stat_batch_id"]),
                        )
                await self.bot.db.execute(
                    """UPDATE processed_match_images SET attachment_url=?
                       WHERE guild_id=? AND message_id=?
                         AND attachment_url LIKE ?""",
                    (
                        permanent_url,
                        row["guild_id"],
                        row["source_message_id"],
                        row["attachment_url"].split("?", 1)[0] + "%",
                    ),
                )
                await self.bot.db.execute(
                    """INSERT OR REPLACE INTO evidence_archives(
                       source_message_id,guild_id,source_channel_id,
                       archive_channel_id,archive_message_id,match_id,archived_at)
                       VALUES(?,?,?,?,?,?,?)""",
                    (
                        row["source_message_id"],
                        row["guild_id"],
                        row["source_channel_id"],
                        archive.id,
                        archived.id,
                        row["match_id"],
                        now,
                    ),
                )
                recovered.append(int(row["id"]))
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "commissioner.recover_evidence",
            f"recovered={recovered};failed={len(failed)}",
        )
        lines = [
            f"✅ Recovered and privately archived: **{len(recovered)}**",
            f"Evidence IDs: **{', '.join(map(str, recovered)) or 'none'}**",
        ]
        if failed:
            lines += [
                "",
                "⚠️ Still requires a fresh upload:",
                *failed,
            ]
        lines += ["", f"Verified pre-operation backup: `{backup}`"]
        await interaction.followup.send("\n".join(lines)[:1900], ephemeral=True)

    @commissioner.command(
        name="tidy-results",
        description="Preview or apply the safe next-event Results channel reset.",
    )
    async def tidy_results(
        self,
        interaction: discord.Interaction,
        confirm: bool = False,
    ):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await self.prepare_results_channel(
                interaction.guild_id,
                actor_id=interaction.user.id,
                apply=confirm,
            )
        except RuntimeError as exc:
            await interaction.followup.send(
                f"❌ {exc}", ephemeral=True
            )
            return
        if result["blocked"]:
            await interaction.followup.send(
                "🛑 Results reset blocked because an event is still active. "
                "This protects live submissions and workflow messages.",
                ephemeral=True,
            )
            return
        if not confirm:
            await interaction.followup.send(
                "🧹 **Next-event Results reset preview**\n"
                f"• Old bot workflow messages: **{result['bot_logs']}**\n"
                f"• Source posts already verified in archive: "
                f"**{result['archived_sources']}**\n"
                f"• Protected/pending messages preserved: **{result['preserved']}**\n\n"
                "Run again with `confirm: True` to apply and publish the pinned "
                "automatic-upload guide.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            "✅ **Submit Results is ready for the next event.**\n"
            f"• Removed old bot workflow messages: **{result['bot_logs']}**\n"
            f"• Removed safely archived source posts: "
            f"**{result['archived_sources']}**\n"
            f"• Protected unresolved/pinned content: **{result['preserved']}**\n"
            f"• New pinned intake guide: <#{MATCH_RESULTS_CHANNEL_ID}>",
            ephemeral=True,
        )

    @commissioner.command(
        name="evidence-override",
        description="Certify a series result while leaving a missing game's stats blank.",
    )
    async def evidence_override(
        self,
        interaction: discord.Interaction,
        match_id: int,
        missing_game_number: app_commands.Range[int, 1, 3],
        known_winner_team_id: int,
        reason: str,
        evidence_basis: str,
        confirmation: str,
    ):
        if not await require_commissioner(interaction):
            return
        required = f"OVERRIDE MATCH {match_id}"
        if confirmation.strip().upper() != required:
            await interaction.response.send_message(
                f"Confirmation must be exactly `{required}`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        backup = await self.bot.db.backup(reason=f"evidence_override_m{match_id}")
        try:
            exception_id = await self.bot.db.grant_series_result_exception(
                guild_id=interaction.guild_id,
                match_id=match_id,
                missing_game_number=missing_game_number,
                known_winner_team_id=known_winner_team_id,
                reason=reason,
                evidence_basis=evidence_basis,
                approved_by=interaction.user.id,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"Override blocked: {exc}\nBackup preserved: `{backup}`",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title=f"Match {match_id} — Series Result Certified",
            description=(
                f"Known winning team ID: `{known_winner_team_id}`\n"
                f"Missing evidence: Game {missing_game_number}\n\n"
                "The approved Best-of-3 result counts toward team standings. "
                "No score, goals, assists, interceptions, saves, MVPs, goal "
                "difference, or goals-scored values were invented for the "
                "missing game."
            ),
            color=discord.Color.orange(),
        )
        embed.add_field(name="Reason", value=reason[:1000], inline=False)
        embed.add_field(
            name="Status",
            value=(
                "Series result: **Official**\n"
                "Missing-game statistics: **Incomplete**\n"
                "Player performance order: **Provisional**"
            ),
            inline=False,
        )
        embed.set_footer(
            text=f"Evidence exception #{exception_id} • Reversible • Fully audited"
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @commissioner.command(
        name="revoke-evidence-override",
        description="Revoke a series-only missing-evidence ruling.",
    )
    async def revoke_evidence_override(
        self,
        interaction: discord.Interaction,
        exception_id: int,
        reason: str,
    ):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        backup = await self.bot.db.backup(reason=f"revoke_evidence_{exception_id}")
        try:
            await self.bot.db.revoke_series_result_exception(
                guild_id=interaction.guild_id,
                exception_id=exception_id,
                revoked_by=interaction.user.id,
                reason=reason,
            )
        except ValueError as exc:
            await interaction.followup.send(
                f"Revocation blocked: {exc}\nBackup preserved: `{backup}`",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Evidence exception `{exception_id}` revoked. The original audit "
            "record and backup remain preserved.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(CommissionerCog(bot))
