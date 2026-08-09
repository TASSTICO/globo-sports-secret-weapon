from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import asyncio
import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now
from visuals import rank_badge


TEAM_BLOCKS = (
    "🟥",
    "🟦",
    "🟨",
    "🟩",
    "🟪",
    "🟧",
)


def parse_event_time(
    value: str | None,
    timezone_name: str,
) -> datetime | None:
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )
    except ValueError:
        return None

    if parsed.tzinfo is None:
        try:
            parsed = parsed.replace(
                tzinfo=ZoneInfo(timezone_name)
            )
        except Exception:
            parsed = parsed.replace(
                tzinfo=timezone.utc
            )

    return parsed


def discord_timestamp(
    value: str | None,
    timezone_name: str,
    style: str = "F",
) -> str:
    parsed = parse_event_time(
        value,
        timezone_name,
    )
    if not parsed:
        return "Not configured"

    return f"<t:{int(parsed.timestamp())}:{style}>"


class CheckinView(discord.ui.View):
    def __init__(
        self,
        cog: "CheckinCog",
        tournament_id: int,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.tournament_id = tournament_id

        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.custom_id = (
                    f"{item.custom_id}:{tournament_id}"
                )

    @discord.ui.button(
        label="Check In",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:checkin:yes",
    )
    async def yes(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.record(
            interaction,
            self.tournament_id,
            "checked_in",
        )

    @discord.ui.button(
        label="Cannot Attend",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="globo:checkin:no",
    )
    async def no(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.record(
            interaction,
            self.tournament_id,
            "cannot_attend",
        )

    @discord.ui.button(
        label="My Status",
        emoji="📊",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:checkin:status",
    )
    async def status(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.my_status(
            interaction,
            self.tournament_id,
        )


class CheckinCog(commands.Cog):
    checkin = app_commands.Group(
        name="checkin",
        description="Tournament attendance and team readiness.",
    )

    def __init__(
        self,
        bot: commands.Bot,
    ) -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM panels
            WHERE panel_type='checkin'
            """
        )

        for row in rows:
            self.bot.add_view(
                CheckinView(
                    self,
                    row["tournament_id"],
                ),
                message_id=row["message_id"],
            )

    async def roster_entry(
        self,
        tournament_id: int,
        user_id: int,
    ):
        return await self.bot.db.fetchone(
            """
            SELECT *
            FROM roster_members
            WHERE tournament_id=?
              AND user_id=?
            LIMIT 1
            """,
            (
                tournament_id,
                user_id,
            ),
        )

    async def registration_entry(
        self,
        tournament_id: int,
        user_id: int,
    ):
        return await self.bot.db.fetchone(
            """
            SELECT *
            FROM registrations
            WHERE tournament_id=?
              AND user_id=?
            LIMIT 1
            """,
            (
                tournament_id,
                user_id,
            ),
        )

    async def is_eligible(
        self,
        tournament_id: int,
        user_id: int,
    ) -> bool:
        rostered = await self.roster_entry(
            tournament_id,
            user_id,
        )
        registered = await self.registration_entry(
            tournament_id,
            user_id,
        )

        return bool(
            rostered
            or (
                registered
                and registered["status"] == "registered"
            )
        )

    async def checkin_is_open(
        self,
        tournament_id: int,
    ) -> tuple[bool, str]:
        settings_row = await self.bot.db.fetchone(
            """
            SELECT *
            FROM event_settings
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        if not settings_row:
            return True, "No check-in window configured."

        timezone_name = (
            settings_row["timezone"]
            or "America/New_York"
        )
        open_at = parse_event_time(
            settings_row["checkin_open_at"],
            timezone_name,
        )
        close_at = parse_event_time(
            settings_row["checkin_close_at"],
            timezone_name,
        )

        now = datetime.now(timezone.utc)

        if open_at and now < open_at.astimezone(timezone.utc):
            return False, (
                "Check-in has not opened yet.\n"
                f"Opens {discord_timestamp(settings_row['checkin_open_at'], timezone_name, 'R')}."
            )

        if close_at and now >= close_at.astimezone(timezone.utc):
            return False, "Check-in is closed."

        return True, "Check-in is open."

    async def substitute_checkin_is_open(
        self,
        tournament_id: int,
        user_id: int,
    ) -> bool:
        """Allow a placed replacement to check in until event kickoff."""
        replacement = await self.bot.db.fetchone(
            """SELECT 1
               FROM roster_members r
               WHERE r.tournament_id=?
                 AND r.user_id=?
                 AND (
                     EXISTS(
                         SELECT 1 FROM roster_openings o
                         WHERE o.tournament_id=r.tournament_id
                           AND o.claimed_by=r.user_id
                           AND o.status='claimed'
                     )
                     OR EXISTS(
                         SELECT 1 FROM replacement_queue q
                         WHERE q.tournament_id=r.tournament_id
                           AND q.user_id=r.user_id
                           AND q.status='placed'
                     )
                 )
               LIMIT 1""",
            (tournament_id, user_id),
        )
        if not replacement:
            return False
        timing = await self.bot.db.fetchone(
            """SELECT start_at,timezone FROM event_settings
               WHERE tournament_id=?""",
            (tournament_id,),
        )
        if not timing or not timing["start_at"]:
            return False
        kickoff = parse_event_time(
            timing["start_at"],
            timing["timezone"] or "America/New_York",
        )
        return bool(
            kickoff
            and datetime.now(timezone.utc) < kickoff.astimezone(timezone.utc)
        )

    async def record(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        status: str,
    ) -> None:
        await interaction.response.defer(
            ephemeral=True,
        )

        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return

        if not await self.is_eligible(
            tournament_id,
            interaction.user.id,
        ):
            await interaction.followup.send(
                (
                    "❌ You are not on an official roster "
                    "or active registration list for this event."
                ),
                ephemeral=True,
            )
            return

        is_open, reason = await self.checkin_is_open(
            tournament_id
        )
        early_withdrawal = (
            status == "cannot_attend"
            and reason.startswith("Check-in has not opened yet.")
        )
        late_substitute = (
            status == "checked_in"
            and reason == "Check-in is closed."
            and await self.substitute_checkin_is_open(
                tournament_id,
                interaction.user.id,
            )
        )
        if not is_open and not early_withdrawal and not late_substitute:
            await interaction.followup.send(
                f"❌ {reason}",
                ephemeral=True,
            )
            return

        await self.bot.db.execute(
            """
            INSERT INTO checkins(
                tournament_id,
                user_id,
                display_name,
                status,
                updated_at
            )
            VALUES(?,?,?,?,?)
            ON CONFLICT(tournament_id,user_id)
            DO UPDATE SET
                display_name=excluded.display_name,
                status=excluded.status,
                updated_at=excluded.updated_at
            """,
            (
                tournament_id,
                interaction.user.id,
                interaction.user.display_name,
                status,
                utc_now(),
            ),
        )
        if status == "cannot_attend":
            replacement_cog = self.bot.get_cog("ReplacementCog")
            if replacement_cog:
                await replacement_cog.offer_backout_spot(interaction, tournament_id)

        role_id = await self.bot.db.get_setting(
            interaction.guild_id,
            "competitor_role_id",
        )

        if (
            role_id
            and isinstance(
                interaction.user,
                discord.Member,
            )
        ):
            role = interaction.guild.get_role(
                int(role_id)
            )

            if role:
                try:
                    if status == "checked_in":
                        await interaction.user.add_roles(
                            role,
                            reason="Tournament check-in",
                        )
                    elif role in interaction.user.roles:
                        await interaction.user.remove_roles(
                            role,
                            reason="Player cannot attend",
                        )
                except discord.Forbidden:
                    pass

        await self.refresh_panel(
            interaction.guild,
            tournament_id,
        )

        await interaction.followup.send(
            (
                "✅ You are checked in and ready."
                if status == "checked_in"
                else "❌ You are marked as unable to attend."
            ),
            ephemeral=True,
        )

    async def my_status(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        dm_fallback = False
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.NotFound:
            # Discord occasionally expires a component interaction while its
            # webhook is rate-limited. Preserve the private response via DM.
            dm_fallback = True
        except discord.HTTPException:
            dm_fallback = True

        await self._send_status_popup(interaction, tournament_id, dm_fallback=dm_fallback)
        return

        row = await self.bot.db.fetchone(
            """
            SELECT *
            FROM checkins
            WHERE tournament_id=?
              AND user_id=?
            """,
            (
                tournament_id,
                interaction.user.id,
            ),
        )

        status = (
            row["status"]
            if row
            else "no_response"
        )

        labels = {
            "checked_in": "✅ Checked In",
            "cannot_attend": "❌ Cannot Attend",
            "no_response": "⚪ No Response",
        }

        await interaction.followup.send(
            (
                f"📊 **Your Check-In Status**\n"
                f"{labels.get(status, status)}"
            ),
            ephemeral=True,
        )

    async def _send_status_popup(self, interaction: discord.Interaction, tournament_id: int,
                                 *, dm_fallback: bool = False) -> None:
        tournament = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        if not tournament:
            if dm_fallback:
                try:
                    await interaction.user.send("Globo Sports: event not found.")
                except discord.HTTPException:
                    pass
            else:
                await interaction.followup.send("Event not found.", ephemeral=True)
            return
        attendance = await self.bot.db.fetchone(
            "SELECT status,updated_at FROM checkins WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        roster = await self.bot.db.fetchone(
            """SELECT r.id,r.position,r.is_sub,t.id team_id,t.name team_name,t.emoji team_emoji
               FROM roster_members r JOIN teams t ON t.id=r.team_id
               WHERE r.tournament_id=? AND r.user_id=? LIMIT 1""",
            (tournament_id, interaction.user.id),
        )
        timing = await self.bot.db.fetchone(
            "SELECT * FROM event_settings WHERE tournament_id=?", (tournament_id,))
        opening = await self.bot.db.fetchone(
            """SELECT o.status,t.name team_name FROM roster_openings o JOIN teams t ON t.id=o.team_id
               WHERE o.tournament_id=? AND o.absent_user_id=? ORDER BY o.id DESC LIMIT 1""",
            (tournament_id, interaction.user.id),
        )
        profile = await self.bot.db.fetchone(
            "SELECT * FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, interaction.user.id),
        )
        rank = await self.bot.db.fetchone(
            """SELECT rank_number FROM placement_rankings WHERE user_id=? AND rank_number IS NOT NULL
               ORDER BY generated_at DESC LIMIT 1""",
            (interaction.user.id,),
        )
        player_cog = self.bot.get_cog("PlayerCog")
        roles = await player_cog.role_summary(interaction.user) if player_cog else {
            "position": [], "playstyle": [], "ego": [], "primary_strength": []
        }
        status = attendance["status"] if attendance else "no_response"
        labels = {
            "checked_in": "✅ Checked In — Ready to Play",
            "cannot_attend": "❌ Cannot Attend — Withdrawal Recorded",
            "no_response": "⚪ No Response Yet",
        }
        colors = {
            "checked_in": discord.Color.green(),
            "cannot_attend": discord.Color.red(),
            "no_response": discord.Color.from_rgb(245, 183, 39),
        }
        embed = discord.Embed(
            title="📊 My Tournament Status",
            description=f"### {labels.get(status, status)}\n**{tournament['name']}**",
            color=colors.get(status, discord.Color.gold()),
        )
        embed.add_field(name="Event", value=f"ID `{tournament_id}` • {tournament['mode']} • {tournament['status'].upper()}")
        if roster:
            role = "Substitute" if roster["is_sub"] else "Starter"
            registered_position = (
                await player_cog.registered_position(interaction.user)
                if player_cog else None
            )
            position = player_cog.position_label(registered_position)
            if registered_position and roster["position"] != registered_position:
                await self.bot.db.execute(
                    "UPDATE roster_members SET position=? WHERE id=?",
                    (registered_position, roster["id"]),
                )
            embed.add_field(
                name="Team Assignment",
                value=f"{roster['team_emoji']} **{roster['team_name']}**\n{role} • {position}",
            )
        else:
            embed.add_field(name="Team Assignment", value="Not currently rostered")
        if timing:
            timezone_name = timing["timezone"] or "America/New_York"
            embed.add_field(
                name="Schedule",
                value=(
                    f"Check-in opens {discord_timestamp(timing['checkin_open_at'], timezone_name, 'R')}\n"
                    f"Check-in closes {discord_timestamp(timing['checkin_close_at'], timezone_name, 'R')}\n"
                    f"Tournament starts {discord_timestamp(timing['start_at'], timezone_name, 'R')}"
                ),
                inline=False,
            )
        if status == "cannot_attend":
            replacement = "No public opening posted yet"
            if opening:
                replacement = "Open for verified players" if opening["status"] == "open" else "Replacement spot claimed"
            embed.add_field(name="Replacement Status", value=replacement, inline=False)
        embed.add_field(
            name="🪪 Player Card",
            value=(
                f"**{profile['rematch_name'] or interaction.user.display_name}**\n"
                f"[Open Full Player Card]({profile['player_card_url']})"
                if profile and profile["player_card_url"]
                else f"**{interaction.user.display_name}**\nNo linked player-card image"
            ),
            inline=False,
        )
        embed.add_field(
            name="📍 Position",
            value=player_cog.position_label(
                await player_cog.registered_position(interaction.user)
            ) if player_cog else "⚠️ Position not selected",
        )
        embed.add_field(name="🔥 Playstyle", value=", ".join(roles["playstyle"]) or "Not set")
        embed.add_field(name="🧠 Ego", value=", ".join(roles["ego"]) or "Not set")
        embed.add_field(name="⭐ Primary Strength", value=", ".join(roles["primary_strength"]) or "Not set")
        embed.add_field(
            name="🏆 Current Rank",
            value=rank_badge(rank["rank_number"] if rank else None),
        )
        if profile and profile["player_card_url"]:
            embed.set_image(url=profile["player_card_url"])
        embed.set_footer(text="Private status • Only you can see this popup • Globo Sports")
        if dm_fallback:
            try:
                embed.description = (embed.description or "") + "\n\n*Discord expired the popup, so this was sent privately.*"
                await interaction.user.send(embed=embed)
            except discord.HTTPException:
                pass
        else:
            try:
                await interaction.followup.send(embed=embed, ephemeral=True)
            except discord.NotFound:
                try:
                    await interaction.user.send(embed=embed)
                except discord.HTTPException:
                    pass

    async def build_embed(
        self,
        tournament_id: int,
    ) -> discord.Embed:
        tournament = await self.bot.db.fetchone(
            """
            SELECT *
            FROM tournaments
            WHERE id=?
            """,
            (tournament_id,),
        )

        if not tournament:
            raise ValueError("Tournament not found.")

        settings_row = await self.bot.db.fetchone(
            """
            SELECT *
            FROM event_settings
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        timezone_name = (
            settings_row["timezone"]
            if settings_row
            else "America/New_York"
        ) or "America/New_York"

        roster_rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM roster_members
            WHERE tournament_id=?
              AND is_sub=0
            ORDER BY team_id,id
            """,
            (tournament_id,),
        )

        registration_rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM registrations
            WHERE tournament_id=?
              AND status='registered'
            """,
            (tournament_id,),
        )

        check_rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM checkins
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        check_status = {
            row["user_id"]: row["status"]
            for row in check_rows
        }

        official_user_ids = {
            row["user_id"]
            for row in roster_rows
            if row["user_id"] is not None
        }

        # Registration-only players remain visible for events
        # that have not assigned teams yet.
        official_user_ids.update(
            row["user_id"]
            for row in registration_rows
        )

        checked_count = sum(
            1
            for user_id in official_user_ids
            if check_status.get(user_id) == "checked_in"
        )
        unavailable_count = sum(
            1
            for user_id in official_user_ids
            if check_status.get(user_id) == "cannot_attend"
        )
        released_count = sum(
            1
            for user_id in official_user_ids
            if check_status.get(user_id) == "no_response_released"
        )

        is_open, _ = await self.checkin_is_open(
            tournament_id
        )

        if settings_row:
            close_at = parse_event_time(
                settings_row["checkin_close_at"],
                timezone_name,
            )
            open_at = parse_event_time(
                settings_row["checkin_open_at"],
                timezone_name,
            )
            now = datetime.now(timezone.utc)

            if close_at and now >= close_at.astimezone(timezone.utc):
                panel_status = "🔴 CLOSED"
            elif open_at and now < open_at.astimezone(timezone.utc):
                panel_status = "🟡 SCHEDULED"
            elif is_open:
                panel_status = "🟢 OPEN"
            else:
                panel_status = "🔴 CLOSED"
        else:
            panel_status = "🟢 OPEN"

        embed = discord.Embed(
            title="🏆 TOP 25 TOURNAMENT — CHECK-IN",
            description=(
                "React below using the buttons to confirm attendance.\n\n"
                "✅ **Check In** — I will be there.\n"
                "❌ **Cannot Attend** — I cannot attend.\n\n"
                "Only players on an official tournament roster "
                "can check in.\n"
                "🔄 Replacement players may check in after the deadline "
                "until tournament kickoff."
            ),
            color=discord.Color.gold(),
        )

        embed.add_field(
            name="Status",
            value=panel_status,
            inline=True,
        )
        embed.add_field(
            name="Checked In",
            value=(
                f"**{checked_count}/{len(official_user_ids)}**"
            ),
            inline=True,
        )
        embed.add_field(
            name="Cannot Attend",
            value=f"**{unavailable_count}**",
            inline=True,
        )
        embed.add_field(
            name="Spot Released",
            value=f"**{released_count}**",
            inline=True,
        )

        if settings_row:
            embed.add_field(
                name="Check-In Opens",
                value=discord_timestamp(
                    settings_row["checkin_open_at"],
                    timezone_name,
                    "F",
                ),
                inline=False,
            )
            embed.add_field(
                name="Check-In Closes",
                value=discord_timestamp(
                    settings_row["checkin_close_at"],
                    timezone_name,
                    "F",
                ),
                inline=False,
            )
            embed.add_field(
                name="Tournament Begins",
                value=discord_timestamp(
                    settings_row["start_at"],
                    timezone_name,
                    "F",
                ),
                inline=False,
            )

        teams = await self.bot.db.fetchall(
            """
            SELECT *
            FROM teams
            WHERE tournament_id=?
            ORDER BY id
            """,
            (tournament_id,),
        )

        roster_by_team: dict[int, list] = {}
        for row in roster_rows:
            roster_by_team.setdefault(
                row["team_id"],
                [],
            ).append(row)

        for index, team in enumerate(teams):
            team_roster = roster_by_team.get(
                team["id"],
                [],
            )

            team_checked = sum(
                1
                for player in team_roster
                if (
                    player["user_id"] is not None
                    and check_status.get(
                        player["user_id"]
                    ) == "checked_in"
                )
            )

            emoji = (
                team["emoji"]
                or (
                    TEAM_BLOCKS[index]
                    if index < len(TEAM_BLOCKS)
                    else "⚽"
                )
            )

            player_lines = []
            for player in team_roster:
                player_status = (
                    check_status.get(player["user_id"])
                    if player["user_id"] is not None
                    else None
                )
                status_emoji = {
                    "checked_in": "✅",
                    "cannot_attend": "❌",
                    "no_response_released": "⚠️",
                }.get(player_status, "⏳")
                player_lines.append(
                    f"{status_emoji} {player['display_name']}"
                )

            embed.add_field(
                name=(
                    f"{emoji} {team['name']} "
                    f"— {team_checked}/{len(team_roster)}"
                ),
                value=(
                    "\n".join(player_lines)[:1024]
                    or "No players assigned."
                ),
                inline=True,
            )

        if teams:
            embed.add_field(
                name="Status Key",
                value=(
                    "✅ Checked In\n"
                    "❌ Cannot Attend\n"
                    "⚠️ No Response — Spot Released\n"
                    "⏳ No Response"
                ),
                inline=False,
            )
        else:
            embed.add_field(
                name="Team Check-Ins",
                value="No teams have been created.",
                inline=False,
            )

        embed.set_footer(
            text=(
                f"Globo Sports • {tournament['name']} "
                f"• Event ID {tournament_id}"
            )
        )

        return embed

    async def refresh_panel(
        self,
        guild: discord.Guild,
        tournament_id: int,
    ) -> None:
        panel = await self.bot.db.fetchone(
            """
            SELECT *
            FROM panels
            WHERE tournament_id=?
              AND panel_type='checkin'
            """,
            (tournament_id,),
        )

        if not panel:
            return

        channel = guild.get_channel(
            panel["channel_id"]
        )

        if not isinstance(
            channel,
            discord.TextChannel,
        ):
            return

        try:
            message = await channel.fetch_message(
                panel["message_id"]
            )
            await message.edit(
                embed=await self.build_embed(
                    tournament_id
                ),
                view=CheckinView(
                    self,
                    tournament_id,
                ),
            )
        except discord.HTTPException:
            return

    async def notify_competitors(
        self,
        guild: discord.Guild,
        tournament_id: int,
        *,
        force: bool = False,
        actor_id: int = 0,
    ) -> tuple[int, int, int, str]:
        """Privately deliver the saved check-in panel to every competitor."""
        action = "checkin_dm_notified"
        already_sent = await self.bot.db.fetchone(
            """SELECT 1 FROM automation_state
               WHERE tournament_id=? AND action=?""",
            (tournament_id, action),
        )
        if already_sent and not force:
            return 0, 0, 0, "already_sent"

        panel = await self.bot.db.fetchone(
            """SELECT channel_id,message_id FROM panels
               WHERE tournament_id=? AND panel_type='checkin'""",
            (tournament_id,),
        )
        tournament = await self.bot.db.fetchone(
            "SELECT name FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        if not panel or not tournament:
            return 0, 0, 0, "panel_missing"

        timing = await self.bot.db.fetchone(
            """SELECT checkin_close_at,timezone FROM event_settings
               WHERE tournament_id=?""",
            (tournament_id,),
        )
        rows = await self.bot.db.fetchall(
            """SELECT user_id FROM roster_members r
               WHERE r.tournament_id=? AND r.user_id IS NOT NULL
               UNION
               SELECT user_id FROM registrations
               WHERE tournament_id=? AND status='registered'""",
            (tournament_id, tournament_id),
        )
        all_user_ids = {row["user_id"] for row in rows if row["user_id"]}
        responded_rows = await self.bot.db.fetchall(
            """SELECT user_id FROM checkins
               WHERE tournament_id=?
                 AND status IN (
                     'checked_in','cannot_attend','no_response_released'
                 )""",
            (tournament_id,),
        )
        responded_ids = {
            row["user_id"] for row in responded_rows if row["user_id"]
        }
        user_ids = sorted(all_user_ids - responded_ids)
        skipped = len(all_user_ids & responded_ids)
        panel_url = (
            f"https://discord.com/channels/{guild.id}/"
            f"{panel['channel_id']}/{panel['message_id']}"
        )
        close_value = "See the check-in panel for the deadline."
        if timing and timing["checkin_close_at"]:
            close_value = discord_timestamp(
                timing["checkin_close_at"],
                timing["timezone"] or "America/New_York",
                "F",
            )

        delivered = 0
        failed = 0
        for user_id in user_ids:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    failed += 1
                    continue
            embed = discord.Embed(
                title="✅ Tournament Check-In Is Open",
                description=(
                    f"**{tournament['name']}** is ready for your response.\n\n"
                    "Choose **Check In** if you will attend, or "
                    "**Cannot Attend** if you need to release your roster spot."
                ),
                color=discord.Color.green(),
            )
            embed.add_field(
                name="⏰ Check-In Closes",
                value=close_value,
                inline=False,
            )
            embed.add_field(
                name="📋 Your Check-In Panel",
                value=f"[Open the official check-in panel]({panel_url})",
                inline=False,
            )
            embed.set_footer(
                text="Globo Sports • This private reminder was sent to competitors"
            )
            try:
                await self.bot.db.send_player_dm(member, embed=embed)
                delivered += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1
            await asyncio.sleep(0.15)

        await self.bot.db.execute(
            """INSERT OR REPLACE INTO automation_state(
                   tournament_id,action,executed_at
               ) VALUES(?,?,?)""",
            (tournament_id, action, utc_now()),
        )
        await self.bot.db.audit(
            guild.id,
            actor_id,
            "checkin.notify_competitors",
            (
                f"event={tournament_id}; delivered={delivered}; "
                f"failed={failed}; skipped_responded={skipped}; "
                f"pending_total={len(user_ids)}"
            ),
        )
        return delivered, failed, skipped, "sent"

    @checkin.command(
        name="post",
        description="Post the premium live check-in panel.",
    )
    async def post(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        try:
            embed = await self.build_embed(
                tournament_id
            )
        except ValueError:
            await interaction.followup.send(
                "❌ Tournament not found.",
                ephemeral=True,
            )
            return

        previous = await self.bot.db.fetchone(
            """
            SELECT *
            FROM panels
            WHERE tournament_id=?
              AND panel_type='checkin'
            """,
            (tournament_id,),
        )

        if previous:
            old_channel = interaction.guild.get_channel(
                previous["channel_id"]
            )
            if isinstance(
                old_channel,
                discord.TextChannel,
            ):
                try:
                    old_message = await old_channel.fetch_message(
                        previous["message_id"]
                    )
                    await old_message.delete()
                except discord.HTTPException:
                    pass

        message = await channel.send(
            embed=embed,
            view=CheckinView(
                self,
                tournament_id,
            ),
        )

        await self.bot.db.execute(
            """
            INSERT INTO panels(
                tournament_id,
                panel_type,
                channel_id,
                message_id
            )
            VALUES(?,'checkin',?,?)
            ON CONFLICT(tournament_id,panel_type)
            DO UPDATE SET
                channel_id=excluded.channel_id,
                message_id=excluded.message_id
            """,
            (
                tournament_id,
                channel.id,
                message.id,
            ),
        )

        self.bot.add_view(
            CheckinView(
                self,
                tournament_id,
            ),
            message_id=message.id,
        )

        await interaction.followup.send(
            f"✅ Premium check-in panel posted in {channel.mention}.",
            ephemeral=True,
        )

    @checkin.command(
        name="refresh",
        description="Refresh the live check-in panel.",
    )
    async def refresh(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        await self.refresh_panel(
            interaction.guild,
            tournament_id,
        )

        await interaction.followup.send(
            "✅ Check-in panel refreshed.",
            ephemeral=True,
        )

    @checkin.command(
        name="notify",
        description="Privately send every competitor the check-in panel link.",
    )
    async def notify(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        delivered, failed, skipped, status = await self.notify_competitors(
            interaction.guild,
            tournament_id,
            # Staff may run this command repeatedly; only No Response players
            # are selected on each run.
            force=True,
            actor_id=interaction.user.id,
        )
        if status == "panel_missing":
            await interaction.followup.send(
                "❌ No saved check-in panel was found for that event.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            (
                "✅ **Private check-in reminders completed**\n"
                f"Delivered: **{delivered}**\n"
                f"Could not DM: **{failed}**\n\n"
                f"Already responded and skipped: **{skipped}**\n\n"
                "Players who block server DMs must use the public check-in panel."
            ),
            ephemeral=True,
        )

    @checkin.command(
        name="release-unconfirmed",
        description="Release roster spots that received no check-in response.",
    )
    async def release_unconfirmed(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        is_open, reason = await self.checkin_is_open(tournament_id)
        if is_open or reason != "Check-in is closed.":
            await interaction.response.send_message(
                "❌ This can only run after the configured check-in deadline.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        replacement = self.bot.get_cog("ReplacementCog")
        if not replacement:
            await interaction.followup.send(
                "❌ The replacement system is unavailable.",
                ephemeral=True,
            )
            return
        released, skipped = await replacement.release_unchecked_players(
            interaction.guild,
            tournament_id,
            actor_id=interaction.user.id,
        )
        await self.refresh_panel(interaction.guild, tournament_id)
        await interaction.followup.send(
            (
                "✅ **Unconfirmed roster release completed**\n"
                f"Newly released: **{released}**\n"
                f"Already handled: **{skipped}**\n\n"
                "Priority offers and public openings were posted automatically."
            ),
            ephemeral=True,
        )

    @checkin.command(
        name="report",
        description="Show the commissioner attendance report.",
    )
    async def report(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        roster = await self.bot.db.fetchall(
            """
            SELECT *
            FROM roster_members
            WHERE tournament_id=?
              AND is_sub=0
            ORDER BY team_id,id
            """,
            (tournament_id,),
        )
        checks = await self.bot.db.fetchall(
            """
            SELECT *
            FROM checkins
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        status = {
            row["user_id"]: row["status"]
            for row in checks
        }

        checked = []
        declined = []
        missing = []

        for row in roster:
            user_id = row["user_id"]
            mention = (
                f"<@{user_id}>"
                if user_id
                else row["display_name"]
            )

            if (
                user_id
                and status.get(user_id) == "checked_in"
            ):
                checked.append(f"✅ {mention}")
            elif (
                user_id
                and status.get(user_id) == "cannot_attend"
            ):
                declined.append(f"❌ {mention}")
            else:
                missing.append(f"⚠️ {mention}")

        embed = discord.Embed(
            title="📋 TOP 25 CHECK-IN REPORT",
            color=discord.Color.gold(),
        )
        embed.add_field(
            name=f"Checked In ({len(checked)})",
            value=(
                "\n".join(checked)[:1024]
                or "None"
            ),
            inline=False,
        )
        embed.add_field(
            name=f"Cannot Attend ({len(declined)})",
            value=(
                "\n".join(declined)[:1024]
                or "None"
            ),
            inline=False,
        )
        embed.add_field(
            name=f"No Response ({len(missing)})",
            value=(
                "\n".join(missing)[:1024]
                or "None"
            ),
            inline=False,
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )


async def setup(
    bot: commands.Bot,
) -> None:
    await bot.add_cog(CheckinCog(bot))
