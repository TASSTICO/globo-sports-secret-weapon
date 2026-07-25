from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_captain, require_player, require_staff, serialized
from database import utc_now


class ClaimOpeningView(discord.ui.View):
    def __init__(self, cog: "ReplacementCog", opening_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.opening_id = opening_id
        button = discord.ui.Button(
            label="Claim Open Spot",
            emoji="🙋",
            style=discord.ButtonStyle.success,
            custom_id=f"replacement_claim:{opening_id}",
        )
        button.callback = self.claim
        self.add_item(button)

    async def claim(self, interaction: discord.Interaction) -> None:
        await self.cog.claim_opening(interaction, self.opening_id)


class PriorityOfferView(discord.ui.View):
    def __init__(self, cog: "ReplacementCog", offer_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.offer_id = offer_id

        accept = discord.ui.Button(
            label="Accept Spot",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id=f"replacement_offer_accept:{offer_id}",
        )
        decline = discord.ui.Button(
            label="Decline",
            emoji="❌",
            style=discord.ButtonStyle.danger,
            custom_id=f"replacement_offer_decline:{offer_id}",
        )
        accept.callback = self.accept
        decline.callback = self.decline
        self.add_item(accept)
        self.add_item(decline)

    async def accept(self, interaction: discord.Interaction) -> None:
        await self.cog.accept_offer(interaction, self.offer_id)

    async def decline(self, interaction: discord.Interaction) -> None:
        await self.cog.decline_offer(interaction, self.offer_id)


class ReplacementCog(commands.Cog):
    replacement = app_commands.Group(name="replacement", description="Public event replacement queue.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._claim_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            "SELECT id,message_id FROM roster_openings WHERE status='open' AND message_id IS NOT NULL"
        )
        for row in rows:
            self.bot.add_view(ClaimOpeningView(self, row["id"]), message_id=row["message_id"])
        pending = await self.bot.db.fetchall(
            "SELECT id,expires_at FROM replacement_offers "
            "WHERE status='pending' AND opening_id IS NOT NULL"
        )
        for offer in pending:
            self.bot.add_view(PriorityOfferView(self, offer["id"]))
            asyncio.create_task(self._expire_offer_at(offer["id"], offer["expires_at"]))

    async def _post_public_opening(self, opening_id: int) -> None:
        opening = await self.bot.db.fetchone(
            """SELECT o.*,t.name team_name,t.emoji team_emoji
               FROM roster_openings o JOIN teams t ON t.id=o.team_id WHERE o.id=?""",
            (opening_id,),
        )
        if not opening or opening["status"] != "open" or opening["message_id"]:
            return
        channel = self.bot.get_channel(opening["channel_id"]) if opening["channel_id"] else None
        if not isinstance(channel, discord.TextChannel):
            return
        player_cog = self.bot.get_cog("PlayerCog")
        embed = discord.Embed(
            title="🟢 Substitute Spot Available",
            description=(
                f"A spot is now open on **{opening['team_emoji']} {opening['team_name']}**.\n"
                "Eligible substitutes may claim it below. First valid claim wins."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Position",
            value=player_cog.position_label(opening["position"]) if player_cog else opening["position"],
        )
        message = await channel.send(embed=embed, view=ClaimOpeningView(self, opening_id))
        await self.bot.db.execute(
            "UPDATE roster_openings SET message_id=? WHERE id=?",
            (message.id, opening_id),
        )

    async def _offer_next_waiting(self, opening_id: int, offered_by: int) -> bool:
        opening = await self.bot.db.fetchone(
            """SELECT o.*,t.name team_name,t.emoji team_emoji
               FROM roster_openings o
               JOIN teams t ON t.id=o.team_id
               WHERE o.id=?""",
            (opening_id,),
        )
        if not opening or opening["status"] not in ("reserved", "open"):
            return False

        queued = await self.bot.db.fetchone(
            """SELECT * FROM replacement_queue
               WHERE tournament_id=? AND status='waiting' AND user_id<>?
               ORDER BY joined_at,id LIMIT 1""",
            (opening["tournament_id"], opening["absent_user_id"]),
        )
        if not queued:
            await self.bot.db.execute(
                "UPDATE roster_openings SET status='open' WHERE id=?",
                (opening_id,),
            )
            await self._post_public_opening(opening_id)
            return False

        await self.bot.db.execute(
            "UPDATE roster_openings SET status='reserved' WHERE id=?",
            (opening_id,),
        )
        expires_at = (
            datetime.now(timezone.utc) + timedelta(minutes=5)
        ).isoformat()
        offer_id = await self.bot.db.execute(
            """INSERT INTO replacement_offers(
               queue_id,team_id,offered_by,status,expires_at,created_at,opening_id)
               VALUES(?,?,?,'pending',?,?,?)""",
            (
                queued["id"],
                opening["team_id"],
                offered_by,
                expires_at,
                utc_now(),
                opening_id,
            ),
        )
        await self.bot.db.execute(
            "UPDATE replacement_queue SET status='offered',updated_at=? WHERE id=?",
            (utc_now(), queued["id"]),
        )

        guild = self.bot.get_guild(opening["guild_id"])
        member = guild.get_member(queued["user_id"]) if guild else None
        if guild and member is None:
            try:
                member = await guild.fetch_member(queued["user_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                member = None
        channel = (
            guild.get_channel(opening["channel_id"])
            if guild and opening["channel_id"]
            else None
        )
        if member and isinstance(channel, discord.TextChannel):
            try:
                expires_timestamp = int(
                    datetime.fromisoformat(expires_at).timestamp()
                )
                player_cog = self.bot.get_cog("PlayerCog")
                position = (
                    player_cog.position_label(opening["position"])
                    if player_cog
                    else opening["position"]
                )
                embed = discord.Embed(
                    title="⏳ Priority Substitute Offer",
                    description=(
                        f"{member.mention} is next in the substitute queue and has "
                        "**5 minutes** to claim this roster spot.\n\n"
                        "Everyone can see this offer, but only the tagged substitute "
                        "can accept it during the priority window."
                    ),
                    color=discord.Color.gold(),
                )
                embed.add_field(
                    name="🏟️ Team",
                    value=f"{opening['team_emoji']} **{opening['team_name']}**",
                    inline=True,
                )
                embed.add_field(
                    name="📍 Position",
                    value=position,
                    inline=True,
                )
                embed.add_field(
                    name="⏰ Priority Expires",
                    value=f"<t:{expires_timestamp}:R>",
                    inline=True,
                )
                embed.add_field(
                    name="Your Action",
                    value=(
                        "Use **Accept Spot** or **Decline** below. Only the "
                        "tagged substitute can use these buttons."
                    ),
                    inline=False,
                )
                embed.set_footer(
                    text="If passed, the next substitute receives their own five-minute window."
                )
                view = PriorityOfferView(self, offer_id)
                message = await channel.send(
                    content=member.mention,
                    embed=embed,
                    view=view,
                )
                self.bot.add_view(view)
                try:
                    await member.send(
                        "⏳ Your Globo Sports substitute priority window is open.\n"
                        f"Accept or decline here: {message.jump_url}"
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass
                asyncio.create_task(
                    self._expire_offer_at(offer_id, expires_at)
                )
                return True
            except discord.HTTPException:
                pass

        await self.bot.db.execute(
            "UPDATE replacement_offers SET status='undeliverable',responded_at=? WHERE id=?",
            (utc_now(), offer_id),
        )
        await self.bot.db.execute(
            "UPDATE replacement_queue SET status='undeliverable',updated_at=? WHERE id=?",
            (utc_now(), queued["id"]),
        )
        return await self._offer_next_waiting(opening_id, offered_by)

    async def _release_offer(self, offer_id: int, status: str) -> None:
        offer = await self.bot.db.fetchone(
            "SELECT * FROM replacement_offers WHERE id=?", (offer_id,)
        )
        if not offer or offer["status"] != "pending":
            return
        await self.bot.db.execute(
            "UPDATE replacement_offers SET status=?,responded_at=? WHERE id=?",
            (status, utc_now(), offer_id),
        )
        await self.bot.db.execute(
            "UPDATE replacement_queue SET status=?,updated_at=? WHERE id=?",
            (status, utc_now(), offer["queue_id"]),
        )
        if offer["opening_id"]:
            await self.bot.db.execute(
                "UPDATE roster_openings SET status='reserved' WHERE id=? AND status='reserved'",
                (offer["opening_id"],),
            )
            await self._offer_next_waiting(
                offer["opening_id"],
                offer["offered_by"],
            )

    async def _expire_offer_at(self, offer_id: int, expires_at: str) -> None:
        expires = datetime.fromisoformat(expires_at)
        delay = max(0.0, (expires - datetime.now(timezone.utc)).total_seconds())
        await asyncio.sleep(delay)
        await self._release_offer(offer_id, "expired")

    async def offer_backout_spot(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        """Reserve a vacated roster slot for the earliest waiting substitute."""
        roster = await self.bot.db.fetchone(
            """SELECT r.*,t.name team_name,t.emoji team_emoji
               FROM roster_members r JOIN teams t ON t.id=r.team_id
               WHERE r.tournament_id=? AND r.user_id=? LIMIT 1""",
            (tournament_id, interaction.user.id),
        )
        if not roster:
            return
        existing = await self.bot.db.fetchone(
            "SELECT id FROM roster_openings WHERE roster_member_id=? "
            "AND status IN ('reserved','open')",
            (roster["id"],),
        )
        if existing:
            return
        panel = await self.bot.db.fetchone(
            "SELECT channel_id FROM panels WHERE tournament_id=? "
            "AND panel_type IN ('checkin','registration') ORDER BY "
            "CASE panel_type WHEN 'checkin' THEN 0 ELSE 1 END LIMIT 1",
            (tournament_id,),
        )
        opening_id = await self.bot.db.execute(
            """INSERT INTO roster_openings(
               guild_id,tournament_id,team_id,roster_member_id,absent_user_id,
               absent_display_name,position,status,posted_by,channel_id,created_at)
               VALUES(?,?,?,?,?,?,?,'reserved',?,?,?)""",
            (
                interaction.guild_id, tournament_id, roster["team_id"], roster["id"],
                interaction.user.id, roster["display_name"], roster["position"],
                interaction.user.id, panel["channel_id"] if panel else interaction.channel_id,
                utc_now(),
            ),
        )
        await self._offer_next_waiting(opening_id, interaction.user.id)

    async def release_unchecked_players(
        self,
        guild: discord.Guild,
        tournament_id: int,
        *,
        actor_id: int = 0,
    ) -> tuple[int, int]:
        """Release every starter who gave no response before check-in closed."""
        roster_rows = await self.bot.db.fetchall(
            """SELECT r.*,t.name team_name,t.emoji team_emoji
               FROM roster_members r
               JOIN teams t ON t.id=r.team_id
               LEFT JOIN checkins c
                 ON c.tournament_id=r.tournament_id
                AND c.user_id=r.user_id
               WHERE r.tournament_id=?
                 AND r.is_sub=0
                 AND r.user_id IS NOT NULL
                 AND c.user_id IS NULL
               ORDER BY r.team_id,r.id""",
            (tournament_id,),
        )
        panel = await self.bot.db.fetchone(
            """SELECT channel_id FROM panels
               WHERE tournament_id=?
                 AND panel_type IN ('checkin','registration')
               ORDER BY CASE panel_type WHEN 'checkin' THEN 0 ELSE 1 END
               LIMIT 1""",
            (tournament_id,),
        )
        channel_id = panel["channel_id"] if panel else None
        released = 0
        skipped = 0
        for roster in roster_rows:
            existing = await self.bot.db.fetchone(
                """SELECT id FROM roster_openings
                   WHERE roster_member_id=?
                     AND status IN ('reserved','open','claimed')""",
                (roster["id"],),
            )
            if existing:
                skipped += 1
                continue
            opening_id = await self.bot.db.execute(
                """INSERT INTO roster_openings(
                       guild_id,tournament_id,team_id,roster_member_id,
                       absent_user_id,absent_display_name,position,status,
                       posted_by,channel_id,created_at
                   ) VALUES(?,?,?,?,?,?,?,'reserved',?,?,?)""",
                (
                    guild.id,
                    tournament_id,
                    roster["team_id"],
                    roster["id"],
                    roster["user_id"],
                    roster["display_name"],
                    roster["position"],
                    actor_id,
                    channel_id,
                    utc_now(),
                ),
            )
            await self.bot.db.execute(
                """INSERT INTO checkins(
                       tournament_id,user_id,display_name,status,updated_at
                   ) VALUES(?,?,?,'no_response_released',?)
                   ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                       display_name=excluded.display_name,
                       status=excluded.status,
                       updated_at=excluded.updated_at""",
                (
                    tournament_id,
                    roster["user_id"],
                    roster["display_name"],
                    utc_now(),
                ),
            )
            await self._offer_next_waiting(opening_id, actor_id)
            released += 1

        await self.bot.db.audit(
            guild.id,
            actor_id,
            "replacement.release_unchecked",
            (
                f"event={tournament_id}; released={released}; "
                f"already_handled={skipped}"
            ),
        )
        return released, skipped

    async def _is_verified(self, interaction: discord.Interaction) -> bool:
        if not isinstance(interaction.user, discord.Member) or not interaction.guild_id:
            return False
        configured = await self.bot.db.get_setting(interaction.guild_id, "player_role_id")
        if configured and any(role.id == int(configured) for role in interaction.user.roles):
            return True
        accepted_names = {"verified", "verified player", "🟢 verified player"}
        return any(role.name.strip().casefold() in accepted_names for role in interaction.user.roles)

    async def _refresh_after_swap(self, interaction: discord.Interaction, tournament_id: int,
                                  team_id: int) -> None:
        if interaction.guild:
            teams = self.bot.get_cog("TeamCog")
            if teams and hasattr(teams, "_sync_headquarters"):
                await teams._sync_headquarters(interaction.guild, team_id)
            checkin = self.bot.get_cog("CheckinCog")
            if checkin and hasattr(checkin, "refresh_panel"):
                await checkin.refresh_panel(interaction.guild, tournament_id)

    @serialized("_claim_lock")
    async def claim_opening(self, interaction: discord.Interaction, opening_id: int) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._is_verified(interaction):
            await interaction.followup.send(
                "Only members with the **🟢 Verified Player** role can claim this spot.",
                ephemeral=True,
            )
            return
        player_cog = self.bot.get_cog("PlayerCog")
        registered_position = (
            await player_cog.registered_position(interaction.user)
            if player_cog and isinstance(interaction.user, discord.Member) else None
        )
        if not registered_position:
            await interaction.followup.send(
                "Choose exactly one registered Position role—🧤 Goalkeeper, 🛡️ Defender, "
                "🧠 Midfielder, or ⚔️ Attacker—before claiming a spot.",
                ephemeral=True,
            )
            return
        # Once priority windows have ended, the public button is intentionally
        # fair game for any verified, positioned, non-rostered player. Expired
        # priority substitutes remain eligible instead of being locked out.
        db = self.bot.db.connection
        assert db
        claimed = None
        error = None
        async with self.bot.db._write_lock:
            await db.execute("BEGIN IMMEDIATE")
            try:
                opening = await (await db.execute(
                    "SELECT * FROM roster_openings WHERE id=? AND guild_id=?",
                    (opening_id, interaction.guild_id),
                )).fetchone()
                if not opening or opening["status"] != "open":
                    error = "That spot has already been claimed or closed."
                elif await (await db.execute(
                    "SELECT id FROM roster_members WHERE tournament_id=? AND user_id=?",
                    (opening["tournament_id"], interaction.user.id),
                )).fetchone():
                    error = "You are already rostered in this tournament."
                else:
                    cursor = await db.execute(
                        """UPDATE roster_openings SET status='claimed',claimed_by=?,claimed_display_name=?,claimed_at=?
                           WHERE id=? AND status='open'""",
                        (interaction.user.id, interaction.user.display_name, utc_now(), opening_id),
                    )
                    if cursor.rowcount != 1:
                        error = "Someone else claimed this spot first."
                    else:
                        await db.execute(
                            """UPDATE roster_members SET user_id=?,display_name=?,position=?,is_sub=0
                               WHERE id=? AND tournament_id=? AND team_id=?""",
                            (interaction.user.id, interaction.user.display_name, registered_position,
                             opening["roster_member_id"],
                             opening["tournament_id"], opening["team_id"]),
                        )
                        if opening["absent_user_id"]:
                            await db.execute(
                                "DELETE FROM checkins WHERE tournament_id=? AND user_id=?",
                                (opening["tournament_id"], opening["absent_user_id"]),
                            )
                        await db.execute(
                            """INSERT INTO registrations(tournament_id,user_id,display_name,status,registered_at,updated_at)
                               VALUES(?,?,?,'registered',?,?) ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                               display_name=excluded.display_name,status='registered',updated_at=excluded.updated_at""",
                            (opening["tournament_id"], interaction.user.id, interaction.user.display_name,
                             utc_now(), utc_now()),
                        )
                        await db.execute(
                            """INSERT INTO replacement_queue(guild_id,tournament_id,user_id,display_name,
                               preferred_positions,note,status,joined_at,updated_at) VALUES(?,?,?,?,?,'Public claim','placed',?,?)
                               ON CONFLICT(tournament_id,user_id) DO UPDATE SET display_name=excluded.display_name,
                               status='placed',updated_at=excluded.updated_at""",
                            (interaction.guild_id, opening["tournament_id"], interaction.user.id,
                             interaction.user.display_name, registered_position, utc_now(), utc_now()),
                        )
                        claimed = opening
                if error:
                    await db.rollback()
                else:
                    await db.commit()
            except Exception:
                await db.rollback()
                raise
        if error:
            await interaction.followup.send(error, ephemeral=True)
            return
        await self.bot.db.audit(
            interaction.guild_id, interaction.user.id, "replacement.public_claim",
            f"opening={opening_id}; team={claimed['team_id']}; replaced={claimed['absent_display_name']}",
        )
        await self._refresh_after_swap(interaction, claimed["tournament_id"], claimed["team_id"])
        team = await self.bot.db.fetchone("SELECT name FROM teams WHERE id=?", (claimed["team_id"],))
        embed = discord.Embed(
            title="✅ Roster Spot Claimed",
            description=f"{interaction.user.mention} has joined **{team['name']}**.",
            color=discord.Color.green(),
        )
        embed.add_field(
            name="Position",
            value=player_cog.position_label(registered_position),
        )
        try:
            await interaction.message.edit(embed=embed, view=None)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass
        await interaction.followup.send(
            f"You claimed the open spot on **{team['name']}**. The official roster is updated.", ephemeral=True)

    @replacement.command(name="post-opening", description="Post a verified-player button for an absent roster spot.")
    async def post_opening(self, interaction: discord.Interaction, tournament_id: int,
                           team_id: int, absent_player: discord.Member):
        if not await require_captain(interaction, tournament_id):
            return
        team = await self.bot.db.fetchone(
            "SELECT * FROM teams WHERE id=? AND tournament_id=?", (team_id, tournament_id))
        if not team:
            await interaction.response.send_message("Team not found.", ephemeral=True)
            return
        if not await require_staff(interaction, silent=True) and team["captain_id"] != interaction.user.id:
            await interaction.response.send_message("Captains may only post openings for their own team.", ephemeral=True)
            return
        roster = await self.bot.db.fetchone(
            "SELECT * FROM roster_members WHERE tournament_id=? AND team_id=? AND user_id=?",
            (tournament_id, team_id, absent_player.id),
        )
        if not roster:
            await interaction.response.send_message("That player is not on this team's roster.", ephemeral=True)
            return
        player_cog = self.bot.get_cog("PlayerCog")
        position = (
            await player_cog.registered_position(absent_player)
            if player_cog else None
        )
        if not position:
            await interaction.response.send_message(
                "That player must have exactly one registered Position role.",
                ephemeral=True,
            )
            return
        if roster["position"] != position:
            await self.bot.db.execute(
                "UPDATE roster_members SET position=? WHERE id=?",
                (position, roster["id"]),
            )
        await interaction.response.defer(thinking=True)
        try:
            opening_id = await self.bot.db.execute(
                """INSERT INTO roster_openings(guild_id,tournament_id,team_id,roster_member_id,
                   absent_user_id,absent_display_name,position,status,posted_by,created_at)
                   VALUES(?,?,?,?,?,?,?,'open',?,?)""",
                (interaction.guild_id, tournament_id, team_id, roster["id"], absent_player.id,
                 roster["display_name"], position[:100], interaction.user.id, utc_now()),
            )
        except Exception:
            await interaction.followup.send("An open claim panel already exists for that roster spot.", ephemeral=True)
            return
        embed = discord.Embed(
            title="🏟️ Verified Player Needed",
            description=f"**{team['name']}** has one open tournament roster spot.",
            color=discord.Color.gold(),
        )
        embed.add_field(name="Event", value=f"Tournament {tournament_id}")
        embed.add_field(name="Position", value=player_cog.position_label(position))
        embed.add_field(
            name="How to claim",
            value="Press **Claim Open Spot**. You must have the Verified/Player role and not already be rostered.",
            inline=False,
        )
        view = ClaimOpeningView(self, opening_id)
        message = await interaction.followup.send(embed=embed, view=view, wait=True)
        await self.bot.db.execute(
            "UPDATE roster_openings SET channel_id=?,message_id=? WHERE id=?",
            (message.channel.id, message.id, opening_id),
        )
        self.bot.add_view(view, message_id=message.id)
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "replacement.opening_posted",
                                f"opening={opening_id}; team={team_id}; absent={absent_player.id}")

    @replacement.command(name="openings", description="List unclaimed public roster openings.")
    async def openings(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """SELECT o.id,o.position,o.created_at,t.name FROM roster_openings o JOIN teams t ON t.id=o.team_id
               WHERE o.guild_id=? AND o.tournament_id=? AND o.status='open' ORDER BY o.created_at""",
            (interaction.guild_id, tournament_id),
        )
        player_cog = self.bot.get_cog("PlayerCog")
        lines = [
            f"`{row['id']}` **{row['name']}** — "
            f"{player_cog.position_label(row['position']) if player_cog else row['position']}"
            for row in rows
        ]
        await interaction.response.send_message("\n".join(lines) if lines else "There are no open roster spots.")

    @replacement.command(
        name="set-priority",
        description="Set the first and second substitutes for an event.",
    )
    async def set_priority(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        first: discord.Member,
        second: discord.Member,
    ):
        if not await require_staff(interaction):
            return
        if first.id == second.id:
            await interaction.response.send_message(
                "Choose two different substitutes.",
                ephemeral=True,
            )
            return
        event = await self.bot.db.fetchone(
            "SELECT id FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        rostered = await self.bot.db.fetchall(
            """SELECT user_id FROM roster_members
               WHERE tournament_id=? AND user_id IN (?,?)""",
            (tournament_id, first.id, second.id),
        )
        if not event or rostered:
            await interaction.response.send_message(
                "Event not found, or one of those players is already rostered.",
                ephemeral=True,
            )
            return

        player_cog = self.bot.get_cog("PlayerCog")
        first_position = (
            await player_cog.registered_position(first) if player_cog else None
        )
        second_position = (
            await player_cog.registered_position(second) if player_cog else None
        )
        base = datetime.now(timezone.utc)
        rows = (
            (first, first_position, base.isoformat()),
            (second, second_position, (base + timedelta(microseconds=1)).isoformat()),
        )
        for member, position, joined_at in rows:
            await self.bot.db.execute(
                """INSERT INTO replacement_queue(
                   guild_id,tournament_id,user_id,display_name,
                   preferred_positions,note,status,joined_at,updated_at)
                   VALUES(?,?,?,?,?,?,'waiting',?,?)
                   ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                   display_name=excluded.display_name,
                   preferred_positions=excluded.preferred_positions,
                   note=excluded.note,status='waiting',
                   joined_at=excluded.joined_at,updated_at=excluded.updated_at""",
                (
                    interaction.guild_id,
                    tournament_id,
                    member.id,
                    member.display_name,
                    position or "",
                    "Staff priority substitute",
                    joined_at,
                    utc_now(),
                ),
            )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "replacement.priority_set",
            f"event={tournament_id}; first={first.id}; second={second.id}",
        )
        warnings = []
        if not first_position:
            warnings.append(f"{first.mention} needs one registered Position role.")
        if not second_position:
            warnings.append(f"{second.mention} needs one registered Position role.")
        embed = discord.Embed(
            title="✅ Substitute Priority Saved",
            description=(
                f"**1.** {first.mention}\n"
                f"**2.** {second.mention}\n\n"
                "Each player receives a public, tagged five-minute priority window "
                "in this order. The spot opens to all eligible substitutes afterward."
            ),
            color=discord.Color.green(),
        )
        if warnings:
            embed.add_field(
                name="⚠️ Position Check",
                value="\n".join(warnings),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @replacement.command(name="join", description="Join an event's public replacement queue.")
    async def join(self, interaction: discord.Interaction, tournament_id: int,
                   note: str = ""):
        if not await require_player(interaction):
            return
        event = await self.bot.db.fetchone(
            "SELECT id FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        roster = await self.bot.db.fetchone(
            "SELECT id FROM roster_members WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        if not event or roster:
            await interaction.response.send_message(
                "Event not found, or you are already rostered.", ephemeral=True)
            return
        player_cog = self.bot.get_cog("PlayerCog")
        preferred_positions = (
            await player_cog.registered_position(interaction.user)
            if player_cog else None
        )
        if not preferred_positions:
            await interaction.response.send_message(
                "Choose exactly one Position role before joining the replacement queue.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """INSERT INTO replacement_queue(guild_id,tournament_id,user_id,display_name,
               preferred_positions,note,status,joined_at,updated_at) VALUES(?,?,?,?,?,?,'waiting',?,?)
               ON CONFLICT(tournament_id,user_id) DO UPDATE SET display_name=excluded.display_name,
               preferred_positions=excluded.preferred_positions,note=excluded.note,status='waiting',
               updated_at=excluded.updated_at""",
            (interaction.guild_id, tournament_id, interaction.user.id,
             interaction.user.display_name, preferred_positions[:100], note[:300], utc_now(), utc_now()),
        )
        await interaction.response.send_message("You are now in the public replacement queue.", ephemeral=True)

    @replacement.command(name="leave", description="Leave an event's replacement queue.")
    async def leave(self, interaction: discord.Interaction, tournament_id: int):
        await self.bot.db.execute(
            "UPDATE replacement_queue SET status='withdrawn',updated_at=? WHERE tournament_id=? AND user_id=?",
            (utc_now(), tournament_id, interaction.user.id),
        )
        await interaction.response.send_message("You left the replacement queue.", ephemeral=True)

    @replacement.command(name="list", description="Show the public waiting list for an event.")
    async def list_queue(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """SELECT display_name,preferred_positions,joined_at FROM replacement_queue
               WHERE guild_id=? AND tournament_id=? AND status='waiting' ORDER BY joined_at LIMIT 50""",
            (interaction.guild_id, tournament_id),
        )
        player_cog = self.bot.get_cog("PlayerCog")
        lines = [
            f"**{i}. {r['display_name']}** — "
            f"{player_cog.position_label(r['preferred_positions']) if player_cog else r['preferred_positions']}"
            for i, r in enumerate(rows, 1)
        ]
        await interaction.response.send_message(
            "\n".join(lines) if lines else "The replacement queue is empty.")

    @replacement.command(name="offer", description="Offer a queued player a place on a team.")
    async def offer(self, interaction: discord.Interaction, tournament_id: int,
                    member: discord.Member, team_id: int, expires_minutes: app_commands.Range[int, 5, 1440] = 30):
        if not await require_captain(interaction, tournament_id):
            return
        team = await self.bot.db.fetchone("SELECT * FROM teams WHERE id=? AND tournament_id=?", (team_id, tournament_id))
        if not team:
            await interaction.response.send_message("Team not found.", ephemeral=True)
            return
        if not await require_staff(interaction, silent=True) and team["captain_id"] != interaction.user.id:
            await interaction.response.send_message("Captains may only offer for their own team.", ephemeral=True)
            return
        queued = await self.bot.db.fetchone(
            "SELECT * FROM replacement_queue WHERE tournament_id=? AND user_id=? AND status='waiting'",
            (tournament_id, member.id),
        )
        if not queued:
            await interaction.response.send_message("That player is not waiting in this queue.", ephemeral=True)
            return
        expires = (datetime.now(timezone.utc) + timedelta(minutes=expires_minutes)).isoformat()
        offer_id = await self.bot.db.execute(
            """INSERT INTO replacement_offers(queue_id,team_id,offered_by,status,expires_at,created_at)
               VALUES(?,?,?,'pending',?,?)""",
            (queued["id"], team_id, interaction.user.id, expires, utc_now()),
        )
        await self.bot.db.execute("UPDATE replacement_queue SET status='offered',updated_at=? WHERE id=?",
                                  (utc_now(), queued["id"]))
        await interaction.response.send_message(
            f"Offer `{offer_id}` created for {member.mention}. They can use `/replacement accept`.")

    @replacement.command(name="accept", description="Accept your pending team offer.")
    async def accept(self, interaction: discord.Interaction, offer_id: int):
        await self.accept_offer(interaction, offer_id)

    @serialized("_claim_lock")
    async def accept_offer(
        self,
        interaction: discord.Interaction,
        offer_id: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        row = await self.bot.db.fetchone(
            """SELECT o.*,q.user_id,q.tournament_id,q.display_name,q.preferred_positions FROM replacement_offers o
               JOIN replacement_queue q ON q.id=o.queue_id WHERE o.id=?""", (offer_id,))
        if not row or row["user_id"] != interaction.user.id or row["status"] != "pending":
            await interaction.followup.send(
                "This priority offer is not available to you, or it has already been handled.",
                ephemeral=True,
            )
            return
        if row["expires_at"] <= utc_now():
            await self._release_offer(offer_id, "expired")
            await interaction.followup.send(
                "That priority window expired. You may still use the public "
                "**Claim Open Spot** button if the opening becomes public.",
                ephemeral=True,
            )
            return
        if not await self._is_verified(interaction):
            await interaction.followup.send(
                "You need the **🟢 Verified Player** role to accept this spot.",
                ephemeral=True,
            )
            return
        player_cog = self.bot.get_cog("PlayerCog")
        registered_position = (
            await player_cog.registered_position(interaction.user)
            if player_cog and isinstance(interaction.user, discord.Member)
            else None
        )
        if not registered_position:
            await interaction.followup.send(
                "Choose exactly one Position role—🧤 Goalkeeper, 🛡️ Defender, "
                "🧠 Midfielder, or ⚔️ Attacker—then press **Accept Spot** again.",
                ephemeral=True,
            )
            return
        db = self.bot.db.connection
        await db.execute("BEGIN IMMEDIATE")
        opening = None
        try:
            if row["opening_id"]:
                opening = await (await db.execute(
                    "SELECT * FROM roster_openings WHERE id=? AND status='reserved'",
                    (row["opening_id"],),
                )).fetchone()
                if not opening:
                    await db.rollback()
                    await interaction.followup.send(
                        "That roster spot is no longer available.", ephemeral=True
                    )
                    return
                await db.execute(
                    """UPDATE roster_members SET user_id=?,display_name=?,position=?,is_sub=0
                       WHERE id=?""",
                    (
                        row["user_id"], row["display_name"], registered_position,
                        opening["roster_member_id"],
                    ),
                )
                await db.execute(
                    """UPDATE roster_openings SET status='claimed',claimed_by=?,
                        claimed_display_name=?,claimed_at=? WHERE id=?""",
                    (row["user_id"], row["display_name"], utc_now(), opening["id"]),
                )
                if opening["absent_user_id"]:
                    await db.execute(
                        "DELETE FROM checkins WHERE tournament_id=? AND user_id=?",
                        (row["tournament_id"], opening["absent_user_id"]),
                    )
            else:
                await db.execute(
                    """INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub)
                       VALUES(?,?,?,?,?,1)""",
                    (
                        row["tournament_id"], row["team_id"], row["user_id"],
                        row["display_name"], registered_position,
                    ),
                )
            await db.execute("UPDATE replacement_offers SET status='accepted',responded_at=? WHERE id=?",
                             (utc_now(), offer_id))
            await db.execute("UPDATE replacement_queue SET status='placed',updated_at=? WHERE id=?",
                             (utc_now(), row["queue_id"]))
            await db.execute(
                """INSERT INTO registrations(
                       tournament_id,user_id,display_name,status,registered_at,updated_at
                   ) VALUES(?,?,?,'registered',?,?)
                   ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                       display_name=excluded.display_name,
                       status='registered',updated_at=excluded.updated_at""",
                (
                    row["tournament_id"],
                    row["user_id"],
                    row["display_name"],
                    utc_now(),
                    utc_now(),
                ),
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "replacement.accept", str(offer_id))
        if opening:
            await self._refresh_after_swap(
                interaction,
                row["tournament_id"],
                opening["team_id"],
            )
        if interaction.message:
            try:
                accepted_embed = discord.Embed(
                    title="✅ Priority Spot Accepted",
                    description=(
                        f"{interaction.user.mention} accepted the roster spot. "
                        "The official lineup has been updated."
                    ),
                    color=discord.Color.green(),
                )
                await interaction.message.edit(embed=accepted_embed, view=None)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass
        await interaction.followup.send(
            "✅ Offer accepted. You now hold the open roster spot.", ephemeral=True
        )

    @replacement.command(name="decline", description="Decline your pending team offer.")
    async def decline(self, interaction: discord.Interaction, offer_id: int):
        await self.decline_offer(interaction, offer_id)

    async def decline_offer(
        self,
        interaction: discord.Interaction,
        offer_id: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        row = await self.bot.db.fetchone(
            """SELECT o.*,q.user_id FROM replacement_offers o JOIN replacement_queue q ON q.id=o.queue_id
               WHERE o.id=?""", (offer_id,))
        if not row or row["user_id"] != interaction.user.id or row["status"] != "pending":
            await interaction.followup.send(
                "This priority offer is not available to you, or it has already been handled.",
                ephemeral=True,
            )
            return
        await self._release_offer(offer_id, "declined")
        if interaction.message:
            try:
                declined_embed = discord.Embed(
                    title="❌ Priority Offer Declined",
                    description=(
                        f"{interaction.user.mention} declined. The next "
                        "substitute is being offered the spot."
                    ),
                    color=discord.Color.orange(),
                )
                await interaction.message.edit(embed=declined_embed, view=None)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass
        await interaction.followup.send(
            "Offer declined. The next eligible substitute is being contacted.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ReplacementCog(bot))
