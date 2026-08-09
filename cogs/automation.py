from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hashlib
import logging
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks

from competition_operations import CompetitionOperations
from database import utc_now
from server_architecture import GLOBO_GUILD_ID, channel_id


STAFF_FEED_CHANNEL_ID = channel_id("staff_feed")
MATCH_RESULTS_CHANNEL_ID = channel_id("submit_results")
GROUP_UP_CHANNEL_ID = channel_id("group_up")
LIVE_MATCH_CHECKLIST_CHANNEL_ID = channel_id("live_match_center")
COMMISSIONER_REVIEW_CHANNEL_ID = channel_id("commissioner_review")
CAPTAIN_ROLE_REMOVAL_AT = datetime(
    2026, 7, 25, 1, 0, tzinfo=ZoneInfo("America/New_York")
)
CAPTAIN_ROLE_REMOVAL_KEY = "captain_role_removed_2026_07_25"
TANKOHH_STREAM_ANNOUNCEMENT_AT = datetime(
    2026, 7, 26, 19, 50, tzinfo=ZoneInfo("America/New_York")
)
TANKOHH_STREAM_ANNOUNCEMENT_KEY = "tankohh_stream_announced_2026_07_26"
TANKOHH_STREAM_URL = "https://www.twitch.tv/ml_carsoccer"
STAFF_RECRUITMENT_DM_CAMPAIGN = "staff_recruitment_verified_cardholders_2026_07"
STAFF_RECRUITMENT_DM_COMPLETE_KEY = (
    "staff_recruitment_verified_cardholders_2026_07_complete"
)
STAFF_RECRUITMENT_MESSAGE_URL = (
    "https://discord.com/channels/1513600555690234030/"
    "1513600556134961375/1530722186522918953"
)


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
        self._reconcile_locks: dict[int, asyncio.Lock] = {}
        group_up = bot.get_cog("GroupUpCog")
        if group_up:
            # The legacy task also purged Clubhouse on Sundays. Replace it
            # with the Group-Up-only cleanup below.
            group_up.midnight_cleanup.cancel()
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

    async def clean_group_up_only(self) -> None:
        """Preserve nightly Group Up cleanup without ever touching Clubhouse."""
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.hour != 0:
            return
        today = now.date().isoformat()
        key = "group_up_cleanup_last_date"
        if await self.bot.db.get_setting(GLOBO_GUILD_ID, key) == today:
            return
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        group_up = self.bot.get_cog("GroupUpCog")
        if guild is None or group_up is None:
            return
        configured = await self.bot.db.get_setting(
            GLOBO_GUILD_ID, "group_up_channel_id"
        )
        destination_id = int(configured) if configured else GROUP_UP_CHANNEL_ID
        channel = guild.get_channel(destination_id)
        if not isinstance(channel, discord.TextChannel):
            logging.error(
                "Nightly Group Up cleanup cannot find channel %s.",
                destination_id,
            )
            return
        try:
            await group_up.clean_channel(guild, channel)
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Nightly Group Up channel cleanup failed.")
            return
        await self.bot.db.set_setting(GLOBO_GUILD_ID, key, today)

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

    async def announce_tankohh_stream(self) -> None:
        """Publish tonight's broadcaster spotlight once at 7:50 PM Eastern."""
        if (
            datetime.now(ZoneInfo("America/New_York"))
            < TANKOHH_STREAM_ANNOUNCEMENT_AT
        ):
            return
        if await self.bot.db.get_setting(
            GLOBO_GUILD_ID, TANKOHH_STREAM_ANNOUNCEMENT_KEY
        ) == "completed":
            return
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return
        channel = guild.get_channel(channel_id("announcements"))
        if not isinstance(channel, discord.TextChannel):
            return
        tankohh = discord.utils.find(
            lambda member: (
                member.name.casefold() == "tankohh"
                or member.display_name.casefold() == "tankohh"
            ),
            guild.members,
        )
        mention = tankohh.mention if tankohh else "**@tankohh**"
        embed = discord.Embed(
            title="📡 GLOBO SPORTS — BROADCASTER SPOTLIGHT",
            description=(
                f"🏎️⚽ Our club broadcaster {mention} is competing tonight "
                "for the **#1 seed in Rocket League!**\n\n"
                "Come through, show your support, and represent Globo Sports "
                "in the stream."
            ),
            color=discord.Color.from_rgb(145, 70, 255),
            url=TANKOHH_STREAM_URL,
        )
        embed.add_field(
            name="🕗 GOING LIVE",
            value="<t:1785110400:F>\n<t:1785110400:R>",
            inline=True,
        )
        embed.add_field(
            name="🏆 MATCH STAKES",
            value="Rocket League · **#1 Seed**",
            inline=True,
        )
        embed.set_footer(
            text="Globo Sports • Support the club • Support our people"
        )
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Watch Live on Twitch",
                emoji="🔴",
                style=discord.ButtonStyle.link,
                url=TANKOHH_STREAM_URL,
            )
        )
        try:
            await channel.send(
                content=mention,
                embed=embed,
                view=view,
                allowed_mentions=discord.AllowedMentions(
                    users=True, roles=False, everyone=False
                ),
            )
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Tankohh stream announcement could not be sent.")
            return
        await self.bot.db.set_setting(
            GLOBO_GUILD_ID, TANKOHH_STREAM_ANNOUNCEMENT_KEY, "completed"
        )
        await self.bot.db.audit(
            GLOBO_GUILD_ID,
            self.bot.user.id if self.bot.user else 0,
            "automation.stream_announcement",
            "Tankohh Rocket League #1 seed stream announced.",
        )

    async def deliver_staff_recruitment_dms(self) -> None:
        """Send the approved opportunity once to verified Cardholders."""
        if await self.bot.db.get_setting(
            GLOBO_GUILD_ID, STAFF_RECRUITMENT_DM_COMPLETE_KEY
        ) == "completed":
            return
        guild = self.bot.get_guild(GLOBO_GUILD_ID)
        if guild is None:
            return
        eligible = []
        for member in guild.members:
            if member.bot:
                continue
            role_names = {role.name.casefold() for role in member.roles}
            is_verified = any(
                "verified player" in name for name in role_names
            )
            is_cardholder = any("cardholder" in name for name in role_names)
            if is_verified and is_cardholder:
                eligible.append(member)
                await self.bot.db.execute(
                    """INSERT OR IGNORE INTO member_broadcast_deliveries(
                       campaign_key,guild_id,user_id,status,updated_at)
                       VALUES(?,?,?,'pending',?)""",
                    (
                        STAFF_RECRUITMENT_DM_CAMPAIGN,
                        GLOBO_GUILD_ID,
                        member.id,
                        utc_now(),
                    ),
                )
        members = {member.id: member for member in eligible}
        queue = await self.bot.db.fetchall(
            """SELECT * FROM member_broadcast_deliveries
               WHERE campaign_key=? AND guild_id=?
                 AND status IN ('pending','failed') AND attempts<3
               ORDER BY attempts,user_id LIMIT 8""",
            (STAFF_RECRUITMENT_DM_CAMPAIGN, GLOBO_GUILD_ID),
        )
        embed = discord.Embed(
            title="⚽ Help Build the Future of Globo Sports",
            description=(
                "Globo Sports is inviting trusted verified Cardholders to "
                "apply for our event-support team.\n\n"
                "🤝 **Matchday Assistant**\n"
                "📊 **Stats Verification**\n"
                "📣 **Promotion Team**\n\n"
                "Open the official announcement below for responsibilities, "
                "safety boundaries, and the private application process."
            ),
            color=discord.Color.from_rgb(88, 101, 242),
            url=STAFF_RECRUITMENT_MESSAGE_URL,
        )
        embed.set_footer(
            text="Globo Sports • Optional opportunity • No moderation power granted"
        )
        for delivery in queue:
            member = members.get(delivery["user_id"])
            if member is None:
                await self.bot.db.execute(
                    """UPDATE member_broadcast_deliveries
                       SET status='skipped',last_error='No longer eligible',
                           updated_at=? WHERE campaign_key=? AND guild_id=?
                           AND user_id=?""",
                    (
                        utc_now(), STAFF_RECRUITMENT_DM_CAMPAIGN,
                        GLOBO_GUILD_ID, delivery["user_id"],
                    ),
                )
                continue
            view = discord.ui.View(timeout=None)
            view.add_item(
                discord.ui.Button(
                    label="View Opportunity & Apply",
                    emoji="🤝",
                    style=discord.ButtonStyle.link,
                    url=STAFF_RECRUITMENT_MESSAGE_URL,
                )
            )
            try:
                await self.bot.db.send_player_dm(member, embed=embed, view=view)
            except (discord.Forbidden, discord.HTTPException) as exc:
                await self.bot.db.execute(
                    """UPDATE member_broadcast_deliveries
                       SET status='failed',attempts=attempts+1,last_error=?,
                           updated_at=? WHERE campaign_key=? AND guild_id=?
                           AND user_id=?""",
                    (
                        f"{type(exc).__name__}: {exc}"[:500], utc_now(),
                        STAFF_RECRUITMENT_DM_CAMPAIGN, GLOBO_GUILD_ID,
                        member.id,
                    ),
                )
            else:
                await self.bot.db.execute(
                    """UPDATE member_broadcast_deliveries
                       SET status='sent',attempts=attempts+1,last_error=NULL,
                           sent_at=?,updated_at=? WHERE campaign_key=?
                           AND guild_id=? AND user_id=?""",
                    (
                        utc_now(), utc_now(), STAFF_RECRUITMENT_DM_CAMPAIGN,
                        GLOBO_GUILD_ID, member.id,
                    ),
                )
            await asyncio.sleep(0.35)
        remaining = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM member_broadcast_deliveries
               WHERE campaign_key=? AND guild_id=?
                 AND status IN ('pending','failed') AND attempts<3""",
            (STAFF_RECRUITMENT_DM_CAMPAIGN, GLOBO_GUILD_ID),
        )
        if remaining and remaining["total"] == 0:
            await self.bot.db.set_setting(
                GLOBO_GUILD_ID,
                STAFF_RECRUITMENT_DM_COMPLETE_KEY,
                "completed",
            )
            sent = await self.bot.db.fetchone(
                """SELECT COUNT(*) total FROM member_broadcast_deliveries
                   WHERE campaign_key=? AND guild_id=? AND status='sent'""",
                (STAFF_RECRUITMENT_DM_CAMPAIGN, GLOBO_GUILD_ID),
            )
            await self.bot.db.audit(
                GLOBO_GUILD_ID,
                self.bot.user.id if self.bot.user else 0,
                "automation.member_broadcast",
                f"campaign={STAFF_RECRUITMENT_DM_CAMPAIGN}; sent={sent['total']}",
            )
    async def tournament_ready(self, tournament_id: int) -> tuple[bool, str]:
        event = await self.bot.db.fetchone(
            "SELECT guild_id FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        if not event:
            return False, "Tournament not found."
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
        blockers = await CompetitionOperations(
            self.bot.db
        ).finalization_blockers(
            guild_id=int(event["guild_id"]),
            tournament_id=tournament_id,
        )
        if blockers:
            return False, "Release gate blocked: " + " ".join(blockers)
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
            else ((row["best_of"] or 3) // 2 + 1)
        )
        starters_per_team = {"1v1": 1, "3v3": 3, "5v5": 5}.get(
            str(event["mode"]).lower(), 5
        )
        expected_players = starters_per_team * 2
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
                required, received, expected_players, linked,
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
        """Maintain the actionable private Commissioner checklist."""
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

    async def _tournament_revision(self, tournament_id: int) -> str:
        """Return a stable digest of official inputs that drive public views."""
        rows = await self.bot.db.fetchall(
            """SELECT 'match' kind,id,
                      COALESCE(status,'') state,
                      COALESCE(team1_score,-1) a,
                      COALESCE(team2_score,-1) b
               FROM matches WHERE tournament_id=?
               UNION ALL
               SELECT 'batch',id,COALESCE(status,''),COALESCE(match_id,-1),0
               FROM stat_scan_batches WHERE tournament_id=?
               UNION ALL
               SELECT 'evidence',id,COALESCE(state,''),
                      COALESCE(match_id,-1),COALESCE(archive_message_id,-1)
               FROM competition_evidence WHERE tournament_id=?
               ORDER BY kind,id""",
            (tournament_id, tournament_id, tournament_id),
        )
        material = "|".join(
            f"{row['kind']}:{row['id']}:{row['state']}:{row['a']}:{row['b']}"
            for row in rows
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    async def reconcile_tournament(
        self,
        tournament_id: int,
        *,
        cause: str = "approval",
        force: bool = False,
    ) -> bool:
        """Refresh every safe derived view once for the current official inputs.

        The evidence/stat ledgers remain authoritative. This method only
        refreshes projections and existing Discord panels; it never awards
        trophies, finalizes an event, or sends completion announcements.
        """
        async with self._reconcile_locks.setdefault(
            tournament_id, asyncio.Lock()
        ):
            event = await self.bot.db.fetchone(
                "SELECT * FROM tournaments WHERE id=?", (tournament_id,)
            )
            if event is None:
                return False
            revision = await self._tournament_revision(tournament_id)
            revision_key = f"tournament_reconcile_revision_{tournament_id}"
            if (
                not force
                and await self.bot.db.get_setting(event["guild_id"], revision_key)
                == revision
            ):
                return False

            await self.refresh_approval_checklist(event)

            live = self.bot.get_cog("LiveCenterCog")
            guild = self.bot.get_guild(event["guild_id"])
            if live and guild:
                configured = await self.bot.db.get_setting(
                    event["guild_id"], "live_center_channel_id"
                )
                target = (
                    guild.get_channel(int(configured))
                    if configured and configured.isdigit()
                    else guild.get_channel(LIVE_MATCH_CHECKLIST_CHANNEL_ID)
                )
                if isinstance(target, discord.TextChannel):
                    await live.publish_or_refresh(tournament_id, target)

            ladder = self.bot.get_cog("Top25Cog")
            has_placement = await self.bot.db.fetchone(
                """SELECT 1 FROM placement_rankings
                   WHERE tournament_id=? LIMIT 1""",
                (tournament_id,),
            )
            if ladder and has_placement:
                await ladder.refresh_ladder_board(event["guild_id"])

            await self.bot.db.set_setting(
                event["guild_id"], revision_key, revision
            )
            await self.bot.db.audit(
                event["guild_id"],
                self.bot.user.id if self.bot.user else 0,
                "automation.tournament_reconciled",
                f"event={tournament_id};cause={cause};revision={revision[:12]}",
            )
            return True

    async def clean_live_center_passports(self) -> int:
        """Remove only registered operational posts from the public live board."""
        rows = await self.bot.db.fetchall(
            """SELECT guild_id,match_id,channel_id,message_id
               FROM match_passports
               WHERE channel_id=? AND message_id IS NOT NULL""",
            (LIVE_MATCH_CHECKLIST_CHANNEL_ID,),
        )
        removed = 0
        for row in rows:
            channel = self.bot.get_channel(int(row["channel_id"]))
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(
                        int(row["channel_id"])
                    )
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    channel = None
            if isinstance(channel, discord.TextChannel):
                try:
                    message = await channel.fetch_message(int(row["message_id"]))
                    if self.bot.user and message.author.id == self.bot.user.id:
                        await message.delete()
                        removed += 1
                except discord.NotFound:
                    pass
                except (discord.Forbidden, discord.HTTPException):
                    continue
            await self.bot.db.execute(
                """UPDATE match_passports
                   SET channel_id=NULL,message_id=NULL,updated_at=?
                   WHERE guild_id=? AND match_id=? AND channel_id=?
                     AND message_id=?""",
                (
                    utc_now(),
                    row["guild_id"],
                    row["match_id"],
                    row["channel_id"],
                    row["message_id"],
                ),
            )
        events = await self.bot.db.fetchall(
            "SELECT id,guild_id FROM tournaments"
        )
        live_channel = self.bot.get_channel(LIVE_MATCH_CHECKLIST_CHANNEL_ID)
        if live_channel is None:
            try:
                live_channel = await self.bot.fetch_channel(
                    LIVE_MATCH_CHECKLIST_CHANNEL_ID
                )
            except (
                discord.NotFound,
                discord.Forbidden,
                discord.HTTPException,
            ):
                live_channel = None
        if isinstance(live_channel, discord.TextChannel):
            for event in events:
                key = f"approval_checklist_message_id_{event['id']}"
                message_id = await self.bot.db.get_setting(
                    event["guild_id"],
                    key,
                )
                if not message_id or not message_id.isdigit():
                    continue
                try:
                    message = await live_channel.fetch_message(int(message_id))
                    if self.bot.user and message.author.id == self.bot.user.id:
                        await message.delete()
                        removed += 1
                except discord.NotFound:
                    pass
                except (discord.Forbidden, discord.HTTPException):
                    continue
                await self.bot.db.set_setting(event["guild_id"], key, "0")
                await self.bot.db.set_setting(
                    event["guild_id"],
                    f"approval_checklist_hash_{event['id']}",
                    "",
                )
                await self.bot.db.set_setting(
                    event["guild_id"],
                    "approval_checklist_channel_id",
                    str(COMMISSIONER_REVIEW_CHANNEL_ID),
                )
        if removed:
            guild_ids = sorted({int(row["guild_id"]) for row in rows})
            for guild_id in guild_ids:
                await self.bot.db.audit(
                    guild_id,
                    self.bot.user.id if self.bot.user else 0,
                    "automation.live_center_passports_removed",
                    f"removed={removed};channel={LIVE_MATCH_CHECKLIST_CHANNEL_ID}",
                )
        return removed

    async def refresh_tournament_checklist(self, tournament_id: int) -> None:
        event = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?", (tournament_id,)
        )
        if event:
            await self.reconcile_tournament(
                tournament_id,
                cause="approval_refresh",
            )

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
        if not standings:
            raise RuntimeError("No completed team standings are available.")
        summary: list[str] = []
        for place, (emoji, title, color) in enumerate(
            podium[:len(standings)],
            1,
        ):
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

    async def podium_summary(self, event) -> list[str]:
        trophy = self.bot.get_cog("TrophyCog")
        if not trophy:
            raise RuntimeError("TrophyCog is unavailable")
        standings, _ = await trophy.podium_standings(event["id"])
        labels = (
            ("🏆", "Top 25 Champions"),
            ("🥈", "Runner-Up"),
            ("🥉", "Third Place"),
        )
        if not standings:
            raise RuntimeError("No completed team standings are available.")
        return [
            f"{emoji} **{standings[index]['team']['name']}** — {title}"
            for index, (emoji, title) in enumerate(labels[:len(standings)])
        ]

    async def _stage_done(self, tournament_id: int, action: str) -> bool:
        return bool(
            await self.bot.db.fetchone(
                """SELECT 1 FROM automation_state
                   WHERE tournament_id=? AND action=?""",
                (tournament_id, action),
            )
        )

    async def _mark_stage(
        self,
        tournament_id: int,
        action: str,
        details: str = "",
    ) -> None:
        await self.bot.db.execute(
            """INSERT OR IGNORE INTO automation_state(
               tournament_id,action,executed_at,details)
               VALUES(?,?,?,?)""",
            (tournament_id, action, utc_now(), details[:2000]),
        )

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
            action = f"completion_announced_channel_{channel_id}"
            if await self._stage_done(event["id"], action):
                continue
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ) as exc:
                    raise RuntimeError(
                        f"Completion channel {channel_id} is unavailable."
                    ) from exc
            message = await channel.send(embed=embed)
            await self._mark_stage(
                event["id"],
                action,
                f"message_id={message.id}",
            )

    async def finalize_event(self, event) -> tuple[bool, str]:
        if await self._stage_done(event["id"], "publication_complete"):
            return False, "Already finalized."
        if await self._stage_done(event["id"], "event_finalized"):
            await self.reconcile_tournament(
                event["id"],
                cause="publication_recovery",
                force=True,
            )
            await self._mark_stage(
                event["id"],
                "publication_complete",
                "Recovered final projections after restart.",
            )
            return True, "Official publication recovered after restart."
        ready, reason = await self.tournament_ready(event["id"])
        if not ready:
            return False, reason
        stats = self.bot.get_cog("StatsCog")
        if not stats:
            return False, "StatsCog is unavailable."
        if not await self._stage_done(event["id"], "publication_placement"):
            generated, reason = await stats.generate_placement_automatically(
                event["id"]
            )
            if not generated:
                await self.bot.db.execute(
                    "UPDATE tournaments SET status='review' WHERE id=?",
                    (event["id"],),
                )
                return False, reason
            await self._mark_stage(
                event["id"],
                "publication_placement",
                reason,
            )
        guild = self.bot.get_guild(event["guild_id"])
        if not guild:
            return False, "Guild is unavailable."
        actor_id = self.bot.user.id if self.bot.user else event["created_by"]
        if not await self._stage_done(event["id"], "publication_podium"):
            summary = await self.award_podium(guild, event, actor_id)
            await self._mark_stage(
                event["id"],
                "publication_podium",
                "\n".join(summary),
            )
        else:
            summary = await self.podium_summary(event)
        if not await self._stage_done(event["id"], "publication_library"):
            content_library = self.bot.get_cog("ContentLibraryCog")
            if not content_library:
                raise RuntimeError("ContentLibraryCog is unavailable.")
            thread = await content_library.refresh_performance_forum(
                guild,
                event["id"],
                actor_id,
            )
            if thread is None:
                raise RuntimeError(
                    "Player Performance forum could not be refreshed."
                )
            await self._mark_stage(
                event["id"],
                "publication_library",
                f"thread_id={thread.id}",
            )
        if not await self._stage_done(event["id"], "publication_backup"):
            destination = await self.bot.db.backup(
                reason=f"event-{event['id']}-completed"
            )
            await self._mark_stage(
                event["id"],
                "publication_backup",
                str(destination),
            )
        if not await self._stage_done(event["id"], "publication_ladder"):
            ladder = self.bot.get_cog("Top25Cog")
            if not ladder:
                raise RuntimeError("Top25Cog is unavailable.")
            await ladder.refresh_ladder_board(event["guild_id"])
            await self._mark_stage(event["id"], "publication_ladder")
        await self.bot.db.execute(
            "UPDATE tournaments SET status='completed' WHERE id=?", (event["id"],)
        )
        await self.announce_completion(event["guild_id"], event, summary)
        commissioner = self.bot.get_cog("CommissionerCog")
        if not await self._stage_done(event["id"], "publication_results_reset"):
            if not commissioner:
                raise RuntimeError("CommissionerCog is unavailable.")
            reset = await commissioner.prepare_results_channel(
                event["guild_id"],
                actor_id=actor_id,
                apply=True,
            )
            if reset.get("blocked"):
                raise RuntimeError("Results-channel reset is still blocked.")
            await self._mark_stage(
                event["id"],
                "publication_results_reset",
                str(reset),
            )
        await self._mark_stage(event["id"], "event_finalized")
        await self.reconcile_tournament(
            event["id"],
            cause="official_publication",
            force=True,
        )
        await self._mark_stage(event["id"], "publication_complete")
        return True, "Event automatically finalized."

    async def run_once(self) -> None:
        maintenance_jobs = (
            ("live-center passport cleanup", self.clean_live_center_passports),
            ("replacement offer expiry", self.expire_replacement_offers),
            ("Group Up cleanup", self.clean_group_up_only),
            ("captain-role expiry", self.remove_expired_captain_assignments),
            ("Tankohh announcement", self.announce_tankohh_stream),
            ("staff recruitment delivery", self.deliver_staff_recruitment_dms),
        )
        for label, operation in maintenance_jobs:
            try:
                await operation()
            except Exception:
                # One independent maintenance failure must not prevent the
                # remaining automations or permanently stop this Loop.
                logging.exception("Automatic %s failed; it will retry.", label)
        commissioner = self.bot.get_cog("CommissionerCog")
        if commissioner and self.bot.user:
            for guild in self.bot.guilds:
                try:
                    await commissioner.relocate_results_boards(
                        guild.id,
                        actor_id=self.bot.user.id,
                    )
                except Exception:
                    logging.exception(
                        "Automatic Results-board relocation failed for guild %s",
                        guild.id,
                    )
        try:
            events = await self.bot.db.fetchall(
                """SELECT * FROM tournaments
                   WHERE status IN ('live','review','scheduled','closed')
                      OR (
                        status='completed'
                        AND NOT EXISTS (
                          SELECT 1 FROM automation_state a
                          WHERE a.tournament_id=tournaments.id
                            AND a.action='publication_complete'
                        )
                      )"""
            )
        except Exception:
            logging.exception(
                "Automatic event query failed; it will retry next cycle."
            )
            return
        for event in events:
            try:
                await self.request_missing_screenshots(event)
                await self.refresh_approval_checklist(event)
                await self.finalize_event(event)
            except Exception:
                logging.exception("Automatic finalization failed for event %s", event["id"])

    @tasks.loop(seconds=30)
    async def lifecycle_monitor(self):
        try:
            await self.run_once()
        except Exception:
            # Last-resort containment for defects outside the isolated jobs.
            logging.exception(
                "Lifecycle monitor failed; it will retry on the next cycle."
            )

    @lifecycle_monitor.before_loop
    async def before_lifecycle_monitor(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(AutomationCog(bot))
