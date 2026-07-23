from __future__ import annotations

from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_captain, require_player, require_staff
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


class ReplacementCog(commands.Cog):
    replacement = app_commands.Group(name="replacement", description="Public event replacement queue.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            "SELECT id,message_id FROM roster_openings WHERE status='open' AND message_id IS NOT NULL"
        )
        for row in rows:
            self.bot.add_view(ClaimOpeningView(self, row["id"]), message_id=row["message_id"])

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

    async def claim_opening(self, interaction: discord.Interaction, opening_id: int) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await self._is_verified(interaction):
            await interaction.followup.send(
                "Only members with the **🟢 Verified Player** role can claim this spot.",
                ephemeral=True,
            )
            return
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
                            """UPDATE roster_members SET user_id=?,display_name=?,is_sub=0
                               WHERE id=? AND tournament_id=? AND team_id=?""",
                            (interaction.user.id, interaction.user.display_name, opening["roster_member_id"],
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
                             interaction.user.display_name, opening["position"], utc_now(), utc_now()),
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
        embed.add_field(name="Position", value=claimed["position"] or "Flexible")
        try:
            await interaction.message.edit(embed=embed, view=None)
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass
        await interaction.followup.send(
            f"You claimed the open spot on **{team['name']}**. The official roster is updated.", ephemeral=True)

    @replacement.command(name="post-opening", description="Post a verified-player button for an absent roster spot.")
    async def post_opening(self, interaction: discord.Interaction, tournament_id: int,
                           team_id: int, absent_player: discord.Member,
                           position: str = "Flexible"):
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
        embed.add_field(name="Position", value=position or roster["position"] or "Flexible")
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
        lines = [f"`{row['id']}` **{row['name']}** — {row['position']}" for row in rows]
        await interaction.response.send_message("\n".join(lines) if lines else "There are no open roster spots.")

    @replacement.command(name="join", description="Join an event's public replacement queue.")
    async def join(self, interaction: discord.Interaction, tournament_id: int,
                   preferred_positions: str = "Flexible", note: str = ""):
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
        lines = [f"**{i}. {r['display_name']}** — {r['preferred_positions']}" for i, r in enumerate(rows, 1)]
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
        row = await self.bot.db.fetchone(
            """SELECT o.*,q.user_id,q.tournament_id,q.display_name FROM replacement_offers o
               JOIN replacement_queue q ON q.id=o.queue_id WHERE o.id=?""", (offer_id,))
        if not row or row["user_id"] != interaction.user.id or row["status"] != "pending":
            await interaction.response.send_message("Pending offer not found.", ephemeral=True)
            return
        if row["expires_at"] <= utc_now():
            await self.bot.db.execute("UPDATE replacement_offers SET status='expired',responded_at=? WHERE id=?",
                                      (utc_now(), offer_id))
            await self.bot.db.execute("UPDATE replacement_queue SET status='waiting',updated_at=? WHERE id=?",
                                      (utc_now(), row["queue_id"]))
            await interaction.response.send_message("That offer expired.", ephemeral=True)
            return
        db = self.bot.db.connection
        await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute(
                """INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub)
                   VALUES(?,?,?,?, 'Flexible',1)""",
                (row["tournament_id"], row["team_id"], row["user_id"], row["display_name"]),
            )
            await db.execute("UPDATE replacement_offers SET status='accepted',responded_at=? WHERE id=?",
                             (utc_now(), offer_id))
            await db.execute("UPDATE replacement_queue SET status='placed',updated_at=? WHERE id=?",
                             (utc_now(), row["queue_id"]))
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "replacement.accept", str(offer_id))
        await interaction.response.send_message("Offer accepted; you were added as a substitute.", ephemeral=True)

    @replacement.command(name="decline", description="Decline your pending team offer.")
    async def decline(self, interaction: discord.Interaction, offer_id: int):
        row = await self.bot.db.fetchone(
            """SELECT o.*,q.user_id FROM replacement_offers o JOIN replacement_queue q ON q.id=o.queue_id
               WHERE o.id=?""", (offer_id,))
        if not row or row["user_id"] != interaction.user.id or row["status"] != "pending":
            await interaction.response.send_message("Pending offer not found.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE replacement_offers SET status='declined',responded_at=? WHERE id=?",
                                  (utc_now(), offer_id))
        await self.bot.db.execute("UPDATE replacement_queue SET status='waiting',updated_at=? WHERE id=?",
                                  (utc_now(), row["queue_id"]))
        await interaction.response.send_message("Offer declined; you remain in the queue.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(ReplacementCog(bot))
