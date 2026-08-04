from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_commissioner
from database import utc_now


VALID_MODES = {"1v1": 1, "3v3": 3, "5v5": 5}
VALID_FORMATS = {"round_robin", "single_elimination", "draft"}


def discord_time(value: str | None, style: str = "F") -> str:
    if not value:
        return "Not scheduled"
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return f"<t:{int(parsed.timestamp())}:{style}>"


class EventWizardCog(commands.Cog):
    wizard = app_commands.Group(name="event-wizard", description="Create validated events step by step.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.timing_automation.start()

    def cog_unload(self) -> None:
        self.timing_automation.cancel()

    async def _draft(self, interaction: discord.Interaction) -> dict | None:
        row = await self.bot.db.fetchone(
            "SELECT payload FROM event_wizard_drafts WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, interaction.user.id),
        )
        return json.loads(row["payload"]) if row else None

    async def _save(self, interaction: discord.Interaction, payload: dict, step: str) -> None:
        await self.bot.db.execute(
            """INSERT INTO event_wizard_drafts(guild_id,user_id,payload,step,updated_at)
               VALUES(?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET
               payload=excluded.payload,step=excluded.step,updated_at=excluded.updated_at""",
            (interaction.guild_id, interaction.user.id, json.dumps(payload), step, utc_now()),
        )

    @wizard.command(name="start", description="Start or replace your event draft.")
    async def start(self, interaction: discord.Interaction, name: str, mode: str, format: str,
                    max_teams: app_commands.Range[int, 2, 64], best_of: app_commands.Range[int, 1, 9] = 3):
        if not await require_commissioner(interaction):
            return
        mode, format = mode.lower(), format.lower().replace(" ", "_")
        if mode not in VALID_MODES or format not in VALID_FORMATS or best_of % 2 == 0:
            await interaction.response.send_message(
                "Use mode `1v1`, `3v3`, or `5v5`; a supported format; and an odd best-of.", ephemeral=True)
            return
        payload = {"name": name.strip(), "mode": mode, "format": format,
                   "max_teams": max_teams, "best_of": best_of, "timezone": "America/New_York"}
        await self._save(interaction, payload, "timing")
        await interaction.response.send_message(
            "Event draft saved. Add times with `/event-wizard timing`, then review and commit.", ephemeral=True)

    @wizard.command(name="timing", description="Add ISO-8601 times to your event draft.")
    async def timing(self, interaction: discord.Interaction, start_at: str,
                     registration_open_at: str, registration_close_at: str,
                     checkin_open_at: str, checkin_close_at: str,
                     timezone_name: str = "America/New_York"):
        if not await require_commissioner(interaction):
            return
        payload = await self._draft(interaction)
        if not payload:
            await interaction.response.send_message("Start a draft first.", ephemeral=True)
            return
        try:
            local_zone = ZoneInfo(timezone_name)
            values = []
            for value in (registration_open_at, registration_close_at, checkin_open_at, checkin_close_at, start_at):
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=local_zone)
                values.append(parsed.astimezone(timezone.utc))
            if values != sorted(values):
                raise ValueError("times are not chronological")
        except (ValueError, ZoneInfoNotFoundError) as exc:
            await interaction.response.send_message(f"Invalid timing: {exc}", ephemeral=True)
            return
        normalized = [value.isoformat() for value in values]
        payload.update({"registration_open_at": normalized[0], "registration_close_at": normalized[1],
                        "checkin_open_at": normalized[2], "checkin_close_at": normalized[3],
                        "start_at": normalized[4], "timezone": timezone_name})
        await self._save(interaction, payload, "review")
        await interaction.response.send_message("Timing saved. Use `/event-wizard review`.", ephemeral=True)

    @wizard.command(name="review", description="Review your event draft and validation status.")
    async def review(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        payload = await self._draft(interaction)
        if not payload:
            await interaction.response.send_message("No saved draft.", ephemeral=True)
            return
        required = {"name", "mode", "format", "max_teams", "best_of", "start_at",
                    "registration_open_at", "registration_close_at", "checkin_open_at", "checkin_close_at"}
        missing = sorted(required - payload.keys())
        embed = discord.Embed(title="Event Wizard Review", color=discord.Color.green() if not missing else discord.Color.orange())
        for key, value in payload.items():
            embed.add_field(name=key.replace("_", " ").title(), value=str(value), inline=True)
        embed.description = "Ready to commit." if not missing else "Missing: " + ", ".join(missing)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @wizard.command(name="commit", description="Atomically create the reviewed event.")
    async def commit(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        payload = await self._draft(interaction)
        required = {"name", "mode", "format", "max_teams", "best_of", "start_at",
                    "registration_open_at", "registration_close_at", "checkin_open_at", "checkin_close_at"}
        if not payload or required - payload.keys():
            await interaction.response.send_message("Draft is incomplete; review it first.", ephemeral=True)
            return
        db = self.bot.db.connection
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                """INSERT INTO tournaments(guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
                   VALUES(?,?,?,?,?,?,'draft',?,?)""",
                (interaction.guild_id, payload["name"], payload["mode"], payload["format"],
                 payload["max_teams"], payload["best_of"], interaction.user.id, utc_now()),
            )
            tournament_id = cursor.lastrowid
            await db.execute(
                """INSERT INTO event_settings(tournament_id,start_at,registration_open_at,registration_close_at,
                   checkin_open_at,checkin_close_at,timezone) VALUES(?,?,?,?,?,?,?)""",
                (tournament_id, payload["start_at"], payload["registration_open_at"],
                 payload["registration_close_at"], payload["checkin_open_at"],
                 payload["checkin_close_at"], payload.get("timezone", "America/New_York")),
            )
            await db.execute("DELETE FROM event_wizard_drafts WHERE guild_id=? AND user_id=?",
                             (interaction.guild_id, interaction.user.id))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "event_wizard.commit", str(tournament_id))
        await interaction.response.send_message(f"Event created with ID `{tournament_id}`.", ephemeral=True)

    @wizard.command(name="cancel", description="Discard your saved event draft.")
    async def cancel(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await self.bot.db.execute("DELETE FROM event_wizard_drafts WHERE guild_id=? AND user_id=?",
                                  (interaction.guild_id, interaction.user.id))
        await interaction.response.send_message("Event draft discarded.", ephemeral=True)

    @tasks.loop(seconds=60)
    async def timing_automation(self):
        try:
            await self._timing_automation_tick()
        except Exception:
            logging.exception(
                "Event timing automation failed; it will retry on the next cycle."
            )

    async def _timing_automation_tick(self):
        now = datetime.now(timezone.utc)
        rows = await self.bot.db.fetchall(
            """SELECT t.id,t.guild_id,t.name,t.status,e.registration_open_at,e.registration_close_at,
                      e.checkin_open_at,e.checkin_close_at,e.start_at
               FROM tournaments t JOIN event_settings e ON e.tournament_id=t.id
               WHERE t.status NOT IN ('completed','cancelled')"""
        )
        for row in rows:
            actions = [
                ("registration_opened", row["registration_open_at"], "open", "registration is now open"),
                ("registration_closed", row["registration_close_at"], "closed", "registration is now closed"),
                ("checkin_opened", row["checkin_open_at"], None, "check-in is now open"),
                ("checkin_closed", row["checkin_close_at"], None, "check-in is now closed"),
                ("event_started", row["start_at"], "live", "the tournament has started"),
            ]
            for action, due_at, new_status, text in actions:
                if not due_at:
                    continue
                due = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
                if due.tzinfo is None:
                    due = due.replace(tzinfo=timezone.utc)
                if due.astimezone(timezone.utc) > now:
                    continue
                existing = await self.bot.db.fetchone(
                    "SELECT 1 FROM automation_state WHERE tournament_id=? AND action=?", (row["id"], action))
                if existing:
                    continue
                if new_status:
                    await self.bot.db.execute("UPDATE tournaments SET status=? WHERE id=?", (new_status, row["id"]))
                await self._deliver_announcement(row, action, text)
                if action.startswith("checkin_"):
                    guild = self.bot.get_guild(row["guild_id"])
                    cog = self.bot.get_cog("CheckinCog")
                    if guild and cog:
                        await cog.refresh_panel(guild, row["id"])
                        if action == "checkin_opened":
                            await cog.notify_competitors(
                                guild,
                                row["id"],
                                actor_id=self.bot.user.id if self.bot.user else 0,
                            )
                        elif action == "checkin_closed":
                            replacement = self.bot.get_cog("ReplacementCog")
                            if replacement:
                                await replacement.release_unchecked_players(
                                    guild,
                                    row["id"],
                                    actor_id=(
                                        self.bot.user.id if self.bot.user else 0
                                    ),
                                )
                                await cog.refresh_panel(guild, row["id"])
                # Completion is recorded only after every required side effect
                # succeeds. A transient failure can therefore retry next cycle.
                await self.bot.db.execute(
                    "INSERT OR IGNORE INTO automation_state(tournament_id,action,executed_at) VALUES(?,?,?)",
                    (row["id"], action, utc_now()))
        await self._retry_failed_announcements()

    async def _deliver_announcement(self, event, action: str, text: str) -> None:
        setting_key = (
            "announcements_channel_id"
            if action == "checkin_opened"
            else (
                "checkin_channel_id"
                if action.startswith("checkin_")
                else "registration_channel_id"
            )
        )
        channel_text = await self.bot.db.get_setting(event["guild_id"], setting_key)
        channel = self.bot.get_channel(int(channel_text)) if channel_text else None
        attempts = 1
        previous = await self.bot.db.fetchone(
            """SELECT attempts,status FROM announcement_deliveries
               WHERE tournament_id=? AND action=?""",
            (event["id"], action))
        # A retry may be finishing a later side effect after the announcement
        # was already delivered. Never post the same lifecycle announcement
        # twice.
        if previous and previous["status"] == "sent":
            return
        if previous:
            attempts = previous["attempts"] + 1
        status, message_id, error = "skipped", None, None
        if channel_text and not channel:
            status = "failed"
            error = "Configured channel is unavailable"
        if channel:
            try:
                if action == "checkin_opened":
                    timing = await self.bot.db.fetchone(
                        """SELECT checkin_close_at,start_at
                           FROM event_settings WHERE tournament_id=?""",
                        (event["id"],),
                    )
                    embed = discord.Embed(
                        title="✅ TOP 25 TOURNAMENT CHECK-IN IS NOW OPEN",
                        description=(
                            "**Check-in is officially open!**\n\n"
                            "All registered players must use the tournament "
                            "check-in panel and select:\n\n"
                            "✅ **Check In** — if you will attend\n"
                            "❌ **Cannot Attend** — if you cannot participate\n\n"
                            "If you cannot attend, your roster spot will enter "
                            "the replacement process."
                        ),
                        color=discord.Color.green(),
                        timestamp=datetime.now(timezone.utc),
                    )
                    embed.add_field(
                        name="⏰ Check-In Closes",
                        value=discord_time(
                            timing["checkin_close_at"] if timing else None
                        ),
                        inline=True,
                    )
                    embed.add_field(
                        name="🏆 Tournament Begins",
                        value=discord_time(timing["start_at"] if timing else None),
                        inline=True,
                    )
                    embed.add_field(
                        name="📋 Player Action Required",
                        value=(
                            "Please check in as soon as possible so captains and "
                            "staff can confirm every roster."
                        ),
                        inline=False,
                    )
                    embed.set_footer(
                        text="Globo Sports • Top 25 Placement Tournament"
                    )
                    message = await channel.send(embed=embed)
                else:
                    message = await channel.send(
                        f"📣 **{event['name']}** — {text}."
                    )
                status, message_id, error = "sent", message.id, None
            except (discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
                error = f"{type(exc).__name__}: {exc}"[:500]
        await self.bot.db.execute(
            """INSERT INTO announcement_deliveries(tournament_id,action,channel_id,message_id,status,attempts,last_error,updated_at)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(tournament_id,action) DO UPDATE SET
               channel_id=excluded.channel_id,message_id=excluded.message_id,status=excluded.status,
               attempts=excluded.attempts,last_error=excluded.last_error,updated_at=excluded.updated_at""",
            (event["id"], action, int(channel_text) if channel_text else None, message_id,
             status, attempts, error, utc_now()))

    async def _retry_failed_announcements(self) -> None:
        labels = {
            "registration_opened": "registration is now open",
            "registration_closed": "registration is now closed",
            "checkin_opened": "check-in is now open",
            "checkin_closed": "check-in is now closed",
            "event_started": "the tournament has started",
        }
        rows = await self.bot.db.fetchall(
            """SELECT d.tournament_id AS id,d.action,d.attempts,t.guild_id,t.name
               FROM announcement_deliveries d
               JOIN tournaments t ON t.id=d.tournament_id
               WHERE d.status='failed' AND d.attempts<5""")
        for row in rows:
            await self._deliver_announcement(row, row["action"], labels.get(row["action"], row["action"]))

    @timing_automation.before_loop
    async def before_timing(self):
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot):
    await bot.add_cog(EventWizardCog(bot))
