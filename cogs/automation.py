from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import logging
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from database import utc_now
from server_architecture import GLOBO_GUILD_ID, channel_id


STAFF_FEED_CHANNEL_ID = channel_id("staff_feed")
MATCH_RESULTS_CHANNEL_ID = channel_id("submit_results")
LIVE_MATCH_CHECKLIST_CHANNEL_ID = channel_id("live_match_center")
COMMISSIONER_REVIEW_CHANNEL_ID = channel_id("commissioner_review")
CAPTAIN_ROLE_REMOVAL_AT = datetime(
    2026, 7, 25, 1, 0, tzinfo=ZoneInfo("America/New_York")
)
CAPTAIN_ROLE_REMOVAL_KEY = "captain_role_removed_2026_07_25"


def evaluate_workflow_gates(
    *,
    result_approved: bool,
    stats_approved: bool,
    pending_stats: int,
    received_evidence: int,
    required_evidence: int,
    unresolved_players: int,
    event_finalized: bool,
) -> tuple[str, str, str]:
    """Derive a series state from independent, explicit integrity gates."""
    if received_evidence < required_evidence:
        return (
            "missing_evidence",
            "provisional",
            (
                f"{received_evidence}/{required_evidence} required game sheets "
                "received; official publication is blocked."
            ),
        )
    if unresolved_players:
        return (
            "identity_review",
            "provisional",
            (
                f"{unresolved_players} extracted player row(s) require "
                "identity review."
            ),
        )
    if result_approved and stats_approved:
        if event_finalized:
            return "published", "official", "Event finalized and published."
        return (
            "approved",
            "evidence_complete",
            "Series result and player statistics are approved.",
        )
    if pending_stats:
        return (
            "extraction_review",
            "provisional",
            f"{pending_stats} extracted stat package(s) await approval.",
        )
    if result_approved or stats_approved:
        return (
            "ready_for_approval",
            "provisional",
            "Evidence is linked and ready for the remaining staff approval.",
        )
    return (
        "evidence_received",
        "provisional",
        (
            f"{received_evidence}/{required_evidence} required game sheets "
            "received."
        ),
    )


class AutomationCog(commands.Cog):
    """Restart-safe automation for actions that follow staff-approved results."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.lifecycle_monitor.start()

    def cog_unload(self) -> None:
        self.lifecycle_monitor.cancel()

    async def expire_replacement_offers(self) -> None:
        rows = await self.bot.db.fetchall(
            "SELECT id FROM replacement_offers "
            "WHERE status='pending' AND expires_at<=?",
            (utc_now(),),
        )
        replacement = self.bot.get_cog("ReplacementCog")
        if not replacement:
            return
        for row in rows:
            await replacement._release_offer(row["id"], "expired")

    async def remove_expired_captain_assignments(self) -> None:
        """Remove Captain from members once, while preserving the Discord role."""
        if datetime.now(ZoneInfo("America/New_York")) < CAPTAIN_ROLE_REMOVAL_AT:
            return
        if await self.bot.db.get_setting(
            GLOBO_GUILD_ID, CAPTAIN_ROLE_REMOVAL_KEY
        ) == "completed":
            return
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return
        configured = await self.bot.db.get_setting(
            GLOBO_GUILD_ID, "captain_role_id"
        )
        role = guild.get_role(int(configured)) if configured else None
        if role is None:
            role = discord.utils.get(guild.roles, name="Captain")
        if role is None:
            logging.error("Scheduled Captain cleanup could not find the role.")
            return

        removed = 0
        failed = 0
        for member in tuple(role.members):
            try:
                await member.remove_roles(
                    role,
                    reason="Scheduled end of tournament captain assignment",
                )
                removed += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1
                logging.exception(
                    "Could not remove Captain role from member %s", member.id
                )
        if failed:
            return

        await self.bot.db.set_setting(
            GLOBO_GUILD_ID, CAPTAIN_ROLE_REMOVAL_KEY, "completed"
        )
        actor_id = self.bot.user.id if self.bot.user else 0
        await self.bot.db.audit(
            GLOBO_GUILD_ID,
            actor_id,
            "automation.captain_roles_removed",
            f"removed={removed}; role_id={role.id}",
        )
        channel = self.bot.get_channel(STAFF_FEED_CHANNEL_ID)
        if channel:
            await channel.send(
                embed=discord.Embed(
                    title="⭐ Captain Assignments Closed",
                    description=(
                        f"Removed the {role.mention} role from **{removed}** "
                        "player(s).\n\nThe role itself was preserved."
                    ),
                    color=discord.Color.gold(),
                    timestamp=datetime.now(ZoneInfo("America/New_York")),
                )
            )

    async def tournament_ready(self, tournament_id: int) -> tuple[bool, str]:
        match_counts = await self.bot.db.fetchone(
            """SELECT COUNT(*) total,
                      SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) completed
               FROM matches WHERE tournament_id=?""",
            (tournament_id,),
        )
        total = match_counts["total"] or 0
        completed = match_counts["completed"] or 0
        if total == 0 or completed != total:
            return False, f"Matches approved: {completed}/{total}"
        pending = (
            await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM scoreboard_submissions s
                   JOIN matches m ON m.id=s.match_id
                   WHERE m.tournament_id=? AND s.status='pending'""",
                (tournament_id,),
            )
        )["total"]
        disputes = (
            await self.bot.db.fetchone(
                "SELECT COUNT(*) total FROM match_disputes "
                "WHERE tournament_id=? AND status='open'",
                (tournament_id,),
            )
        )["total"]
        pending_stats = (
            await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM stat_scan_batches b
                   JOIN matches m ON m.id=b.match_id
                   WHERE m.tournament_id=? AND b.status='pending'""",
                (tournament_id,),
            )
        )["total"]
        missing_stats = (
            await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM matches m
                   WHERE m.tournament_id=? AND m.status='completed'
                   AND NOT EXISTS (
                       SELECT 1 FROM stat_scan_batches b
                       WHERE b.match_id=m.id AND b.status='approved'
                   )""",
                (tournament_id,),
            )
        )["total"]
        incomplete_evidence = (
            await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM match_workflow
                   WHERE tournament_id=?
                     AND public_state NOT IN (
                         'evidence_complete','official','archived'
                     )""",
                (tournament_id,),
            )
        )["total"]
        if (
            pending
            or disputes
            or pending_stats
            or missing_stats
            or incomplete_evidence
        ):
            return False, (
                f"Result reviews: {pending}; stat reviews: {pending_stats}; "
                f"missing approved stat sets: {missing_stats}; "
                f"incomplete evidence packages: {incomplete_evidence}; "
                f"disputes: {disputes}"
            )
        return True, "All match results are staff approved."

    async def sync_match_workflow(self, event, row) -> dict[str, object]:
        """Persist one authoritative, auditable workflow state for a series."""
        result_done = (
            row["status"] == "completed"
            and (row["approved_results"] or 0) > 0
        )
        approved_stats = row["approved_stats"] or 0
        pending_stats = row["pending_stats"] or 0
        stats_done = approved_stats > 0 and pending_stats == 0
        received = row["evidence_images"] or 0
        unresolved = row["unresolved_players"] or 0
        linked = row["linked_players"] or 0
        required = (
            (row["team1_score"] or 0) + (row["team2_score"] or 0)
            if result_done
            else min(2, row["best_of"] or 3)
        )
        finalized = await self.bot.db.fetchone(
            """SELECT 1 FROM automation_state
               WHERE tournament_id=? AND action='event_finalized'""",
            (event["id"],),
        )

        state, public_state, reason = evaluate_workflow_gates(
            result_approved=result_done,
            stats_approved=stats_done,
            pending_stats=pending_stats,
            received_evidence=received,
            required_evidence=required,
            unresolved_players=unresolved,
            event_finalized=bool(finalized),
        )

        previous = await self.bot.db.fetchone(
            "SELECT state,public_state FROM match_workflow WHERE match_id=?",
            (row["id"],),
        )
        actor_id = self.bot.user.id if self.bot.user else 0
        await self.bot.db.execute(
            """INSERT INTO match_workflow(
                   match_id,guild_id,tournament_id,state,public_state,
                   required_game_sheets,received_game_sheets,expected_players,
                   linked_players,series_result_status,player_stats_status,
                   state_reason,updated_by,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(match_id) DO UPDATE SET
                   state=excluded.state,
                   public_state=excluded.public_state,
                   required_game_sheets=excluded.required_game_sheets,
                   received_game_sheets=excluded.received_game_sheets,
                   linked_players=excluded.linked_players,
                   series_result_status=excluded.series_result_status,
                   player_stats_status=excluded.player_stats_status,
                   state_reason=excluded.state_reason,
                   updated_by=excluded.updated_by,
                   revision=CASE
                       WHEN match_workflow.state<>excluded.state
                         OR match_workflow.public_state<>excluded.public_state
                       THEN match_workflow.revision+1
                       ELSE match_workflow.revision
                   END,
                   updated_at=excluded.updated_at,
                   published_at=CASE
                       WHEN excluded.public_state='official'
                       THEN COALESCE(match_workflow.published_at,excluded.updated_at)
                       ELSE match_workflow.published_at
                   END""",
            (
                row["id"], event["guild_id"], event["id"], state, public_state,
                required, received, 10, linked,
                "approved" if result_done else "pending",
                "approved" if stats_done else "pending",
                reason, actor_id, utc_now(),
            ),
        )
        if (
            previous is None
            or previous["state"] != state
            or previous["public_state"] != public_state
        ):
            await self.bot.db.execute(
                """INSERT INTO match_workflow_transitions(
                       match_id,from_state,to_state,public_state,
                       actor_id,reason,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (
                    row["id"], previous["state"] if previous else None,
                    state, public_state, actor_id, reason, utc_now(),
                ),
            )
        return {
            "state": state,
            "public_state": public_state,
            "required": required,
            "received": received,
            "linked": linked,
            "unresolved": unresolved,
            "reason": reason,
        }

    async def sync_event_participants(self, event) -> None:
        """Classify every participant without changing published rankings."""
        actor_id = self.bot.user.id if self.bot.user else 0
        rows = await self.bot.db.fetchall(
            """SELECT r.user_id,r.team_id,r.is_sub,
                      CASE WHEN p.user_id IS NULL THEN 0 ELSE 1 END has_stats,
                      CASE WHEN pr.user_id IS NULL THEN 0 ELSE 1 END has_rank,
                      CASE WHEN ro.claimed_by IS NULL THEN 0 ELSE 1 END replacement
               FROM roster_members r
               LEFT JOIN player_event_stats p
                 ON p.tournament_id=r.tournament_id AND p.user_id=r.user_id
               LEFT JOIN placement_rankings pr
                 ON pr.tournament_id=r.tournament_id
                AND pr.user_id=r.user_id AND pr.rank_number IS NOT NULL
               LEFT JOIN roster_openings ro
                 ON ro.tournament_id=r.tournament_id
                AND ro.claimed_by=r.user_id
               WHERE r.tournament_id=? AND r.user_id IS NOT NULL
               GROUP BY r.user_id,r.team_id,r.is_sub""",
            (event["id"],),
        )
        for row in rows:
            if row["replacement"]:
                classification = "permanent_replacement"
            elif row["is_sub"] and row["has_stats"]:
                classification = "temporary_fill_in"
            elif row["is_sub"]:
                classification = "unused_substitute"
            else:
                classification = "roster_starter"
            await self.bot.db.execute(
                """INSERT INTO event_participants(
                       tournament_id,user_id,team_id,participation_class,
                       ranking_eligible,award_eligible,source,updated_by,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                       team_id=excluded.team_id,
                       participation_class=excluded.participation_class,
                       ranking_eligible=excluded.ranking_eligible,
                       award_eligible=excluded.award_eligible,
                       source=excluded.source,
                       updated_by=excluded.updated_by,
                       updated_at=excluded.updated_at""",
                (
                    event["id"], row["user_id"], row["team_id"], classification,
                    int(bool(row["has_rank"])), int(bool(row["has_stats"])),
                    "automatic_existing_event", actor_id, utc_now(),
                ),
            )

    async def refresh_approval_checklist(self, event) -> None:
        """Maintain one public board and one actionable commissioner checklist."""
        rows = await self.bot.db.fetchall(
            """SELECT m.id,m.team1_score,m.team2_score,m.status,m.best_of,
                      a.name team1_name,b.name team2_name,
                      SUM(CASE WHEN s.status='approved' THEN 1 ELSE 0 END)
                          approved_results,
                      SUM(CASE WHEN s.status='pending' THEN 1 ELSE 0 END)
                          pending_results,
                      (SELECT COUNT(*) FROM stat_scan_batches sb
                       WHERE sb.match_id=m.id AND sb.status='approved')
                          approved_stats,
                      (SELECT COUNT(*) FROM stat_scan_batches sb
                       WHERE sb.match_id=m.id AND sb.status='pending')
                          pending_stats,
                      (SELECT COUNT(*) FROM stat_scan_batches sb
                       WHERE sb.match_id=m.id AND sb.status='rejected')
                          rejected_stats,
                      (SELECT COALESCE(SUM(json_array_length(sb.image_urls)),0)
                       FROM stat_scan_batches sb
                       WHERE sb.match_id=m.id AND sb.status!='rejected')
                          evidence_images,
                      (SELECT COUNT(DISTINCT sr.user_id)
                       FROM stat_scan_rows sr
                       JOIN stat_scan_batches sb ON sb.id=sr.batch_id
                       WHERE sb.match_id=m.id AND sb.status!='rejected'
                         AND sr.user_id IS NOT NULL)
                          linked_players,
                      (SELECT COUNT(*)
                       FROM stat_scan_rows sr
                       JOIN stat_scan_batches sb ON sb.id=sr.batch_id
                       WHERE sb.match_id=m.id AND sb.status!='rejected'
                         AND sr.user_id IS NULL)
                          unresolved_players,
                      (SELECT COUNT(*) FROM evidence_archives ea
                       WHERE ea.match_id=m.id)
                          archived_evidence
               FROM matches m
               JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id
               LEFT JOIN scoreboard_submissions s ON s.match_id=m.id
               WHERE m.tournament_id=?
               GROUP BY m.id
               ORDER BY m.id""",
            (event["id"],),
        )
        if not rows:
            return
        await self.sync_event_participants(event)
        workflows = {
            row["id"]: await self.sync_match_workflow(event, row)
            for row in rows
        }

        checklist: list[str] = []
        completed = 0
        for row in rows:
            result_done = (
                row["status"] == "completed"
                and (row["approved_results"] or 0) > 0
            )
            approved_stats = row["approved_stats"] or 0
            pending_stats = row["pending_stats"] or 0
            stats_done = approved_stats > 0 and pending_stats == 0
            workflow = workflows[row["id"]]
            label = (
                f"**Match {row['id']}** · {row['team1_name']} vs "
                f"{row['team2_name']}"
            )
            if result_done and stats_done:
                completed += 1
                winner = (
                    row["team1_name"]
                    if row["team1_score"] > row["team2_score"]
                    else row["team2_name"]
                )
                checklist.append(
                    f"🟢 {label} · **Best-of-{row['best_of']} Series Result:** "
                    f"🏆 **{winner} won "
                    f"{row['team1_score']}–{row['team2_score']}**"
                )
                continue

            has_progress = result_done or approved_stats > 0
            overall_icon = "🟨" if has_progress else "⬜"
            if result_done:
                winner = (
                    row["team1_name"]
                    if row["team1_score"] > row["team2_score"]
                    else row["team2_name"]
                )
                result_text = (
                    f"✅ {winner} won "
                    f"{row['team1_score']}–{row['team2_score']}"
                )
            else:
                result_text = "⬜"
            stats_text = (
                "✅"
                if stats_done
                else f"⏳ {approved_stats}/{approved_stats + pending_stats}"
                if pending_stats
                else "⬜"
            )
            checklist.append(
                f"{overall_icon} {label}\n"
                f"└ **Series Result:** {result_text} · "
                f"**Player Stats:** {stats_text} · "
                f"**Game Sheets:** {workflow['received']}/{workflow['required']}"
            )

        total = len(rows)
        blocks = round((completed / total) * 10)
        progress = "🟩" * blocks + "⬛" * (10 - blocks)
        embed = discord.Embed(
            title=f"🏁 {event['name']} — Live Completion Checklist",
            description=(
                f"{progress} **{completed}/{total} matches finalized**\n\n"
                + "\n".join(checklist)
            ),
            color=(
                discord.Color.green()
                if completed == total
                else discord.Color.orange()
            ),
            timestamp=datetime.now(ZoneInfo("America/New_York")),
        )
        embed.set_footer(
            text=(
                "🟡 Provisional • 🔵 Evidence Complete • 🟢 Official • "
                "Updates automatically after staff approval"
            )
        )

        guild_id = event["guild_id"]
        commissioner_lines: list[str] = []
        for row in rows:
            result_done = (
                row["status"] == "completed"
                and (row["approved_results"] or 0) > 0
            )
            approved_stats = row["approved_stats"] or 0
            pending_stats = row["pending_stats"] or 0
            stats_done = approved_stats > 0 and pending_stats == 0
            workflow = workflows[row["id"]]
            if result_done and stats_done:
                winner = (
                    row["team1_name"]
                    if row["team1_score"] > row["team2_score"]
                    else row["team2_name"]
                )
                status_label = (
                    "🟢 OFFICIAL"
                    if workflow["public_state"] == "official"
                    else "🔵 EVIDENCE COMPLETE"
                )
                commissioner_lines.append(
                    f"{status_label} · **Match {row['id']}** — "
                    f"{row['team1_name']} vs {row['team2_name']}\n"
                    f"└ **Best-of-{row['best_of']} Series Result:** "
                    f"🏆 {winner} won {row['team1_score']}–{row['team2_score']} · "
                    f"🖼️ {workflow['received']}/{workflow['required']} sheets · "
                    f"🔗 {workflow['linked']} players linked"
                )
                continue

            if result_done:
                winner = (
                    row["team1_name"]
                    if row["team1_score"] > row["team2_score"]
                    else row["team2_name"]
                )
                result_value = (
                    f"✅ {winner} won "
                    f"{row['team1_score']}–{row['team2_score']}"
                )
            else:
                result_value = "❌ Missing"
            result_message = await self.bot.db.get_setting(
                guild_id, f"result_review_ticket_message_{row['id']}"
            )
            if not result_done and result_message:
                result_value = (
                    f"🟨 [Approve result](https://discord.com/channels/"
                    f"{guild_id}/{COMMISSIONER_REVIEW_CHANNEL_ID}/"
                    f"{result_message})"
                )

            batches = await self.bot.db.fetchall(
                """SELECT id FROM stat_scan_batches
                   WHERE match_id=? AND status='pending' ORDER BY id""",
                (row["id"],),
            )
            stat_links: list[str] = []
            for batch in batches:
                message_id = await self.bot.db.get_setting(
                    guild_id, f"stat_review_ticket_message_{batch['id']}"
                )
                if message_id:
                    stat_links.append(
                        f"[B{batch['id']}](https://discord.com/channels/"
                        f"{guild_id}/{COMMISSIONER_REVIEW_CHANNEL_ID}/"
                        f"{message_id})"
                    )
                else:
                    stat_links.append(f"B{batch['id']}")
            if stats_done:
                stats_value = "✅ Approved"
            elif stat_links:
                stats_value = "🟨 Approve " + " ".join(stat_links)
            else:
                stats_value = "❌ Missing screenshots"
            commissioner_lines.append(
                f"🟡 **Match {row['id']}** — {row['team1_name']} vs "
                f"{row['team2_name']}\n"
                f"└ **Series Result:** {result_value} · "
                f"**Player Stats:** {stats_value}\n"
                f"└ 🖼️ **Game Sheets:** {workflow['received']}/"
                f"{workflow['required']} · 🔗 **Players Linked:** "
                f"{workflow['linked']} · **Next:** {workflow['reason']}"
            )

        commissioner_embeds: list[discord.Embed] = []
        for page, page_lines in enumerate(
            (commissioner_lines[:8], commissioner_lines[8:]), 1
        ):
            commissioner_embed = discord.Embed(
                title=(
                    f"🎛️ AUTHORITATIVE COMMISSIONER FINISH BOARD — Page {page}/2"
                ),
                description=(
                    (
                        "**One board controls the event.** Work in schedule order; "
                        "automation handles calculations, archives, and public "
                        "refreshes after approval.\n\n"
                        "🟡 **Provisional** · 🔵 **Evidence Complete** · "
                        "🟢 **Official**\n\n"
                    )
                    if page == 1
                    else ""
                )
                + "\n\n".join(page_lines),
                color=(
                    discord.Color.green()
                    if completed == total
                    else discord.Color.blurple()
                ),
                timestamp=datetime.now(ZoneInfo("America/New_York")),
            )
            commissioner_embed.set_footer(
                text=(
                    "Best-of series results are separate from individual game scores • "
                    "Unique evidence only • Fully auditable"
                )
            )
            commissioner_embeds.append(commissioner_embed)
        commissioner_channel = self.bot.get_channel(COMMISSIONER_REVIEW_CHANNEL_ID)
        if commissioner_channel:
            commissioner_key = (
                f"commissioner_checklist_message_id_{event['id']}"
            )
            commissioner_hash_key = (
                f"commissioner_checklist_hash_{event['id']}"
            )
            commissioner_digest = hashlib.sha256(
                "\n".join(commissioner_lines).encode()
            ).hexdigest()
            commissioner_id = await self.bot.db.get_setting(
                guild_id, commissioner_key
            )
            commissioner_message = None
            if commissioner_id:
                try:
                    commissioner_message = await commissioner_channel.fetch_message(
                        int(commissioner_id)
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    commissioner_message = None
            if commissioner_message is None:
                commissioner_message = await commissioner_channel.send(
                    embeds=commissioner_embeds
                )
                try:
                    await commissioner_message.pin(
                        reason="Permanent commissioner tournament checklist"
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass
                await self.bot.db.set_setting(
                    guild_id, commissioner_key, str(commissioner_message.id)
                )
            elif (
                await self.bot.db.get_setting(
                    guild_id, commissioner_hash_key
                )
                != commissioner_digest
            ):
                await commissioner_message.edit(embeds=commissioner_embeds)
            await self.bot.db.set_setting(
                guild_id, commissioner_hash_key, commissioner_digest
            )

        configured = await self.bot.db.get_setting(
            guild_id, "approval_checklist_channel_id"
        )
        channel = self.bot.get_channel(
            int(configured) if configured else LIVE_MATCH_CHECKLIST_CHANNEL_ID
        )
        if channel is None:
            return
        digest = hashlib.sha256(
            repr(
                [
                    (r["id"], r["status"], r["team1_score"], r["team2_score"],
                     r["approved_results"], r["pending_results"],
                     r["approved_stats"], r["pending_stats"], r["rejected_stats"],
                     workflows[r["id"]]["state"],
                     workflows[r["id"]]["public_state"],
                     workflows[r["id"]]["received"],
                     workflows[r["id"]]["required"])
                    for r in rows
                ]
            ).encode()
        ).hexdigest()
        hash_key = f"approval_checklist_hash_{event['id']}"
        if await self.bot.db.get_setting(guild_id, hash_key) == digest:
            return
        message_key = f"approval_checklist_message_id_{event['id']}"
        message_id = await self.bot.db.get_setting(guild_id, message_key)
        message = None
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        if message is None:
            message = await channel.send(embed=embed)
            try:
                await message.pin(reason="Permanent tournament approval checklist")
            except (discord.Forbidden, discord.HTTPException):
                pass
            await self.bot.db.set_setting(guild_id, message_key, str(message.id))
        else:
            await message.edit(embed=embed)
        await self.bot.db.set_setting(guild_id, hash_key, digest)

    async def refresh_tournament_checklist(self, tournament_id: int) -> None:
        event = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?", (tournament_id,)
        )
        if event:
            await self.refresh_approval_checklist(event)

    async def request_missing_screenshots(self, event) -> None:
        if not await self.bot.db.get_setting(
            event["guild_id"], "screenshot_backfill_complete"
        ):
            return
        timing = await self.bot.db.fetchone(
            "SELECT start_at FROM event_settings WHERE tournament_id=?",
            (event["id"],),
        )
        if not timing or not timing["start_at"]:
            return
        try:
            start_at = datetime.fromisoformat(timing["start_at"])
            now = datetime.now(start_at.tzinfo) if start_at.tzinfo else datetime.now()
        except (TypeError, ValueError):
            return
        if now < start_at + timedelta(hours=2):
            return
        rows = await self.bot.db.fetchall(
            """SELECT m.id,a.name team1_name,b.name team2_name,
                      a.captain_id captain1,b.captain_id captain2
               FROM matches m
               JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id
               WHERE m.tournament_id=? AND m.status!='completed'
               AND NOT EXISTS (
                   SELECT 1 FROM scoreboard_submissions s
                   WHERE s.match_id=m.id AND s.status IN ('pending','approved')
               ) ORDER BY m.id""",
            (event["id"],),
        )
        channel = self.bot.get_channel(MATCH_RESULTS_CHANNEL_ID)
        if not channel:
            return
        for row in rows:
            action = f"missing_screenshot_requested_match_{row['id']}"
            if await self.bot.db.fetchone(
                "SELECT 1 FROM automation_state WHERE tournament_id=? AND action=?",
                (event["id"], action),
            ):
                continue
            mentions = " ".join(
                f"<@{user_id}>" for user_id in (
                    row["captain1"], row["captain2"]
                ) if user_id
            )
            embed = discord.Embed(
                title=f"📸 Missing Screenshot — Match {row['id']}",
                description=(
                    f"{mentions}\n**{row['team1_name']} vs {row['team2_name']}**\n\n"
                    "Upload the screenshots directly here. No command or form is "
                    "required; the bot will process them automatically."
                ),
                color=discord.Color.orange(),
            )
            await channel.send(embed=embed)
            await self.bot.db.execute(
                """INSERT OR IGNORE INTO automation_state(
                   tournament_id,action,executed_at) VALUES(?,?,?)""",
                (event["id"], action, utc_now()),
            )

    async def award_podium(self, guild: discord.Guild, event, actor_id: int) -> list[str]:
        trophy = self.bot.get_cog("TrophyCog")
        if not trophy:
            raise RuntimeError("TrophyCog is unavailable")
        standings, _ = await trophy.podium_standings(event["id"])
        podium = (
            ("🏆", "Top 25 Champions", discord.Color.gold()),
            ("🥈", "Runner-Up", discord.Color.light_grey()),
            ("🥉", "Third Place", discord.Color.from_rgb(205, 127, 50)),
        )
        summary: list[str] = []
        for place, (emoji, title, color) in enumerate(podium, 1):
            team = standings[place - 1]["team"]
            role_name = f"{emoji} {event['name']} • {title}"[:100]
            role = discord.utils.get(guild.roles, name=role_name)
            if role is None:
                role = await guild.create_role(
                    name=role_name,
                    color=color,
                    mentionable=True,
                    reason=f"Automatic Globo podium for event {event['id']}",
                )
            players = await self.bot.db.fetchall(
                "SELECT user_id FROM roster_members "
                "WHERE tournament_id=? AND team_id=? AND user_id IS NOT NULL",
                (event["id"], team["id"]),
            )
            awarded = 0
            trophy_name = (
                "🏆 Top 25 Champions"
                if place == 1
                else f"{emoji} {event['name']} — {title}"
            )
            for player in players:
                member = guild.get_member(player["user_id"])
                if member is None:
                    try:
                        member = await guild.fetch_member(player["user_id"])
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        continue
                try:
                    await member.add_roles(role, reason="Automatic tournament podium")
                except (discord.Forbidden, discord.HTTPException):
                    continue
                awarded += 1
                exists = await self.bot.db.fetchone(
                    """SELECT id FROM trophies WHERE guild_id=? AND user_id=?
                       AND trophy_name=? AND tournament_id=?""",
                    (guild.id, member.id, trophy_name, event["id"]),
                )
                if not exists:
                    await self.bot.db.execute(
                        """INSERT INTO trophies(
                           guild_id,user_id,trophy_name,tournament_id,awarded_at)
                           VALUES(?,?,?,?,?)""",
                        (guild.id, member.id, trophy_name, event["id"], utc_now()),
                    )
            summary.append(
                f"{emoji} **{team['name']}** — {title} ({awarded} players)"
            )
        await self.bot.db.audit(
            guild.id, actor_id, "automation.podium", f"event={event['id']}"
        )
        return summary

    async def announce_completion(self, guild_id: int, event, summary: list[str]) -> None:
        destinations = {STAFF_FEED_CHANNEL_ID}
        for setting in ("automation_channel_id", "announcements_channel_id"):
            configured = await self.bot.db.get_setting(guild_id, setting)
            if configured:
                destinations.add(int(configured))
        embed = discord.Embed(
            title=f"🏆 {event['name']} — Final Results",
            description=(
                "**The tournament is officially complete.**\n\n"
                + "\n".join(summary)
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="Completed automatically",
            value=(
                "✅ All match results approved\n"
                "✅ Top 25 generated\n"
                "✅ Podium roles and trophies awarded\n"
                "✅ Rankings board refreshed\n"
                "✅ Database backup created"
            ),
            inline=False,
        )
        embed.set_footer(text="Globo Sports • Safe automation after staff approval")
        for channel_id in destinations:
            channel = self.bot.get_channel(channel_id)
            if channel:
                await channel.send(embed=embed)

    async def finalize_event(self, event) -> tuple[bool, str]:
        action = await self.bot.db.fetchone(
            "SELECT 1 FROM automation_state WHERE tournament_id=? AND action=?",
            (event["id"], "event_finalized"),
        )
        if action:
            return False, "Already finalized."
        ready, reason = await self.tournament_ready(event["id"])
        if not ready:
            return False, reason
        stats = self.bot.get_cog("StatsCog")
        if not stats:
            return False, "StatsCog is unavailable."
        generated, reason = await stats.generate_placement_automatically(event["id"])
        if not generated:
            await self.bot.db.execute(
                "UPDATE tournaments SET status='review' WHERE id=?", (event["id"],)
            )
            return False, reason
        guild = self.bot.get_guild(event["guild_id"])
        if not guild:
            return False, "Guild is unavailable."
        actor_id = self.bot.user.id if self.bot.user else event["created_by"]
        summary = await self.award_podium(guild, event, actor_id)
        await self.bot.db.execute(
            "UPDATE tournaments SET status='completed' WHERE id=?", (event["id"],)
        )
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO automation_state(
               tournament_id,action,executed_at) VALUES(?,?,?)""",
            (event["id"], "event_finalized", utc_now()),
        )
        performance_channel = guild.get_channel(1530475606867836938)
        if isinstance(performance_channel, discord.TextChannel):
            await stats.publish_performance_leaderboard(
                guild,
                event["id"],
                performance_channel,
            )
        await self.bot.db.backup(reason=f"event-{event['id']}-completed")
        ladder = self.bot.get_cog("Top25Cog")
        if ladder:
            await ladder.refresh_ladder_board(event["guild_id"])
        await self.announce_completion(event["guild_id"], event, summary)
        return True, "Event automatically finalized."

    async def run_once(self) -> None:
        await self.expire_replacement_offers()
        await self.remove_expired_captain_assignments()
        events = await self.bot.db.fetchall(
            "SELECT * FROM tournaments "
            "WHERE status IN ('live','review','scheduled','closed')"
        )
        for event in events:
            try:
                await self.request_missing_screenshots(event)
                await self.refresh_approval_checklist(event)
                await self.finalize_event(event)
            except Exception:
                logging.exception("Automatic finalization failed for event %s", event["id"])

    @tasks.loop(seconds=30)
    async def lifecycle_monitor(self):
        await self.run_once()

    @lifecycle_monitor.before_loop
    async def before_lifecycle_monitor(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(AutomationCog(bot))
