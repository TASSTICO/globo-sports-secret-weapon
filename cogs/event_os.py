from __future__ import annotations

import json

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_commissioner
from competition_operations import CompetitionOperations
from database import utc_now
from event_presets import EVENT_PRESETS, preset_for


LIFECYCLE = (
    "draft", "registration", "roster_build", "availability", "scheduled",
    "checkin", "live", "evidence_review", "finalizing", "completed", "cancelled",
)


class EventOSCog(commands.Cog):
    event_os = app_commands.Group(
        name="event-os", description="Globo Sports tournament control system."
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _counts(self, tournament_id: int) -> dict[str, int]:
        queries = {
            "teams": "SELECT COUNT(*) total FROM teams WHERE tournament_id=?",
            "players": "SELECT COUNT(*) total FROM registrations WHERE tournament_id=? AND status IN ('registered','rostered')",
            "rostered": "SELECT COUNT(*) total FROM roster_members WHERE tournament_id=? AND is_sub=0",
            "matches": "SELECT COUNT(*) total FROM matches WHERE tournament_id=?",
            "complete": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status='completed'",
            "pending_results": "SELECT COUNT(*) total FROM matches WHERE tournament_id=? AND status IN ('reported','awaiting_review')",
            "pending_stats": """SELECT COUNT(*) total FROM stat_scan_batches b
                               JOIN matches m ON m.id=b.match_id
                               WHERE m.tournament_id=? AND b.status IN ('pending','review')""",
        }
        result: dict[str, int] = {}
        for key, sql in queries.items():
            try:
                row = await self.bot.db.fetchone(sql, (tournament_id,))
                result[key] = int(row["total"])
            except Exception:
                result[key] = 0
        return result

    async def _preflight(
        self,
        tournament_id: int,
        *,
        target_state: str | None = None,
    ) -> tuple[list[str], list[str]]:
        event = await self.bot.db.fetchone(
            """SELECT t.*,p.preset_key,p.lifecycle_state,p.configuration
               FROM tournaments t LEFT JOIN event_preset_instances p
               ON p.tournament_id=t.id WHERE t.id=?""",
            (tournament_id,),
        )
        if not event:
            return ["Event does not exist."], []
        blockers: list[str] = []
        warnings: list[str] = []
        counts = await self._counts(tournament_id)
        preset = None
        if event["preset_key"]:
            preset = EVENT_PRESETS.get(event["preset_key"])
        if not preset:
            warnings.append("Legacy event: no Event OS preset is attached.")
        else:
            if counts["players"] < preset.min_entrants:
                blockers.append(
                    f"Registration needs {preset.min_entrants - counts['players']} more player(s)."
                )
            if counts["teams"] < preset.min_teams:
                blockers.append(
                    f"Create {preset.min_teams - counts['teams']} more team(s)."
                )
            roster_capacity = counts["teams"] * preset.starters
            if counts["rostered"] < roster_capacity:
                blockers.append(
                    f"Fill {roster_capacity - counts['rostered']} starting roster spot(s)."
                )
            if counts["rostered"] > roster_capacity:
                blockers.append("Starting rosters exceed preset capacity.")
        duplicates = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM (
                 SELECT user_id FROM roster_members
                 WHERE tournament_id=? AND user_id IS NOT NULL
                 GROUP BY user_id HAVING COUNT(*)>1
               )""",
            (tournament_id,),
        )
        if duplicates and duplicates["total"]:
            blockers.append(f"Resolve {duplicates['total']} duplicate roster assignment(s).")
        if counts["pending_results"]:
            warnings.append(f"{counts['pending_results']} match result(s) need approval.")
        if counts["pending_stats"]:
            warnings.append(f"{counts['pending_stats']} stat batch(es) need review.")
        if target_state in {"finalizing", "completed"}:
            blockers.extend(
                await CompetitionOperations(
                    self.bot.db
                ).finalization_blockers(
                    guild_id=int(event["guild_id"]),
                    tournament_id=tournament_id,
                )
            )
        return blockers, warnings

    @event_os.command(
        name="my-next-step",
        description="Show the one tournament action you should take now.",
    )
    async def my_next_step(
        self, interaction: discord.Interaction, tournament_id: int
    ):
        event = await self.bot.db.fetchone(
            """SELECT t.name,t.status,p.lifecycle_state
               FROM tournaments t LEFT JOIN event_preset_instances p
               ON p.tournament_id=t.id WHERE t.id=? AND t.guild_id=?""",
            (tournament_id, interaction.guild_id),
        )
        if not event:
            await interaction.response.send_message(
                "That event was not found in this server.", ephemeral=True
            )
            return
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        eligibility = (
            await onboarding.competition_eligibility(interaction.user)
            if onboarding and isinstance(interaction.user, discord.Member)
            else None
        )
        registration = await self.bot.db.fetchone(
            "SELECT status FROM registrations WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        roster = await self.bot.db.fetchone(
            """SELECT r.is_sub,t.name team_name FROM roster_members r
               JOIN teams t ON t.id=r.team_id
               WHERE r.tournament_id=? AND r.user_id=?""",
            (tournament_id, interaction.user.id),
        )
        checkin = await self.bot.db.fetchone(
            "SELECT status FROM checkins WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        state = event["lifecycle_state"] or event["status"]
        if not eligibility or not eligibility["eligible"]:
            stage, action, command = (
                "Profile incomplete",
                "Complete your official player identity before competing.",
                "Use the Player Card Studio.",
            )
        elif not registration and state in {"registration", "open"}:
            stage, action, command = (
                "Registration open",
                f"Reserve your place in **{event['name']}**.",
                "Open the Registration panel and press **Register**.",
            )
        elif registration and not roster:
            stage, action, command = (
                "Registered",
                "Your registration is saved. Wait for your team or substitute assignment.",
                "Open the Event Calendar to review the event.",
            )
        elif roster and state in {"checkin", "live"} and (
            not checkin or checkin["status"] != "checked_in"
        ):
            stage, action, command = (
                "Check-in required",
                f"Confirm attendance for **{roster['team_name']}**.",
                "Open the tournament Check-In panel.",
            )
        elif roster:
            stage, action, command = (
                "Competition ready",
                f"You are assigned to **{roster['team_name']}**"
                + (" as a substitute." if roster["is_sub"] else "."),
                "Open the Club Hub and choose **Events**.",
            )
        else:
            stage, action, command = (
                state.replace("_", " ").title(),
                "No action is required from you right now.",
                "Open the Event Calendar for current details.",
            )
        embed = discord.Embed(
            title="🌎 GLOBO SPORTS — YOUR NEXT MOVE",
            description=f"**Current stage:** {stage}\n{action}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Do this now", value=command, inline=False)
        embed.set_footer(text="Globo Sports · One clear action at a time")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @event_os.command(name="create", description="Create an event from a safe Globo preset.")
    async def create(
        self,
        interaction: discord.Interaction,
        preset: str,
        name: str = "",
    ):
        if not await require_commissioner(interaction):
            return
        try:
            selected = preset_for(preset)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        db = self.bot.db.connection
        assert db
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """INSERT INTO tournaments(
                   guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
                   VALUES(?,?,?,?,?,?,'draft',?,?)""",
                (
                    interaction.guild_id, name.strip() or selected.name,
                    selected.mode, selected.format, selected.max_teams,
                    selected.group_best_of, interaction.user.id, utc_now(),
                ),
            )
            tournament_id = cursor.lastrowid
            await db.execute(
                """INSERT INTO event_preset_instances(
                   tournament_id,preset_key,lifecycle_state,configuration,created_at,updated_at)
                   VALUES(?,?,'draft',?,?,?)""",
                (
                    tournament_id, selected.key,
                    json.dumps(selected.__dict__, sort_keys=True), utc_now(), utc_now(),
                ),
            )
            await db.execute(
                """INSERT INTO event_lifecycle_history(
                   tournament_id,from_state,to_state,actor_id,reason,created_at)
                   VALUES(?,NULL,'draft',?,'Created from approved preset',?)""",
                (tournament_id, interaction.user.id, utc_now()),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await self.bot.db.audit(
            interaction.guild_id, interaction.user.id, "event_os.create",
            f"tournament={tournament_id};preset={selected.key}",
        )
        embed = discord.Embed(
            title=f"🏟️ {selected.name} Created",
            description=f"Event ID **{tournament_id}** is safely stored as a draft.",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Capacity",
            value=(
                f"Players: {selected.min_entrants} minimum · "
                f"{selected.preferred_entrants} preferred · {selected.max_entrants} maximum\n"
                f"Teams: {selected.min_teams}–{selected.max_teams}"
            ),
            inline=False,
        )
        embed.add_field(
            name="Roster",
            value=f"{selected.starters} starter(s) · {selected.substitutes} substitute(s)",
        )
        embed.add_field(name="Final", value=f"Best of {selected.final_best_of}")
        embed.set_footer(text="Next: configure timing, then run /event-os preflight")
        await interaction.followup.send(embed=embed, ephemeral=True)

    @event_os.command(name="preflight", description="Check every blocker before advancing an event.")
    async def preflight(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_commissioner(interaction):
            return
        blockers, warnings = await self._preflight(tournament_id)
        embed = discord.Embed(
            title="🛡️ EVENT OS — PRODUCTION GATE",
            color=discord.Color.red() if blockers else (
                discord.Color.orange() if warnings else discord.Color.green()
            ),
        )
        embed.add_field(
            name=f"🔴 Blockers — {len(blockers)}",
            value="\n".join(f"• {item}" for item in blockers) or "None",
            inline=False,
        )
        embed.add_field(
            name=f"🟠 Needs Review — {len(warnings)}",
            value="\n".join(f"• {item}" for item in warnings) or "None",
            inline=False,
        )
        embed.add_field(
            name="🟢 Gate",
            value="PASS — safe to advance" if not blockers else "BLOCKED — correct the red items first",
            inline=False,
        )
        embed.set_footer(text=f"Event {tournament_id} · {utc_now()}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @event_os.command(name="advance", description="Advance the event lifecycle after safety checks.")
    async def advance(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        next_state: str,
        reason: str = "Commissioner approved",
    ):
        if not await require_commissioner(interaction):
            return
        next_state = next_state.strip().lower().replace(" ", "_")
        if next_state not in LIFECYCLE:
            await interaction.response.send_message(
                "State must be: " + ", ".join(LIFECYCLE), ephemeral=True,
            )
            return
        row = await self.bot.db.fetchone(
            "SELECT lifecycle_state FROM event_preset_instances WHERE tournament_id=?",
            (tournament_id,),
        )
        if not row:
            await interaction.response.send_message(
                "This event has not been attached to Event OS.", ephemeral=True,
            )
            return
        current = row["lifecycle_state"]
        if current == next_state:
            await interaction.response.send_message(
                f"Event is already in `{next_state}`.", ephemeral=True,
            )
            return
        if next_state not in {"cancelled", "draft"}:
            current_index = LIFECYCLE.index(current)
            if LIFECYCLE.index(next_state) != current_index + 1:
                await interaction.response.send_message(
                    f"Advance one step at a time. Next state is `{LIFECYCLE[current_index + 1]}`.",
                    ephemeral=True,
                )
                return
        blockers, _ = await self._preflight(
            tournament_id,
            target_state=next_state,
        )
        guarded = {"scheduled", "checkin", "live", "finalizing", "completed"}
        if next_state in guarded and blockers:
            await interaction.response.send_message(
                "Advance blocked:\n" + "\n".join(f"• {item}" for item in blockers),
                ephemeral=True,
            )
            return
        db = self.bot.db.connection
        assert db
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute(
                """UPDATE event_preset_instances
                   SET lifecycle_state=?,updated_at=? WHERE tournament_id=?""",
                (next_state, utc_now(), tournament_id),
            )
            status = {
                "registration": "open", "live": "live",
                "completed": "completed", "cancelled": "cancelled",
            }.get(next_state)
            if status:
                await db.execute(
                    "UPDATE tournaments SET status=? WHERE id=?", (status, tournament_id)
                )
            await db.execute(
                """INSERT INTO event_lifecycle_history(
                   tournament_id,from_state,to_state,actor_id,reason,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (tournament_id, current, next_state, interaction.user.id, reason[:500], utc_now()),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await self.bot.db.audit(
            interaction.guild_id, interaction.user.id, "event_os.advance",
            f"tournament={tournament_id};{current}->{next_state}",
        )
        await interaction.response.send_message(
            f"✅ Event `{tournament_id}` advanced from **{current}** to **{next_state}**.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(EventOSCog(bot))
