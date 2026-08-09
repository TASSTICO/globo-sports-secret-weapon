from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_commissioner, require_staff, serialized
from database import utc_now


EASTERN = "America/New_York"
DATE_HELP = "Use YYYY-MM-DD HH:MM in America/New_York."
DEFAULT_SIGNUP_CLOSE = "2026-08-20 21:00"
DEFAULT_IDENTITY_DEADLINE = "2026-08-21 21:00"
DEFAULT_DRAFT_TIME = "2026-08-22 21:00"
DEFAULT_LEAGUE_NIGHT_ONE = "2026-08-28 21:30"
DEFAULT_LEAGUE_NIGHT_TWO = "2026-09-04 21:30"
DEFAULT_SEMIFINAL = "2026-09-11 21:30"
DEFAULT_FINAL = "2026-09-18 21:30"
TEAM_EMOJIS = ("A", "B", "C", "D", "E", "F", "G", "H")
TEAM_LABELS = (
    "Team A",
    "Team B",
    "Team C",
    "Team D",
    "Team E",
    "Team F",
    "Team G",
    "Team H",
)


def parse_eastern(value: str) -> str:
    parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M")
    return parsed.replace(tzinfo=ZoneInfo(EASTERN)).isoformat(timespec="seconds")


def discord_time(value: str | None, style: str = "F") -> str:
    if not value:
        return "Not scheduled"
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return f"<t:{int(parsed.timestamp())}:{style}>"


def build_snake_order(team_ids: list[int], rounds: int) -> list[int]:
    order: list[int] = []
    for round_index in range(rounds):
        if round_index % 2 == 0:
            order.extend(team_ids)
        else:
            order.extend(reversed(team_ids))
    return order


@dataclass(frozen=True)
class DraftWindow:
    signup_close: str = DEFAULT_SIGNUP_CLOSE
    identity_deadline: str = DEFAULT_IDENTITY_DEADLINE
    draft_time: str = DEFAULT_DRAFT_TIME
    league_night_one: str = DEFAULT_LEAGUE_NIGHT_ONE
    league_night_two: str = DEFAULT_LEAGUE_NIGHT_TWO
    semifinal: str = DEFAULT_SEMIFINAL
    final: str = DEFAULT_FINAL


class CaptainApplicationModal(discord.ui.Modal, title="Captain Application"):
    motivation = discord.ui.TextInput(
        label="Why do you want to captain?",
        max_length=300,
    )
    availability = discord.ui.TextInput(
        label="Confirm every event date you can attend",
        style=discord.TextStyle.paragraph,
        max_length=400,
    )
    experience = discord.ui.TextInput(
        label="Leadership or competitive experience",
        style=discord.TextStyle.paragraph,
        max_length=400,
    )
    reliability = discord.ui.TextInput(
        label="Confirm reliability and conduct standards",
        style=discord.TextStyle.paragraph,
        max_length=300,
    )

    def __init__(self, cog: "DraftLeagueCog", tournament_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.tournament_id = tournament_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.submit_captain_application(
            interaction=interaction,
            tournament_id=self.tournament_id,
            motivation=str(self.motivation).strip(),
            availability=str(self.availability).strip(),
            experience=str(self.experience).strip(),
            reliability=str(self.reliability).strip(),
        )


class TeamIdentityModal(discord.ui.Modal, title="Submit Team Identity"):
    team_name = discord.ui.TextInput(label="Team name", max_length=50)
    mascot = discord.ui.TextInput(label="Mascot", max_length=40)
    team_code = discord.ui.TextInput(label="Short team code", max_length=8)
    logo_url = discord.ui.TextInput(
        label="Logo image URL (optional)",
        required=False,
        max_length=300,
    )
    colors = discord.ui.TextInput(
        label="Primary and secondary colors",
        placeholder="Example: Red / Black",
        required=False,
        max_length=60,
    )

    def __init__(self, cog: "DraftLeagueCog", guild_id: int, tournament_id: int) -> None:
        super().__init__()
        self.cog = cog
        self.guild_id = guild_id
        self.tournament_id = tournament_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.submit_team_identity(
            interaction=interaction,
            guild_id=self.guild_id,
            tournament_id=self.tournament_id,
            team_name=str(self.team_name).strip(),
            mascot=str(self.mascot).strip(),
            team_code=str(self.team_code).strip().upper(),
            logo_url=str(self.logo_url).strip(),
            colors=str(self.colors).strip(),
        )


class TeamIdentityPromptView(discord.ui.View):
    def __init__(self, cog: "DraftLeagueCog", guild_id: int, tournament_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = guild_id
        self.tournament_id = tournament_id

    @discord.ui.button(
        label="Submit Team Identity",
        style=discord.ButtonStyle.primary,
        custom_id="globo:draft_league:team_identity",
    )
    async def submit_identity(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(
            TeamIdentityModal(self.cog, self.guild_id, self.tournament_id)
        )


class DraftPickUserSelect(discord.ui.UserSelect):
    def __init__(self, cog: "DraftLeagueCog", guild_id: int, tournament_id: int) -> None:
        super().__init__(
            placeholder="Search and choose the player you want to draft",
            min_values=1,
            max_values=1,
        )
        self.cog = cog
        self.guild_id = guild_id
        self.tournament_id = tournament_id

    async def callback(self, interaction: discord.Interaction) -> None:
        target = self.values[0]
        member = target if isinstance(target, discord.Member) else None
        if member is None:
            guild = self.cog.bot.get_guild(self.guild_id)
            if guild is not None:
                member = guild.get_member(int(target.id))
                if member is None:
                    try:
                        member = await guild.fetch_member(int(target.id))
                    except discord.HTTPException:
                        member = None
        if member is None:
            await interaction.response.send_message(
                "That selection did not resolve to a server member.",
                ephemeral=True,
            )
            return
        await self.cog.handle_draft_pick(interaction, self.tournament_id, member)


class DraftCaptainPickView(discord.ui.View):
    def __init__(self, cog: "DraftLeagueCog", guild_id: int, tournament_id: int) -> None:
        super().__init__(timeout=900)
        self.add_item(DraftPickUserSelect(cog, guild_id, tournament_id))


class SnakeDraftSignupView(discord.ui.View):
    def __init__(self, cog: "DraftLeagueCog", tournament_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.tournament_id = tournament_id
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.custom_id = f"{child.custom_id}:{tournament_id}"

    @discord.ui.button(
        label="Join Player Pool",
        style=discord.ButtonStyle.success,
        custom_id="globo:draftleague:join",
    )
    async def join_pool(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.register_player(interaction, self.tournament_id)

    @discord.ui.button(
        label="Join Captain Pool",
        style=discord.ButtonStyle.primary,
        custom_id="globo:draftleague:captain",
    )
    async def apply_captain(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.open_captain_application(interaction, self.tournament_id)

    @discord.ui.button(
        label="Withdraw",
        style=discord.ButtonStyle.danger,
        custom_id="globo:draftleague:withdraw",
    )
    async def withdraw(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.withdraw_player(interaction, self.tournament_id)

    @discord.ui.button(
        label="My Entry",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:draftleague:entry",
    )
    async def my_entry(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.show_entry(interaction, self.tournament_id)

    @discord.ui.button(
        label="View All Signups",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:draftleague:signup_list",
    )
    async def view_all_signups(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        await self.cog.show_signup_list(interaction, self.tournament_id)


class DraftLeagueCog(commands.Cog):
    draft_league = app_commands.Group(
        name="draft-league",
        description="5v5 snake draft league control.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._draft_lock = asyncio.Lock()
        self._registration_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        try:
            rows = await self.bot.db.fetchall(
                "SELECT tournament_id,signup_message_id FROM draft_event_settings WHERE signup_message_id IS NOT NULL"
            )
        except sqlite3.OperationalError:
            logging.warning(
                "Draft league schema missing during cog load; attempting automatic recovery."
            )
            try:
                await self.bot.db._ensure_snake_draft_schema_recovery()
                rows = await self.bot.db.fetchall(
                    "SELECT tournament_id,signup_message_id FROM draft_event_settings WHERE signup_message_id IS NOT NULL"
                )
            except sqlite3.OperationalError:
                logging.exception(
                    "Draft league schema recovery failed during cog load."
                )
                return
        for row in rows:
            tournament_id = int(row["tournament_id"])
            message_id = int(row["signup_message_id"])
            self.bot.add_view(
                SnakeDraftSignupView(self, tournament_id),
                message_id=message_id,
            )
            # The stored Discord message can outlive a database repair that
            # assigns the event a new production ID. Refreshing the existing
            # message rewrites its component IDs and prevents silent button
            # timeouts without creating another signup post.
            asyncio.create_task(
                self._refresh_signup_message_after_ready(tournament_id, message_id)
            )

    async def _refresh_signup_message_after_ready(
        self,
        tournament_id: int,
        message_id: int,
    ) -> None:
        try:
            await self.bot.wait_until_ready()
            settings_row = await self._settings(tournament_id)
            if settings_row is None:
                return
            channel_id = int(settings_row["signup_channel_id"] or 0)
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                return
            message = await channel.fetch_message(message_id)
            view = SnakeDraftSignupView(self, tournament_id)
            await message.edit(
                embed=await self._signup_embed_clean(tournament_id, settings_row),
                view=view,
            )
            self.bot.add_view(view, message_id=message.id)
            logging.info(
                "Draft signup panel %s synchronized to Event ID %s.",
                message_id,
                tournament_id,
            )
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            logging.exception(
                "Could not synchronize draft signup panel %s for Event ID %s.",
                message_id,
                tournament_id,
            )

    async def _player_position(self, guild_id: int, user_id: int) -> str | None:
        row = await self.bot.db.fetchone(
            """SELECT position FROM player_card_details
               WHERE guild_id=? AND user_id=?""",
            (guild_id, user_id),
        )
        if row and row["position"]:
            return str(row["position"])
        guild = self.bot.get_guild(guild_id)
        if guild is not None:
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.HTTPException:
                    member = None
            if member is not None:
                player_cog = self.bot.get_cog("PlayerCog")
                if player_cog and hasattr(player_cog, "registered_position"):
                    try:
                        live_position = await player_cog.registered_position(member)
                    except Exception:
                        live_position = None
                    if live_position:
                        return str(live_position)
        profile = await self.bot.db.fetchone(
            """SELECT preferred_positions FROM replacement_queue
               WHERE guild_id=? AND user_id=?
               ORDER BY id DESC LIMIT 1""",
            (guild_id, user_id),
        )
        if profile and profile["preferred_positions"]:
            return str(profile["preferred_positions"]).split(",")[0].strip()
        return None

    async def _require_cardholder(self, interaction: discord.Interaction) -> bool:
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if onboarding and not await onboarding.require_competition_eligibility(interaction):
            return False
        return True

    async def _has_linked_player_card(self, member: discord.Member) -> bool:
        row = await self.bot.db.fetchone(
            """SELECT p.card_message_url,p.player_card_url,
                      d.position,d.ego,d.playstyle,d.primary_strength
               FROM player_profiles p
               LEFT JOIN player_card_details d
                 ON d.guild_id=p.guild_id AND d.user_id=p.user_id
               WHERE p.guild_id=? AND p.user_id=?""",
            (member.guild.id, member.id),
        )
        if not row:
            return False
        # Draft access should honor any already-published player card, even if
        # its structured metadata is still being backfilled behind the scenes.
        return bool(row["card_message_url"] or row["player_card_url"])

    def _has_competition_access_roles(self, member: discord.Member) -> bool:
        from cogs.setup import normalize

        role_names = {normalize(role.name) for role in member.roles}
        has_verified = "verified player" in role_names
        has_cardholder = bool(
            {"cardholder", "player cardholder"} & role_names
        )
        return has_verified and has_cardholder

    async def _interaction_member(
        self,
        interaction: discord.Interaction,
    ) -> discord.Member | None:
        if isinstance(interaction.user, discord.Member):
            return interaction.user
        guild = interaction.guild
        if guild is None:
            return None
        member = guild.get_member(interaction.user.id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(interaction.user.id)
        except discord.HTTPException:
            return None

    async def _require_draft_player_identity(
        self,
        interaction: discord.Interaction,
        *,
        allow_linked_card_bypass: bool = False,
    ) -> bool:
        member = await self._interaction_member(interaction)
        if member is None:
            return False
        if allow_linked_card_bypass:
            if (
                await self._has_linked_player_card(member)
                or self._has_competition_access_roles(member)
            ):
                return True
            onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
            if onboarding and hasattr(onboarding, "competition_eligibility"):
                try:
                    eligibility = await onboarding.competition_eligibility(member)
                except Exception:
                    eligibility = None
                if eligibility and (
                    eligibility.get("eligible") or eligibility.get("legacy_verified")
                ):
                    return True
        return await self._require_cardholder(interaction)

    async def _settings(self, tournament_id: int):
        return await self.bot.db.fetchone(
            "SELECT * FROM draft_event_settings WHERE tournament_id=?",
            (tournament_id,),
        )

    async def _resolve_settings(self, tournament_id: int):
        exact = await self._settings(tournament_id)
        if exact:
            return exact
        rows = await self.bot.db.fetchall(
            """SELECT * FROM draft_event_settings
               WHERE draft_status IN (
                   'signup',
                   'captain_review',
                   'captains_finalized',
                   'draft_ready',
                   'draft_live'
               )
               ORDER BY updated_at DESC, created_at DESC, tournament_id DESC"""
        )
        if rows:
            if len(rows) > 1:
                logging.warning(
                    "Draft league fallback resolved stale tournament id %s to newest active draft event %s among %s active rows.",
                    tournament_id,
                    rows[0]["tournament_id"],
                    len(rows),
                )
            return rows[0]
        return None

    async def _draft_exists(self, tournament_id: int) -> bool:
        return await self._resolve_settings(tournament_id) is not None

    async def _event(self, guild_id: int, tournament_id: int):
        return await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, guild_id),
        )

    async def _pool_count(self, tournament_id: int) -> int:
        row = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM event_draft_pool
               WHERE tournament_id=?""",
            (tournament_id,),
        )
        return int(row["total"] or 0)

    async def _draft_pool_rows(self, tournament_id: int):
        return await self.bot.db.fetchall(
            """SELECT p.*,r.status registration_status
               FROM event_draft_pool p
               LEFT JOIN registrations r
                 ON r.tournament_id=p.tournament_id AND r.user_id=p.user_id
               WHERE p.tournament_id=?
               ORDER BY p.added_at ASC,p.user_id ASC""",
            (tournament_id,),
        )

    async def _captain_application(self, tournament_id: int, user_id: int):
        return await self.bot.db.fetchone(
            """SELECT * FROM draft_captain_applications
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, user_id),
        )

    async def _team_for_captain(self, tournament_id: int, captain_id: int):
        return await self.bot.db.fetchone(
            """SELECT * FROM teams
               WHERE tournament_id=? AND captain_id=?""",
            (tournament_id, captain_id),
        )

    async def _registered_name(self, member: discord.Member) -> str:
        return member.display_name

    async def _ensure_registered_in_pool(
        self,
        *,
        guild_id: int,
        tournament_id: int,
        member: discord.Member,
    ) -> tuple[bool, str | None]:
        settings_row = await self._resolve_settings(tournament_id)
        if not settings_row:
            return False, "That snake draft league was not found."
        tournament_id = int(settings_row["tournament_id"])
        existing = await self.bot.db.fetchone(
            "SELECT status FROM registrations WHERE tournament_id=? AND user_id=?",
            (tournament_id, member.id),
        )
        if existing and existing["status"] in {"registered", "rostered"}:
            # Older/partially completed signups can have a registration row but
            # no draft-pool row. Repair that relationship without resetting an
            # existing approval or drafted-team assignment.
            display_name = await self._registered_name(member)
            await self.bot.db.execute(
                """INSERT INTO event_draft_pool(
                   tournament_id,user_id,display_name,approved,drafted_team_id,added_at)
                   VALUES(?,?,?,0,NULL,?)
                   ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                   display_name=excluded.display_name""",
                (tournament_id, member.id, display_name, utc_now()),
            )
            return True, None
        position = await self._player_position(guild_id, member.id)
        if not position:
            return (
                False,
                "You need a completed player card with a valid position before entering.",
            )
        display_name = await self._registered_name(member)
        now = utc_now()
        await self.bot.db.execute(
            """INSERT INTO registrations(
               tournament_id,user_id,display_name,status,registered_at,updated_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(tournament_id,user_id) DO UPDATE SET
               display_name=excluded.display_name,
               status='registered',
               updated_at=excluded.updated_at""",
            (tournament_id, member.id, display_name, "registered", now, now),
        )
        await self.bot.db.execute(
            """INSERT INTO event_draft_pool(
               tournament_id,user_id,display_name,approved,drafted_team_id,added_at)
               VALUES(?,?,?,0,NULL,?)
               ON CONFLICT(tournament_id,user_id) DO UPDATE SET
               display_name=excluded.display_name,
               approved=0,
               drafted_team_id=NULL""",
            (tournament_id, member.id, display_name, now),
        )
        return True, None

    async def _safe_send(
        self,
        member: discord.Member,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
    ) -> bool:
        try:
            await member.send(content=content, embed=embed, view=view)
            return True
        except discord.HTTPException:
            return False

    async def _verified_player_members(
        self,
        guild: discord.Guild,
    ) -> list[discord.Member]:
        members: list[discord.Member] = []
        for member in guild.members:
            if member.bot:
                continue
            role_names = {role.name.casefold() for role in member.roles}
            if any("verified player" in name for name in role_names):
                members.append(member)
        return members

    async def _signup_tracker_value(self, tournament_id: int) -> str:
        pool_rows = await self._draft_pool_rows(tournament_id)
        captain_rows = await self.bot.db.fetchall(
            """SELECT user_id FROM draft_captain_applications
               WHERE tournament_id=? AND status IN ('pending','approved')""",
            (tournament_id,),
        )
        captain_ids = {int(row["user_id"]) for row in captain_rows}
        total_signed = len(pool_rows)
        captain_count = sum(1 for row in pool_rows if int(row["user_id"]) in captain_ids)
        lines = [
            f"Player Pool: **{total_signed}**",
            f"Captain Pool: **{captain_count}**",
        ]
        if not pool_rows:
            lines.append("")
            lines.append("No players have signed up yet.")
            return "\n".join(lines)
        preview = []
        for index, row in enumerate(pool_rows, start=1):
            marker = " [Captain]" if int(row["user_id"]) in captain_ids else ""
            preview.append(f"{index}. {row['display_name']}{marker}")
        lines.append("")
        lines.append("Current Signup List")
        lines.extend(preview)
        return "\n".join(lines)

    async def _signup_tracker_fields(
        self,
        tournament_id: int,
    ) -> list[tuple[str, str]]:
        pool_rows = await self._draft_pool_rows(tournament_id)
        captain_rows = await self.bot.db.fetchall(
            """SELECT user_id FROM draft_captain_applications
               WHERE tournament_id=? AND status IN ('pending','approved')""",
            (tournament_id,),
        )
        captain_ids = {int(row["user_id"]) for row in captain_rows}
        fields: list[tuple[str, str]] = [
            (
                "📋 SIGNUP TRACKER",
                f"Player Pool: **{len(pool_rows)}**\n"
                f"Captain Pool: **{sum(int(row['user_id']) in captain_ids for row in pool_rows)}**",
            )
        ]
        if not pool_rows:
            fields.append(("👥 SIGNED PLAYERS", "No players have signed up yet."))
            return fields

        lines = []
        for index, row in enumerate(pool_rows, start=1):
            marker = " [Captain]" if int(row["user_id"]) in captain_ids else ""
            lines.append(f"{index}. {row['display_name']}{marker}")

        chunks: list[str] = []
        current: list[str] = []
        current_length = 0
        for line in lines:
            added = len(line) + (1 if current else 0)
            if current and current_length + added > 1000:
                chunks.append("\n".join(current))
                current = []
                current_length = 0
            current.append(line)
            current_length += len(line) + (1 if len(current) > 1 else 0)
        if current:
            chunks.append("\n".join(current))

        # Discord limits the combined text across an embed to 6,000
        # characters. Three 1,000-character roster fields keep the permanent
        # panel safe; the button below provides every additional page.
        public_chunks = chunks[:3]
        for index, chunk in enumerate(public_chunks, start=1):
            suffix = f" ({index}/{len(chunks)})" if len(chunks) > 1 else ""
            fields.append((f"👥 SIGNED PLAYERS{suffix}", chunk))
        if len(chunks) > len(public_chunks):
            fields.append(
                (
                    "📖 COMPLETE ROSTER",
                    "Use **View All Signups** below to see every remaining player.",
                )
            )
        return fields

    async def show_signup_list(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        settings_row = await self._resolve_settings(tournament_id)
        if settings_row is None:
            await interaction.followup.send(
                "That snake draft league was not found.", ephemeral=True
            )
            return
        tournament_id = int(settings_row["tournament_id"])
        pool_rows = await self._draft_pool_rows(tournament_id)
        captain_rows = await self.bot.db.fetchall(
            """SELECT user_id FROM draft_captain_applications
               WHERE tournament_id=? AND status IN ('pending','approved')""",
            (tournament_id,),
        )
        captain_ids = {int(row["user_id"]) for row in captain_rows}
        if not pool_rows:
            await interaction.followup.send(
                "No players have signed up yet.", ephemeral=True
            )
            return
        for page_start in range(0, len(pool_rows), 40):
            page_rows = pool_rows[page_start:page_start + 40]
            lines = []
            for offset, row in enumerate(page_rows, start=page_start + 1):
                marker = " — Captain Pool" if int(row["user_id"]) in captain_ids else ""
                lines.append(f"**{offset}.** {row['display_name']}{marker}")
            page_number = page_start // 40 + 1
            page_total = (len(pool_rows) + 39) // 40
            embed = discord.Embed(
                title=f"Draft League Signups — {len(pool_rows)} Players",
                description="\n".join(lines),
                color=discord.Color.gold(),
            )
            embed.set_footer(text=f"Page {page_number}/{page_total} • Event ID {tournament_id}")
            await interaction.followup.send(embed=embed, ephemeral=True)

    async def _build_signup_embed(
        self,
        tournament_id: int,
        settings_row,
    ) -> discord.Embed:
        embed = discord.Embed(
            title="🏆 GLOBO SPORTS — 5V5 SNAKE DRAFT LEAGUE",
            description=(
                "⚡ Build your club. Enter the pool. Get drafted. Chase the league.\n\n"
                "🎮 FORMAT\n"
                "👥 8 Teams • ⚔️ 5v5 • 🐍 Snake Draft\n"
                "📋 5-player rosters • captain + 4 drafted players\n"
                "📝 Open signup pool • unlimited signups\n"
                "🏟️ 40 rostered spots total • only captains and drafted players earn league spots\n"
                "🔄 Everyone left undrafted becomes the substitute pool after the draft\n\n"
                "👑 CAPTAIN SPOTS\n"
                "📝 Players may join the captain pool during signup.\n"
                "🏛️ If more than eight apply, staff selects the final eight captains based on availability, reliability, leadership, and competitive balance.\n\n"
                "📅 OFFICIAL DATES\n"
                f"🎙️ Draft Night: {discord_time(settings_row['draft_start_at'])}\n"
                f"🔥 League Night 1: {discord_time(settings_row['league_night_one_at'])}\n"
                f"💥 League Night 2: {discord_time(settings_row['league_night_two_at'])}\n"
                f"🏟️ Semifinals: {discord_time(settings_row['semifinal_at'])}\n"
                f"🏆 Finals: {discord_time(settings_row['final_at'])}\n\n"
                "🚨 Sign up early. Captain spots are limited. Roster spots are earned."
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="⚠️ IMPORTANT",
            value=(
                f"⏳ Signup closes: {discord_time(settings_row['registration_close_at'])}\n"
                f"🛡️ Team identity deadline: {discord_time(settings_row['team_identity_deadline_at'])}\n"
                "📌 Registering does not guarantee a rostered spot.\n"
                "Once the draft is complete, undrafted players become the substitute pool."
            ),
            inline=False,
        )
        for field_name, field_value in await self._signup_tracker_fields(tournament_id):
            embed.add_field(name=field_name, value=field_value, inline=False)
        embed.set_footer(
            text=f"Event ID {tournament_id} • All times show in each viewer's local timezone"
        )
        return embed

    async def _signup_embed(self, tournament_id: int, name: str, settings_row) -> discord.Embed:
        return await self._build_signup_embed(tournament_id, settings_row)
        embed = discord.Embed(
            title="🏆 GLOBO SPORTS — 5V5 SNAKE DRAFT LEAGUE",
            description=(
                "⚡ Build your club. Enter the pool. Get drafted. Chase the league.\n\n"
                "🎮 FORMAT\n"
                "👥 8 Teams • ⚔️ 5v5 • 🐍 Snake Draft\n"
                "📋 5-player teams • captain + 4 drafted players\n"
                "🎟️ Open signup pool\n"
                "Roster cap: 40 total spots - only drafted players and captains earn roster spots\n"
                "Undrafted players stay in the player pool until the draft ends\n\n"
                "👑 CAPTAIN SPOTS\n"
                "📝 Players may apply to captain during signup.\n"
                "🏛️ If more than eight apply, staff will choose the final eight captains based on availability, reliability, leadership, and competitive balance.\n\n"
                "📅 OFFICIAL DATES\n"
                f"🎙️ Draft Night: {discord_time(settings_row['draft_start_at'])}\n"
                f"🔥 League Night 1: {discord_time(settings_row['league_night_one_at'])}\n"
                f"💥 League Night 2: {discord_time(settings_row['league_night_two_at'])}\n"
                f"🏟️ Semifinals: {discord_time(settings_row['semifinal_at'])}\n"
                f"🏆 Finals: {discord_time(settings_row['final_at'])}\n\n"
                "🚨 Sign up early. Captain spots are limited. Rosters fill fast."
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="⚠️ IMPORTANT",
            value=(
                f"⏳ Signup closes: {discord_time(settings_row['registration_close_at'])}\n"
                f"🛡️ Team identity deadline: {discord_time(settings_row['team_identity_deadline_at'])}\n"
                "📌 Registering does not guarantee a rostered spot.\n"
                "Once the draft is complete, undrafted players become the substitute pool."
            ),
            inline=False,
        )
        embed.add_field(
            name="Signup Tracker",
            value=await self._signup_tracker_value(tournament_id),
            inline=False,
        )
        embed.set_footer(
            text=f"Event ID {tournament_id} • All times show in each viewer's local timezone"
        )
        return embed

    async def _signup_embed_clean(
        self,
        tournament_id: int,
        settings_row,
    ) -> discord.Embed:
        return await self._build_signup_embed(tournament_id, settings_row)
        embed = discord.Embed(
            title="🏆 GLOBO SPORTS — 5V5 SNAKE DRAFT LEAGUE",
            description=(
                "⚡ Build your club. Enter the pool. Get drafted. Chase the league.\n\n"
                "🎮 FORMAT\n"
                "👥 8 Teams • ⚔️ 5v5 • 🐍 Snake Draft\n"
                "📋 5-player teams • captain + 4 drafted players\n"
                "🎟️ Open signup pool • unlimited signups\n"
                "🏟️ 40 rostered spots total • only captains and drafted players earn league spots\n"
                "🔁 Everyone left undrafted becomes the substitute pool after the draft\n\n"
                "👑 CAPTAIN SPOTS\n"
                "📝 Players may apply to captain during signup.\n"
                "🏛️ If more than eight apply, staff will choose the final eight captains based on availability, reliability, leadership, and competitive balance.\n\n"
                "📅 OFFICIAL DATES\n"
                f"🎙️ Draft Night: {discord_time(settings_row['draft_start_at'])}\n"
                f"🔥 League Night 1: {discord_time(settings_row['league_night_one_at'])}\n"
                f"💥 League Night 2: {discord_time(settings_row['league_night_two_at'])}\n"
                f"🏟️ Semifinals: {discord_time(settings_row['semifinal_at'])}\n"
                f"🏆 Finals: {discord_time(settings_row['final_at'])}\n\n"
                "🚨 Sign up early. Captain spots are limited. Roster spots are earned."
            ),
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="⚠️ IMPORTANT",
            value=(
                f"⏳ Signup closes: {discord_time(settings_row['registration_close_at'])}\n"
                f"🛡️ Team identity deadline: {discord_time(settings_row['team_identity_deadline_at'])}\n"
                "📌 Registering does not guarantee a rostered spot.\n"
                "Once the draft is complete, undrafted players become the substitute pool."
            ),
            inline=False,
        )
        embed.add_field(
            name="📋 SIGNUP TRACKER",
            value=await self._signup_tracker_value(tournament_id),
            inline=False,
        )
        embed.set_footer(
            text=f"Event ID {tournament_id} • All times show in each viewer's local timezone"
        )
        return embed

    def _pool_summary_labels(self, settings_row) -> tuple[str, str]:
        draft_status = (settings_row["draft_status"] if settings_row else "") or ""
        if draft_status == "draft_complete":
            return "available substitutes", "Substitute Pool"
        return "undrafted in pool", "Available Pool"

    async def _refresh_signup_message(self, tournament_id: int) -> None:
        settings_row = await self._settings(tournament_id)
        if not settings_row or not settings_row["signup_message_id"]:
            return
        tournament = await self.bot.db.fetchone(
            "SELECT name FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        channel = self.bot.get_channel(int(settings_row["signup_channel_id"]))
        if channel is None or not isinstance(channel, discord.TextChannel):
            return
        try:
            message = await channel.fetch_message(int(settings_row["signup_message_id"]))
        except discord.HTTPException:
            return
        await message.edit(
            embed=await self._signup_embed_clean(tournament_id, settings_row),
            view=SnakeDraftSignupView(self, tournament_id),
        )

    async def _entry_embed(self, tournament_id: int, user_id: int) -> discord.Embed:
        registration = await self.bot.db.fetchone(
            """SELECT * FROM registrations
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, user_id),
        )
        captain = await self._captain_application(tournament_id, user_id)
        drafted = await self.bot.db.fetchone(
            """SELECT t.name team_name,r.is_sub
               FROM roster_members r
               JOIN teams t ON t.id=r.team_id
               WHERE r.tournament_id=? AND r.user_id=?""",
            (tournament_id, user_id),
        )
        embed = discord.Embed(
            title="Snake Draft League Entry",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Player Pool",
            value=registration["status"].title() if registration else "Not entered",
            inline=False,
        )
        captain_value = "No captain application"
        if captain:
            captain_value = captain["status"].title()
        embed.add_field(name="Captain Application", value=captain_value, inline=False)
        if drafted:
            status = "Substitute" if drafted["is_sub"] else "Starter"
            embed.add_field(
                name="Drafted Team",
                value=f"{drafted['team_name']} · {status}",
                inline=False,
            )
        return embed

    async def show_entry(self, interaction: discord.Interaction, tournament_id: int) -> None:
        settings_row = await self._resolve_settings(tournament_id)
        if settings_row:
            tournament_id = int(settings_row["tournament_id"])
        await interaction.response.send_message(
            embed=await self._entry_embed(tournament_id, interaction.user.id),
            ephemeral=True,
        )

    @serialized("_registration_lock")
    async def register_player(self, interaction: discord.Interaction, tournament_id: int) -> None:
        if not await self._require_draft_player_identity(
            interaction,
            allow_linked_card_bypass=True,
        ):
            return
        settings_row = await self._resolve_settings(tournament_id)
        if not settings_row:
            await interaction.response.send_message("That snake draft league was not found.", ephemeral=True)
            return
        tournament_id = int(settings_row["tournament_id"])
        existing = await self.bot.db.fetchone(
            "SELECT status FROM registrations WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        existing_pool_row = await self.bot.db.fetchone(
            """SELECT 1 FROM event_draft_pool
               WHERE tournament_id=? AND user_id=?""",
            (tournament_id, interaction.user.id),
        )
        if (
            existing
            and existing["status"] in {"registered", "rostered"}
            and existing_pool_row
        ):
            await interaction.response.send_message(
                "You are already in the player pool.",
                ephemeral=True,
            )
            return
        okay, error = await self._ensure_registered_in_pool(
            guild_id=interaction.guild_id,
            tournament_id=tournament_id,
            member=interaction.user,
        )
        if not okay:
            await interaction.response.send_message(error or "Unable to register right now.", ephemeral=True)
            return
        await interaction.response.send_message(
            "You have been added to the 5v5 snake draft player pool.",
            ephemeral=True,
        )
        await self._refresh_signup_message(tournament_id)

    async def open_captain_application(self, interaction: discord.Interaction, tournament_id: int) -> None:
        await self.submit_captain_application(
            interaction=interaction,
            tournament_id=tournament_id,
            motivation="Captain signup",
            availability="Available for draft league consideration.",
            experience="Captain signup",
            reliability="Agrees to captain standards on signup.",
        )

    async def submit_captain_application(
        self,
        *,
        interaction: discord.Interaction,
        tournament_id: int,
        motivation: str,
        availability: str,
        experience: str,
        reliability: str,
    ) -> None:
        if not await self._require_draft_player_identity(
            interaction,
            allow_linked_card_bypass=True,
        ):
            return
        settings_row = await self._resolve_settings(tournament_id)
        if not settings_row:
            await interaction.response.send_message("That league was not found.", ephemeral=True)
            return
        tournament_id = int(settings_row["tournament_id"])
        # Captain is an upgrade to the same player-pool entry. Always run the
        # idempotent pool repair so existing players cannot disappear from the
        # tracker when they apply after joining.
        okay, error = await self._ensure_registered_in_pool(
            guild_id=interaction.guild_id,
            tournament_id=tournament_id,
            member=interaction.user,
        )
        if not okay:
            await interaction.response.send_message(
                error or "Unable to enter the player pool.",
                ephemeral=True,
            )
            return
        display_name = await self._registered_name(interaction.user)
        now = utc_now()
        await self.bot.db.execute(
            """INSERT INTO draft_captain_applications(
               tournament_id,user_id,display_name,motivation,availability,
               experience,reliability,status,created_at)
               VALUES(?,?,?,?,?,?,?,'pending',?)
               ON CONFLICT(tournament_id,user_id) DO UPDATE SET
               display_name=excluded.display_name,
               motivation=excluded.motivation,
               availability=excluded.availability,
               experience=excluded.experience,
               reliability=excluded.reliability,
               status='pending'""",
            (
                tournament_id,
                interaction.user.id,
                display_name,
                motivation[:300],
                availability[:400],
                experience[:400],
                reliability[:300],
                now,
            ),
        )
        confirmation = (
            "✅ Captain signup saved. Staff will review captain spots before the draft is finalized."
        )
        if interaction.response.is_done():
            await interaction.followup.send(confirmation, ephemeral=True)
        else:
            await interaction.response.send_message(
                confirmation,
                ephemeral=True,
            )
        await self._refresh_signup_message(tournament_id)

    async def withdraw_player(self, interaction: discord.Interaction, tournament_id: int) -> None:
        settings_row = await self._resolve_settings(tournament_id)
        if not settings_row:
            await interaction.response.send_message("That league was not found.", ephemeral=True)
            return
        tournament_id = int(settings_row["tournament_id"])
        if settings_row["draft_status"] in {"draft_live", "draft_complete"}:
            await interaction.response.send_message(
                "Withdrawals are locked once the draft begins. Staff can handle replacements.",
                ephemeral=True,
            )
            return
        now = utc_now()
        await self.bot.db.execute(
            """UPDATE registrations
               SET status='withdrawn',updated_at=?
               WHERE tournament_id=? AND user_id=?""",
            (now, tournament_id, interaction.user.id),
        )
        await self.bot.db.execute(
            "DELETE FROM event_draft_pool WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        await self.bot.db.execute(
            """UPDATE draft_captain_applications
               SET status='withdrawn',reviewed_at=?
               WHERE tournament_id=? AND user_id=?""",
            (now, tournament_id, interaction.user.id),
        )
        await interaction.response.send_message(
            "You have been removed from the player pool.",
            ephemeral=True,
        )
        await self._refresh_signup_message(tournament_id)

    async def submit_team_identity(
        self,
        *,
        interaction: discord.Interaction,
        guild_id: int,
        tournament_id: int,
        team_name: str,
        mascot: str,
        team_code: str,
        logo_url: str,
        colors: str,
    ) -> None:
        team = await self._team_for_captain(tournament_id, interaction.user.id)
        if not team:
            await interaction.response.send_message(
                "You are not a finalized captain for this league.",
                ephemeral=True,
            )
            return
        primary_color = ""
        secondary_color = ""
        if colors:
            bits = [bit.strip() for bit in colors.split("/", 1)]
            primary_color = bits[0]
            secondary_color = bits[1] if len(bits) > 1 else ""
        now = utc_now()
        await self.bot.db.execute(
            """INSERT INTO draft_team_identities(
               tournament_id,team_id,captain_id,team_name,mascot,logo_url,
               team_code,primary_color,secondary_color,submitted_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(tournament_id,team_id) DO UPDATE SET
               team_name=excluded.team_name,
               mascot=excluded.mascot,
               logo_url=excluded.logo_url,
               team_code=excluded.team_code,
               primary_color=excluded.primary_color,
               secondary_color=excluded.secondary_color,
               updated_at=excluded.updated_at""",
            (
                tournament_id,
                team["id"],
                interaction.user.id,
                team_name[:50],
                mascot[:40],
                logo_url[:300],
                team_code[:8],
                primary_color[:30],
                secondary_color[:30],
                now,
                now,
            ),
        )
        await self.bot.db.execute(
            "UPDATE teams SET name=? WHERE id=?",
            (team_name[:50], team["id"]),
        )
        await interaction.response.send_message(
            f"Team identity saved for {team_name}.",
            ephemeral=True,
        )

    async def _prompt_team_identity(self, guild: discord.Guild, tournament_id: int, captain_id: int) -> None:
        member = guild.get_member(captain_id)
        if member is None:
            try:
                member = await guild.fetch_member(captain_id)
            except discord.HTTPException:
                return
        embed = discord.Embed(
            title="Team Identity Required",
            description=(
                "Your captain slot is finalized.\n"
                "Submit your team name, mascot, logo, and colors so the league visuals are ready before Draft Night."
            ),
            color=discord.Color.blurple(),
        )
        sent = await self._safe_send(
            member,
            embed=embed,
            view=TeamIdentityPromptView(self, guild.id, tournament_id),
        )
        await self.bot.db.execute(
            """INSERT INTO draft_notification_receipts(
               tournament_id,user_id,category,status,last_error,created_at)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(tournament_id,user_id,category) DO UPDATE SET
               status=excluded.status,last_error=excluded.last_error,created_at=excluded.created_at""",
            (
                tournament_id,
                captain_id,
                "team_identity",
                "sent" if sent else "failed",
                None if sent else "dm_failed",
                utc_now(),
            ),
        )

    async def _current_pick_context(self, tournament_id: int):
        state = await self.bot.db.fetchone(
            "SELECT * FROM draft_state WHERE tournament_id=?",
            (tournament_id,),
        )
        if not state:
            return None
        order = json.loads(state["pick_order"] or "[]")
        if not order:
            return None
        current_pick = int(state["current_pick"] or 0)
        if current_pick >= len(order):
            return {
                "state": state,
                "order": order,
                "pick_number": current_pick,
                "team_id": None,
            }
        team_id = int(order[current_pick])
        return {
            "state": state,
            "order": order,
            "pick_number": current_pick + 1,
            "team_id": team_id,
        }

    async def _available_pool_lines(self, tournament_id: int, limit: int = 16) -> str:
        rows = await self.bot.db.fetchall(
            """SELECT p.user_id,p.display_name,d.team_id
               FROM event_draft_pool p
               LEFT JOIN draft_picks d
                 ON d.tournament_id=p.tournament_id AND d.user_id=p.user_id
               WHERE p.tournament_id=? AND p.approved=1 AND p.drafted_team_id IS NULL
               ORDER BY p.added_at ASC,p.user_id ASC
               LIMIT ?""",
            (tournament_id, limit),
        )
        if not rows:
            return "No available players remain."
        return "\n".join(f"- {row['display_name']}" for row in rows)

    async def _build_public_board(self, tournament_id: int) -> discord.Embed:
        event = await self.bot.db.fetchone(
            "SELECT name FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        pool_rows = await self._draft_pool_rows(tournament_id)
        teams = await self.bot.db.fetchall(
            "SELECT * FROM teams WHERE tournament_id=? ORDER BY id",
            (tournament_id,),
        )
        roster_rows = await self.bot.db.fetchall(
            """SELECT * FROM roster_members
               WHERE tournament_id=?
               ORDER BY team_id,is_sub,id""",
            (tournament_id,),
        )
        by_team: dict[int, list] = {}
        for row in roster_rows:
            by_team.setdefault(int(row["team_id"]), []).append(row)
        ctx = await self._current_pick_context(tournament_id)
        title = "Snake Draft Live Board"
        description = event["name"] if event else "Globo Sports Draft"
        if ctx and ctx["team_id"] is not None:
            current_team = next((team for team in teams if team["id"] == ctx["team_id"]), None)
            if current_team:
                description += f"\nCurrent pick: #{ctx['pick_number']} · {current_team['name']}"
        embed = discord.Embed(title=title, description=description, color=discord.Color.gold())
        total_players = len(pool_rows)
        rostered_players = sum(
            1 for row in pool_rows if row["drafted_team_id"] is not None
        )
        remaining_pool = total_players - rostered_players
        remaining_label, pool_field_name = self._pool_summary_labels(
            await self._settings(tournament_id)
        )
        embed.add_field(
            name="Player Count",
            value=(
                f"{total_players} total entered\n"
                f"{rostered_players} rostered (captains included)\n"
                f"{remaining_pool} {remaining_label}"
            ),
            inline=False,
        )
        for team in teams:
            roster = by_team.get(int(team["id"]), [])
            lines = []
            for player in roster:
                suffix = " (Sub)" if int(player["is_sub"] or 0) else ""
                position = f" - {player['position']}" if player["position"] else ""
                lines.append(f"- {player['display_name']}{position}{suffix}")
            embed.add_field(
                name=team["name"],
                value="\n".join(lines) if lines else "Captain finalized. Waiting for picks.",
                inline=False,
            )
        available = await self._available_pool_lines(tournament_id)
        embed.add_field(name=pool_field_name, value=available[:1024], inline=False)
        return embed

    async def _refresh_public_board(self, tournament_id: int) -> None:
        settings_row = await self._settings(tournament_id)
        if not settings_row:
            return
        channel = self.bot.get_channel(int(settings_row["picks_channel_id"]))
        if channel is None or not isinstance(channel, discord.TextChannel):
            return
        embed = await self._build_public_board(tournament_id)
        message_id = settings_row["board_message_id"]
        if message_id:
            try:
                message = await channel.fetch_message(int(message_id))
                await message.edit(embed=embed)
                return
            except discord.HTTPException:
                pass
        message = await channel.send(embed=embed)
        await self.bot.db.execute(
            """UPDATE draft_event_settings
               SET board_message_id=?,updated_at=?
               WHERE tournament_id=?""",
            (message.id, utc_now(), tournament_id),
        )

    async def _announce_pick(self, tournament_id: int, pick_number: int, team_id: int, member: discord.Member) -> None:
        settings_row = await self._settings(tournament_id)
        if not settings_row:
            return
        channel = self.bot.get_channel(int(settings_row["picks_channel_id"]))
        if channel is None or not isinstance(channel, discord.TextChannel):
            return
        team = await self.bot.db.fetchone("SELECT name FROM teams WHERE id=?", (team_id,))
        embed = discord.Embed(
            title=f"Pick #{pick_number}",
            description=f"{team['name']} selects {member.mention}",
            color=discord.Color.green(),
        )
        position = await self._player_position(channel.guild.id, member.id)
        if position:
            embed.add_field(name="Position", value=position)
        await channel.send(embed=embed)

    async def _prompt_current_captain(self, guild: discord.Guild, tournament_id: int) -> None:
        ctx = await self._current_pick_context(tournament_id)
        if not ctx or ctx["team_id"] is None:
            return
        team = await self.bot.db.fetchone(
            "SELECT * FROM teams WHERE id=?",
            (ctx["team_id"],),
        )
        if not team:
            return
        captain = guild.get_member(int(team["captain_id"]))
        if captain is None:
            try:
                captain = await guild.fetch_member(int(team["captain_id"]))
            except discord.HTTPException:
                return
        settings_row = await self._settings(tournament_id)
        if settings_row:
            await self.bot.db.execute(
                """UPDATE draft_state
                   SET timer_expires_at=?,updated_at=?
                   WHERE tournament_id=?""",
                (
                    (
                        datetime.now(ZoneInfo(EASTERN)) + timedelta(minutes=10)
                    ).replace(microsecond=0).isoformat(),
                    utc_now(),
                    tournament_id,
                ),
            )
        embed = discord.Embed(
            title=f"Your Draft Pick Is Live - #{ctx['pick_number']}",
            description=(
                f"Team: {team['name']}\n"
                "Use the selector below to search all eligible players.\n"
                "The bot will reject anyone already drafted or outside the approved pool."
            ),
            color=discord.Color.blurple(),
        )
        sent = await self._safe_send(
            captain,
            embed=embed,
            view=DraftCaptainPickView(self, guild.id, tournament_id),
        )
        if not sent:
            channel = self.bot.get_channel(int(settings_row["picks_channel_id"]))
            if isinstance(channel, discord.TextChannel):
                await channel.send(
                    f"{captain.mention} it is your pick in **{team['name']}**. Your DMs are closed, so staff should use `/draft-league resend-pick` after DMs are available again."
                )

    @serialized("_draft_lock")
    async def handle_draft_pick(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        member: discord.Member,
    ) -> None:
        guild = self.bot.get_guild(interaction.guild_id or 0)
        if guild is None:
            guild = self.bot.get_guild(int(member.guild.id))
        db = self.bot.db.connection
        assert db
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.bot.db.transaction() as db:
                state = await (
                    await db.execute(
                        "SELECT * FROM draft_state WHERE tournament_id=?",
                        (tournament_id,),
                    )
                ).fetchone()
                if not state or state["status"] != "active":
                    raise ValueError("Draft is not active.")
                if int(state["paused"] or 0):
                    raise ValueError("Draft is paused right now.")
                order = json.loads(state["pick_order"] or "[]")
                current_pick = int(state["current_pick"] or 0)
                if current_pick >= len(order):
                    raise ValueError("Draft is already complete.")
                team_id = int(order[current_pick])
                team = await (
                    await db.execute("SELECT * FROM teams WHERE id=?", (team_id,))
                ).fetchone()
                if not team or int(team["captain_id"] or 0) != interaction.user.id:
                    raise ValueError("It is not your pick.")
                eligible = await (
                    await db.execute(
                        """SELECT * FROM event_draft_pool
                           WHERE tournament_id=? AND user_id=? AND approved=1
                             AND drafted_team_id IS NULL""",
                        (tournament_id, member.id),
                    )
                ).fetchone()
                if not eligible:
                    raise ValueError("That player is not in the approved undrafted pool.")
                duplicate = await (
                    await db.execute(
                        "SELECT 1 FROM draft_picks WHERE tournament_id=? AND user_id=?",
                        (tournament_id, member.id),
                    )
                ).fetchone()
                if duplicate:
                    raise ValueError("That player has already been drafted.")
                starter_count_row = await (
                    await db.execute(
                        """SELECT COUNT(*) total FROM roster_members
                           WHERE tournament_id=? AND team_id=? AND is_sub=0""",
                        (tournament_id, team_id),
                    )
                ).fetchone()
                starter_count = int(starter_count_row["total"] or 0)
                is_sub = 1 if starter_count >= 5 else 0
                position = await self._player_position(member.guild.id, member.id)
                if not position:
                    raise ValueError(
                        "That player does not have a valid player-card position on record."
                    )
                pick_number = current_pick + 1
                await db.execute(
                    """INSERT INTO draft_picks(
                       tournament_id,pick_number,team_id,user_id,display_name,picked_at)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        tournament_id,
                        pick_number,
                        team_id,
                        member.id,
                        member.display_name,
                        utc_now(),
                    ),
                )
                await db.execute(
                    """INSERT INTO roster_members(
                       tournament_id,team_id,user_id,display_name,position,is_sub)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        tournament_id,
                        team_id,
                        member.id,
                        member.display_name,
                        position,
                        is_sub,
                    ),
                )
                await db.execute(
                    """UPDATE event_draft_pool
                       SET drafted_team_id=?
                       WHERE tournament_id=? AND user_id=?""",
                    (team_id, tournament_id, member.id),
                )
                await db.execute(
                    """UPDATE registrations
                       SET status='rostered',updated_at=?
                       WHERE tournament_id=? AND user_id=?""",
                    (utc_now(), tournament_id, member.id),
                )
                new_status = "completed" if pick_number >= len(order) else "active"
                await db.execute(
                    """UPDATE draft_state
                       SET current_pick=?,status=?,updated_at=?
                       WHERE tournament_id=?""",
                    (pick_number, new_status, utc_now(), tournament_id),
                )
                if new_status == "completed":
                    await db.execute(
                        """UPDATE draft_event_settings
                           SET draft_status='draft_complete',updated_at=?
                           WHERE tournament_id=?""",
                        (utc_now(), tournament_id),
                    )
        except Exception as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        await interaction.followup.send(
            f"Pick locked: {member.mention} has been drafted.",
            ephemeral=True,
        )
        await self._announce_pick(tournament_id, pick_number, team_id, member)
        await self._refresh_public_board(tournament_id)
        if new_status == "completed":
            settings_row = await self._settings(tournament_id)
            if settings_row:
                channel = self.bot.get_channel(int(settings_row["picks_channel_id"]))
                if isinstance(channel, discord.TextChannel):
                    await channel.send("The snake draft is complete. Final rosters are now locked in the board above.")
        elif guild is not None:
            await self._prompt_current_captain(guild, tournament_id)

    @draft_league.command(name="setup", description="Create and post the 5v5 snake draft league.")
    async def setup(
        self,
        interaction: discord.Interaction,
        signup_channel: discord.TextChannel,
        picks_channel: discord.TextChannel,
        name: str = "Globo Sports 5v5 Snake Draft League",
    ) -> None:
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        window = DraftWindow()
        now = utc_now()
        db = self.bot.db.connection
        assert db
        tournament_id: int | None = None
        try:
            async with self.bot.db.transaction() as db:
                cursor = await db.execute(
                    """INSERT INTO tournaments(
                       guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
                       VALUES(?,?,?,?,?,?,'registration',?,?)""",
                    (
                        interaction.guild_id,
                        name,
                        "5v5",
                        "draft",
                        8,
                        3,
                        interaction.user.id,
                        now,
                    ),
                )
                tournament_id = cursor.lastrowid
                configuration = {
                    "signup_cap": 0,
                    "roster_cap": 40,
                    "reserve_cap": 0,
                    "team_count": 8,
                    "roster_size": 5,
                    "draft_broadcast": "Tankohh",
                    "draft_board_operator": "TASSTICO",
                }
                await db.execute(
                    """INSERT INTO event_preset_instances(
                       tournament_id,preset_key,lifecycle_state,configuration,created_at,updated_at)
                       VALUES(?,?,'registration',?,?,?)""",
                    (
                        tournament_id,
                        "5v5_draft",
                        json.dumps(configuration, sort_keys=True),
                        now,
                        now,
                    ),
                )
                await db.execute(
                    """INSERT INTO event_settings(
                       tournament_id,timezone,start_at,registration_open_at,
                       registration_close_at,checkin_open_at,checkin_close_at)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(tournament_id) DO UPDATE SET
                       timezone=excluded.timezone,
                       start_at=excluded.start_at,
                       registration_open_at=excluded.registration_open_at,
                       registration_close_at=excluded.registration_close_at""",
                    (
                        tournament_id,
                        EASTERN,
                        parse_eastern(window.draft_time),
                        now,
                        parse_eastern(window.signup_close),
                        None,
                        None,
                    ),
                )
                await db.execute(
                    """INSERT INTO draft_event_settings(
                       tournament_id,signup_channel_id,draft_channel_id,picks_channel_id,
                       timezone,signup_cap,roster_cap,reserve_cap,team_count,roster_size,
                       starters_per_team,substitutes_per_team,registration_close_at,
                       team_identity_deadline_at,draft_start_at,league_night_one_at,
                       league_night_two_at,semifinal_at,final_at,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        tournament_id,
                        signup_channel.id,
                        picks_channel.id,
                        picks_channel.id,
                        EASTERN,
                        0,
                        40,
                        0,
                        8,
                        5,
                        5,
                        0,
                        parse_eastern(window.signup_close),
                        parse_eastern(window.identity_deadline),
                        parse_eastern(window.draft_time),
                        parse_eastern(window.league_night_one),
                        parse_eastern(window.league_night_two),
                        parse_eastern(window.semifinal),
                        parse_eastern(window.final),
                        now,
                        now,
                    ),
                )
                await db.execute(
                    """INSERT INTO event_lifecycle_history(
                       tournament_id,from_state,to_state,actor_id,reason,created_at)
                       VALUES(?,NULL,'registration',?,'Snake draft league created',?)""",
                    (tournament_id, interaction.user.id, now),
                )
        except Exception as exc:
            await interaction.followup.send(
                f"Draft league setup failed: `{exc}`",
                ephemeral=True,
            )
            return
        settings_row = await self._settings(tournament_id)
        try:
            message = await signup_channel.send(
                embed=await self._signup_embed_clean(tournament_id, settings_row),
                view=SnakeDraftSignupView(self, tournament_id),
            )
            await self.bot.db.execute(
                """UPDATE draft_event_settings
                   SET signup_message_id=?,updated_at=?
                   WHERE tournament_id=?""",
                (message.id, utc_now(), tournament_id),
            )
            self.bot.add_view(
                SnakeDraftSignupView(self, tournament_id),
                message_id=message.id,
            )
        except Exception as exc:
            await interaction.followup.send(
                (
                    f"Draft league `{tournament_id}` was created, but the signup panel "
                    f"could not be posted in {signup_channel.mention}: `{exc}`"
                ),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            (
                f"Snake draft league created.\n"
                f"Event ID: `{tournament_id}`\n"
                f"Signup panel: {signup_channel.mention}\n"
                f"Draft board channel: {picks_channel.mention}"
            ),
            ephemeral=True,
        )

    @draft_league.command(
        name="refresh-signup",
        description="Refresh the current snake draft signup panel or repost it if missing.",
    )
    async def refresh_signup(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        settings_row = await self._resolve_settings(tournament_id)
        if not settings_row:
            await interaction.followup.send(
                "That snake draft league was not found.",
                ephemeral=True,
            )
            return
        tournament_id = int(settings_row["tournament_id"])
        channel = self.bot.get_channel(int(settings_row["signup_channel_id"]))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(
                    int(settings_row["signup_channel_id"])
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                channel = None
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send(
                "The configured signup channel is unavailable.",
                ephemeral=True,
            )
            return
        message = None
        if settings_row["signup_message_id"]:
            try:
                message = await channel.fetch_message(
                    int(settings_row["signup_message_id"])
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                message = None
        if message is not None:
            await message.edit(
                embed=await self._signup_embed_clean(tournament_id, settings_row),
                view=SnakeDraftSignupView(self, tournament_id),
            )
            self.bot.add_view(
                SnakeDraftSignupView(self, tournament_id),
                message_id=message.id,
            )
            await interaction.followup.send(
                f"✅ Draft signup panel refreshed: {message.jump_url}",
                ephemeral=True,
            )
            return
        message = await channel.send(
            embed=await self._signup_embed_clean(tournament_id, settings_row),
            view=SnakeDraftSignupView(self, tournament_id),
        )
        await self.bot.db.execute(
            """UPDATE draft_event_settings
               SET signup_message_id=?,updated_at=?
               WHERE tournament_id=?""",
            (message.id, utc_now(), tournament_id),
        )
        self.bot.add_view(
            SnakeDraftSignupView(self, tournament_id),
            message_id=message.id,
        )
        await interaction.followup.send(
            f"✅ Draft signup panel reposted: {message.jump_url}",
            ephemeral=True,
        )

    @draft_league.command(
        name="dm-verified",
        description="DM verified players the snake draft signup link.",
    )
    async def dm_verified(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        settings_row = await self._resolve_settings(tournament_id)
        if not settings_row:
            await interaction.followup.send(
                "That snake draft league was not found.",
                ephemeral=True,
            )
            return
        tournament_id = int(settings_row["tournament_id"])
        guild = interaction.guild
        if guild is None:
            await interaction.followup.send(
                "This command must be used in the server.",
                ephemeral=True,
            )
            return
        channel_id = int(settings_row["signup_channel_id"])
        signup_url = f"https://discord.com/channels/{guild.id}/{channel_id}"
        embed = discord.Embed(
            title="Draft League Signups Are Live",
            description=(
                "Join the snake draft player pool here:\n"
                f"{signup_url}\n\n"
                "If you want to play, sign up there.\n"
                "If you want to be considered for captain, use the captain option too."
            ),
            color=discord.Color.gold(),
        )
        embed.set_footer(text="Globo Sports - Draft league signup")
        delivered = 0
        failed = 0
        for member in await self._verified_player_members(guild):
            sent = await self._safe_send(member, embed=embed)
            if sent:
                delivered += 1
            else:
                failed += 1
            await asyncio.sleep(0.35)
        await interaction.followup.send(
            f"Draft signup DM pass finished. Sent: **{delivered}** - Failed: **{failed}**",
            ephemeral=True,
        )

    @draft_league.command(name="captain-queue", description="Review captain applications for a snake draft league.")
    async def captain_queue(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        rows = await self.bot.db.fetchall(
            """SELECT * FROM draft_captain_applications
               WHERE tournament_id=?
               ORDER BY
                 CASE status
                    WHEN 'approved' THEN 0
                    WHEN 'pending' THEN 1
                    WHEN 'waitlist' THEN 2
                    ELSE 3 END,
                 created_at ASC,id ASC""",
            (tournament_id,),
        )
        if not rows:
            await interaction.response.send_message(
                "No captain applications are on file for that league.",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title="Captain Application Queue",
            color=discord.Color.blurple(),
        )
        for row in rows[:10]:
            embed.add_field(
                name=f"{row['display_name']} · {row['status'].title()}",
                value=(
                    f"Why: {row['motivation']}\n"
                    f"Availability: {row['availability']}\n"
                    f"Experience: {row['experience']}\n"
                    f"Reliability: {row['reliability']}"
                )[:1024],
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @draft_league.command(name="captain-decision", description="Approve, waitlist, or decline a captain application.")
    @app_commands.choices(
        decision=[
            app_commands.Choice(name="Approve", value="approved"),
            app_commands.Choice(name="Waitlist", value="waitlist"),
            app_commands.Choice(name="Decline", value="declined"),
        ]
    )
    async def captain_decision(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        member: discord.Member,
        decision: app_commands.Choice[str],
        note: str = "",
    ) -> None:
        if not await require_staff(interaction):
            return
        existing = await self._captain_application(tournament_id, member.id)
        if not existing:
            await interaction.response.send_message(
                "That player does not have a captain application on file.",
                ephemeral=True,
            )
            return
        now = utc_now()
        await self.bot.db.execute(
            """UPDATE draft_captain_applications
               SET status=?,reviewed_by=?,review_note=?,reviewed_at=?
               WHERE tournament_id=? AND user_id=?""",
            (
                decision.value,
                interaction.user.id,
                note[:250],
                now,
                tournament_id,
                member.id,
            ),
        )
        await interaction.response.send_message(
            f"{member.mention} is now marked **{decision.value}** for captain review.",
            ephemeral=True,
        )

    @draft_league.command(name="finalize-captains", description="Finalize the eight captains and create teams.")
    async def finalize_captains(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        captain_one: discord.Member,
        captain_two: discord.Member,
        captain_three: discord.Member,
        captain_four: discord.Member,
        captain_five: discord.Member,
        captain_six: discord.Member,
        captain_seven: discord.Member,
        captain_eight: discord.Member,
    ) -> None:
        if not await require_commissioner(interaction):
            return
        selected = [
            captain_one,
            captain_two,
            captain_three,
            captain_four,
            captain_five,
            captain_six,
            captain_seven,
            captain_eight,
        ]
        if len({member.id for member in selected}) != 8:
            await interaction.response.send_message(
                "Choose eight different captains.",
                ephemeral=True,
            )
            return
        db = self.bot.db.connection
        assert db
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.bot.db.transaction() as db:
                for member in selected:
                    app = await (
                        await db.execute(
                            """SELECT * FROM draft_captain_applications
                               WHERE tournament_id=? AND user_id=?""",
                            (tournament_id, member.id),
                        )
                    ).fetchone()
                    if not app:
                        raise ValueError(f"{member.display_name} does not have a captain application.")
                team_ids: list[int] = []
                for label, marker, captain in zip(TEAM_LABELS, TEAM_EMOJIS, selected):
                    existing_team = await (
                        await db.execute(
                            """SELECT * FROM teams
                               WHERE tournament_id=? AND captain_id=?""",
                            (tournament_id, captain.id),
                        )
                    ).fetchone()
                    if existing_team:
                        team_id = int(existing_team["id"])
                        await db.execute(
                            "UPDATE teams SET name=?,emoji=?,captain_id=? WHERE id=?",
                            (label, marker, captain.id, team_id),
                        )
                    else:
                        cursor = await db.execute(
                            "INSERT INTO teams(tournament_id,name,emoji,captain_id) VALUES(?,?,?,?)",
                            (tournament_id, label, marker, captain.id),
                        )
                        team_id = cursor.lastrowid
                    team_ids.append(team_id)
                    position = await self._player_position(interaction.guild_id, captain.id)
                    if not position:
                        position = "Unknown"
                    await db.execute(
                        """INSERT OR IGNORE INTO roster_members(
                           tournament_id,team_id,user_id,display_name,position,is_sub)
                           VALUES(?,?,?,?,?,0)""",
                        (
                            tournament_id,
                            team_id,
                            captain.id,
                            captain.display_name,
                            position,
                        ),
                    )
                    await db.execute(
                        """UPDATE registrations
                           SET status='rostered',updated_at=?
                           WHERE tournament_id=? AND user_id=?""",
                        (utc_now(), tournament_id, captain.id),
                    )
                    await db.execute(
                        """UPDATE event_draft_pool
                           SET approved=1,drafted_team_id=?
                           WHERE tournament_id=? AND user_id=?""",
                        (team_id, tournament_id, captain.id),
                    )
                    await db.execute(
                        """UPDATE draft_captain_applications
                           SET status='approved',reviewed_by=?,review_note='Finalized as captain',reviewed_at=?
                           WHERE tournament_id=? AND user_id=?""",
                        (interaction.user.id, utc_now(), tournament_id, captain.id),
                    )
                await db.execute(
                    """UPDATE draft_captain_applications
                       SET status='waitlist',reviewed_by=?,review_note=COALESCE(review_note,'Waitlist after captain finalization'),reviewed_at=?
                       WHERE tournament_id=? AND user_id NOT IN (?,?,?,?,?,?,?,?)
                         AND status IN ('pending','approved')""",
                    (
                        interaction.user.id,
                        utc_now(),
                        tournament_id,
                        captain_one.id,
                        captain_two.id,
                        captain_three.id,
                        captain_four.id,
                        captain_five.id,
                        captain_six.id,
                        captain_seven.id,
                        captain_eight.id,
                    ),
                )
                await db.execute(
                    """UPDATE event_draft_pool
                       SET approved=1
                       WHERE tournament_id=?""",
                    (tournament_id,),
                )
                await db.execute(
                    """UPDATE draft_event_settings
                       SET draft_status='draft_ready',updated_at=?
                       WHERE tournament_id=?""",
                    (utc_now(), tournament_id),
                )
        except Exception as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return
        guild = interaction.guild
        if guild is not None:
            for member in selected:
                await self._prompt_team_identity(guild, tournament_id, member.id)
        await self._refresh_public_board(tournament_id)
        await interaction.followup.send(
            "Eight captains are finalized. Teams were created, captains were rostered, and team-identity prompts were sent.",
            ephemeral=True,
        )

    @draft_league.command(name="start-draft", description="Start the 8-team snake draft.")
    async def start_draft(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_commissioner(interaction):
            return
        teams = await self.bot.db.fetchall(
            "SELECT * FROM teams WHERE tournament_id=? ORDER BY id",
            (tournament_id,),
        )
        if len(teams) != 8:
            await interaction.response.send_message(
                "Exactly eight finalized teams are required before the draft can start.",
                ephemeral=True,
            )
            return
        team_ids = [int(team["id"]) for team in teams]
        rounds = 4
        order = build_snake_order(team_ids, rounds)
        now = utc_now()
        await self.bot.db.execute(
            """INSERT INTO draft_state(
               tournament_id,current_pick,status,pick_order,updated_at,
               timer_expires_at,paused,current_round,extension_used_json)
               VALUES(?,0,'active',?,?,NULL,0,1,'{}')
               ON CONFLICT(tournament_id) DO UPDATE SET
               current_pick=0,status='active',pick_order=excluded.pick_order,
               updated_at=excluded.updated_at,
               timer_expires_at=NULL,paused=0,current_round=1,
               extension_used_json='{}'""",
            (tournament_id, json.dumps(order), now),
        )
        await self.bot.db.execute(
            """UPDATE draft_event_settings
               SET draft_status='draft_live',updated_at=?
               WHERE tournament_id=?""",
            (now, tournament_id),
        )
        await interaction.response.send_message(
            "Snake draft is live. The first captain is being prompted now.",
            ephemeral=True,
        )
        await self._refresh_public_board(tournament_id)
        if interaction.guild is not None:
            await self._prompt_current_captain(interaction.guild, tournament_id)

    @draft_league.command(name="resend-pick", description="Resend the active pick prompt to the current captain.")
    async def resend_pick(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside the server.", ephemeral=True)
            return
        await self._prompt_current_captain(interaction.guild, tournament_id)
        await interaction.response.send_message(
            "The active pick prompt was sent again.",
            ephemeral=True,
        )

    @draft_league.command(name="status", description="Show the current snake draft state.")
    async def status(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        settings_row = await self._settings(tournament_id)
        ctx = await self._current_pick_context(tournament_id)
        rows = await self._draft_pool_rows(tournament_id)
        drafted = [row for row in rows if row["drafted_team_id"] is not None]
        reserves = [row for row in rows if row["drafted_team_id"] is None]
        remaining_label, _ = self._pool_summary_labels(settings_row)
        embed = discord.Embed(
            title="Snake Draft League Status",
            color=discord.Color.blurple(),
        )
        if settings_row:
            embed.add_field(name="Phase", value=settings_row["draft_status"], inline=False)
        if ctx and ctx["team_id"] is not None:
            team = await self.bot.db.fetchone("SELECT name FROM teams WHERE id=?", (ctx["team_id"],))
            embed.add_field(
                name="Current Pick",
                value=f"#{ctx['pick_number']} · {team['name'] if team else ctx['team_id']}",
                inline=False,
            )
        embed.add_field(
            name="Player Pool",
            value=f"{len(rows)} total - {len(drafted)} rostered - {len(reserves)} {remaining_label}",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @draft_league.command(name="pause", description="Pause the live snake draft.")
    async def pause(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        reason: str = "Commissioner pause",
    ) -> None:
        if not await require_commissioner(interaction):
            return
        await self.bot.db.execute(
            """UPDATE draft_state
               SET paused=1,updated_at=?
               WHERE tournament_id=? AND status='active'""",
            (utc_now(), tournament_id),
        )
        await interaction.response.send_message(
            f"Draft paused. Reason: {reason}",
            ephemeral=True,
        )

    @draft_league.command(name="resume", description="Resume the live snake draft.")
    async def resume(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_commissioner(interaction):
            return
        await self.bot.db.execute(
            """UPDATE draft_state
               SET paused=0,updated_at=?
               WHERE tournament_id=? AND status='active'""",
            (utc_now(), tournament_id),
        )
        await interaction.response.send_message(
            "Draft resumed.",
            ephemeral=True,
        )
        if interaction.guild is not None:
            await self._prompt_current_captain(interaction.guild, tournament_id)

    @draft_league.command(name="extend-pick", description="Add two minutes to the current captain clock.")
    async def extend_pick(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        state = await self.bot.db.fetchone(
            "SELECT timer_expires_at FROM draft_state WHERE tournament_id=?",
            (tournament_id,),
        )
        if not state:
            await interaction.response.send_message("Draft state was not found.", ephemeral=True)
            return
        base = (
            datetime.fromisoformat(state["timer_expires_at"])
            if state["timer_expires_at"]
            else datetime.now(ZoneInfo(EASTERN))
        )
        new_expiry = (base + timedelta(minutes=2)).replace(microsecond=0).isoformat()
        await self.bot.db.execute(
            """UPDATE draft_state
               SET timer_expires_at=?,updated_at=?
               WHERE tournament_id=?""",
            (new_expiry, utc_now(), tournament_id),
        )
        await interaction.response.send_message(
            f"Current pick extended to {discord_time(new_expiry)}.",
            ephemeral=True,
        )

    @draft_league.command(name="schedule-overview", description="Show the official league and playoff schedule.")
    async def schedule_overview(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return
        settings_row = await self._settings(tournament_id)
        if not settings_row:
            await interaction.response.send_message("That snake draft league was not found.", ephemeral=True)
            return
        embed = discord.Embed(
            title="5v5 Snake Draft League Schedule",
            description="Four teams · two league nights · seeding finals · BO5 playoffs",
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="Draft Night",
            value=f"{discord_time(settings_row['draft_start_at'])}",
            inline=False,
        )
        embed.add_field(
            name="League Night 1",
            value=(
                f"{discord_time(settings_row['league_night_one_at'])}\n"
                "Wave 1: Team A vs Team B · Team C vs Team D\n"
                "Wave 2: Team A vs Team C · Team B vs Team D"
            ),
            inline=False,
        )
        embed.add_field(
            name="League Night 2",
            value=(
                f"{discord_time(settings_row['league_night_two_at'])}\n"
                "Wave 1: Team A vs Team D · Team B vs Team C\n"
                "Wave 2: Preliminary #1 vs #2 · Preliminary #3 vs #4"
            ),
            inline=False,
        )
        embed.add_field(
            name="Playoffs",
            value=(
                f"Semifinals: {discord_time(settings_row['semifinal_at'])}\n"
                "#1 vs #4 · #2 vs #3 · Best of 5\n\n"
                f"Final: {discord_time(settings_row['final_at'])}\n"
                "Semifinal winners · Best of 5"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(DraftLeagueCog(bot))
