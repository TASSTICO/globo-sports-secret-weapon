from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from competition_integrity import team_has_official_history


class TeamCog(commands.Cog):
    team = app_commands.Group(name="team", description="Team and roster management.")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _roster_limit(self, tournament_id: int) -> int:
        event = await self.bot.db.fetchone("SELECT mode FROM tournaments WHERE id=?", (tournament_id,))
        return {"1v1": 1, "3v3": 3, "5v5": 5}.get(event["mode"].lower() if event else "", 5)

    async def _has_capacity(self, tournament_id: int, team_id: int, additions: int) -> tuple[bool, int, int]:
        limit = await self._roster_limit(tournament_id)
        row = await self.bot.db.fetchone(
            "SELECT COUNT(*) total FROM roster_members WHERE tournament_id=? AND team_id=? AND is_sub=0",
            (tournament_id, team_id))
        current = row["total"]
        return current + additions <= limit, current, limit

    async def _sync_headquarters(self, guild: discord.Guild, team_id: int) -> bool:
        team = await self.bot.db.fetchone("SELECT * FROM teams WHERE id=?", (team_id,))
        hq = await self.bot.db.fetchone("SELECT * FROM team_headquarters WHERE team_id=?", (team_id,))
        if not team or not hq:
            return False
        category = guild.get_channel(hq["category_id"]) if hq["category_id"] else None
        text = guild.get_channel(hq["text_channel_id"]) if hq["text_channel_id"] else None
        voice = guild.get_channel(hq["voice_channel_id"]) if hq["voice_channel_id"] else None
        roster = await self.bot.db.fetchall(
            "SELECT user_id FROM roster_members WHERE team_id=? AND user_id IS NOT NULL", (team_id,))
        allowed = {row["user_id"] for row in roster}
        if team["captain_id"]:
            allowed.add(team["captain_id"])
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
        if guild.me:
            overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, manage_channels=True)
        for user_id in allowed:
            member = guild.get_member(user_id)
            if member:
                overwrites[member] = discord.PermissionOverwrite(view_channel=True, send_messages=True, connect=True)
        try:
            if category:
                await category.edit(name=f"{team['name']} HQ", overwrites=overwrites,
                                    reason="Globo roster/headquarters synchronization")
            if text:
                await text.edit(sync_permissions=True, reason="Globo roster synchronization")
            if voice:
                await voice.edit(sync_permissions=True, reason="Globo roster synchronization")
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            return False
        return True

    async def get_team(self, tournament_id: int, team_id: int):
        return await self.bot.db.fetchone(
            "SELECT * FROM teams WHERE id=? AND tournament_id=?",
            (team_id, tournament_id),
        )

    @team.command(name="create", description="Create one team.")
    async def create(self, interaction: discord.Interaction, tournament_id: int, name: str, emoji: str = "⚽") -> None:
        if not await require_staff(interaction):
            return
        team_id = await self.bot.db.execute(
            "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
            (tournament_id, name, emoji),
        )
        await interaction.response.send_message(f"✅ Team created: `{team_id}` — {emoji} **{name}**", ephemeral=True)

    @team.command(name="create-six", description="Create all six Top 25 teams at once.")
    async def create_six(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        team_a: str,
        team_b: str,
        team_c: str,
        team_d: str,
        team_e: str,
        team_f: str,
    ) -> None:
        if not await require_staff(interaction):
            return
        data = [("🟥", team_a), ("🟦", team_b), ("🟨", team_c), ("🟩", team_d), ("🟪", team_e), ("🟧", team_f)]
        created = []
        for emoji, name in data:
            existing = await self.bot.db.fetchone(
                "SELECT * FROM teams WHERE tournament_id=? AND lower(name)=lower(?)",
                (tournament_id, name),
            )
            if existing:
                created.append(f"⚠️ {emoji} {name} already exists as ID `{existing['id']}`")
            else:
                team_id = await self.bot.db.execute(
                    "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
                    (tournament_id, name, emoji),
                )
                created.append(f"✅ {emoji} {name} — ID `{team_id}`")
        await interaction.response.send_message("\n".join(created), ephemeral=True)

    @team.command(name="list", description="Show the complete official team lineups.")
    async def list_teams(self, interaction: discord.Interaction, tournament_id: int) -> None:
        tournament = await self.bot.db.fetchone(
            "SELECT name,mode,status FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        teams = await self.bot.db.fetchall(
            "SELECT * FROM teams WHERE tournament_id=? ORDER BY id",
            (tournament_id,),
        )
        rosters = await self.bot.db.fetchall(
            """SELECT * FROM roster_members
               WHERE tournament_id=? ORDER BY team_id,is_sub,id""",
            (tournament_id,),
        )
        roster_by_team: dict[int, list] = {}
        for player in rosters:
            roster_by_team.setdefault(player["team_id"], []).append(player)

        embed = discord.Embed(
            title="🏆┃TEAM LINEUPS — OFFICIAL ROSTERS",
            description=(
                f"**{tournament['name']}**\n"
                f"⚽ {tournament['mode']} • "
                f"📋 {len(teams)} teams • 👥 {len(rosters)} players\n\n"
                "⭐ Captain • Position shown from the registered player role"
                if tournament
                else "Official tournament team assignments."
            ),
            color=discord.Color.gold(),
        )
        for team in teams:
            team_roster = roster_by_team.get(team["id"], [])
            captain = next(
                (
                    player
                    for player in team_roster
                    if player["user_id"] == team["captain_id"]
                ),
                None,
            )
            captain_name = (
                captain["display_name"] if captain else "Not assigned"
            )
            player_lines = []
            for player in team_roster:
                captain_star = (
                    " ⭐" if player["user_id"] == team["captain_id"] else ""
                )
                substitute = " • Substitute" if player["is_sub"] else ""
                position = (
                    f" — {player['position']}" if player["position"] else ""
                )
                player_lines.append(
                    f"• **{player['display_name']}**{captain_star}"
                    f"{position}{substitute}"
                )
            embed.add_field(
                name=(
                    f"{team['emoji']} {team['name']} "
                    f"— {len(team_roster)} players"
                ),
                value=(
                    f"**Captain:** {captain_name} ⭐\n\n"
                    + ("\n".join(player_lines) or "No players assigned.")
                )[:1024],
                inline=False,
            )
        if not teams:
            embed.add_field(
                name="No Teams",
                value="No teams have been created for this event.",
                inline=False,
            )
        embed.set_footer(
            text=f"Globo Sports • Event ID {tournament_id} • Live roster data"
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)


    @team.command(
        name="rename",
        description="Correct or change a team's name without losing its roster.",
    )
    async def rename(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        team_id: int,
        new_name: str,
        new_emoji: str | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        team = await self.get_team(
            tournament_id,
            team_id,
        )
        if not team:
            await interaction.followup.send(
                "❌ Team not found.",
                ephemeral=True,
            )
            return

        clean_name = new_name.strip()
        if not clean_name:
            await interaction.followup.send(
                "❌ The new team name cannot be blank.",
                ephemeral=True,
            )
            return

        duplicate = await self.bot.db.fetchone(
            """
            SELECT id
            FROM teams
            WHERE tournament_id=?
              AND lower(name)=lower(?)
              AND id<>?
            """,
            (
                tournament_id,
                clean_name,
                team_id,
            ),
        )
        if duplicate:
            await interaction.followup.send(
                "❌ Another team in this tournament already uses that name.",
                ephemeral=True,
            )
            return

        emoji = (
            new_emoji.strip()
            if new_emoji and new_emoji.strip()
            else team["emoji"]
        )

        await self.bot.db.execute(
            """
            UPDATE teams
            SET name=?, emoji=?
            WHERE id=? AND tournament_id=?
            """,
            (
                clean_name,
                emoji,
                team_id,
                tournament_id,
            ),
        )

        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "team.rename",
            (
                f"tournament={tournament_id} "
                f"team={team_id} "
                f"old={team['emoji']} {team['name']} "
                f"new={emoji} {clean_name}"
            ),
        )
        if interaction.guild:
            await self._sync_headquarters(interaction.guild, team_id)

        await interaction.followup.send(
            (
                f"✅ Team renamed.\n"
                f"**Before:** {team['emoji']} {team['name']}\n"
                f"**After:** {emoji} {clean_name}\n\n"
                "The roster, captain, matches, stats, and standings were preserved."
            ),
            ephemeral=True,
        )

    @team.command(
        name="delete",
        description="Permanently delete a team and its tournament records.",
    )
    async def delete(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        team_id: int,
        confirm: bool,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        team = await self.get_team(
            tournament_id,
            team_id,
        )
        if not team:
            await interaction.followup.send(
                "❌ Team not found.",
                ephemeral=True,
            )
            return

        if not confirm:
            await interaction.followup.send(
                (
                    f"⚠️ Nothing was deleted.\n\n"
                    f"To permanently delete **{team['emoji']} {team['name']}**, "
                    "run `/team delete` again and set `confirm` to `True`.\n\n"
                    "For a spelling mistake, use `/team rename` instead."
                ),
                ephemeral=True,
            )
            return

        if await team_has_official_history(
            self.bot.db, tournament_id, team_id
        ):
            await interaction.followup.send(
                "🔒 This team has official match evidence or statistics and "
                "cannot be deleted. Keep the historical team and archive it "
                "through the Commissioner workflow.",
                ephemeral=True,
            )
            return
        roster_count = await self.bot.db.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM roster_members
            WHERE tournament_id=? AND team_id=?
            """,
            (
                tournament_id,
                team_id,
            ),
        )
        match_count = await self.bot.db.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM matches
            WHERE tournament_id=?
              AND (team1_id=? OR team2_id=?)
            """,
            (
                tournament_id,
                team_id,
                team_id,
            ),
        )

        # Remove dependent tournament records first so foreign-key
        # protection cannot leave a half-deleted team.
        await self.bot.db.execute(
            """
            DELETE FROM placement_rankings
            WHERE tournament_id=? AND team_id=?
            """,
            (
                tournament_id,
                team_id,
            ),
        )
        await self.bot.db.execute(
            """
            DELETE FROM player_event_stats
            WHERE tournament_id=? AND team_id=?
            """,
            (
                tournament_id,
                team_id,
            ),
        )
        await self.bot.db.execute(
            """
            DELETE FROM draft_picks
            WHERE tournament_id=? AND team_id=?
            """,
            (
                tournament_id,
                team_id,
            ),
        )
        await self.bot.db.execute(
            """
            DELETE FROM matches
            WHERE tournament_id=?
              AND (team1_id=? OR team2_id=?)
            """,
            (
                tournament_id,
                team_id,
                team_id,
            ),
        )
        await self.bot.db.execute(
            """
            DELETE FROM roster_members
            WHERE tournament_id=? AND team_id=?
            """,
            (
                tournament_id,
                team_id,
            ),
        )
        await self.bot.db.execute(
            """
            DELETE FROM teams
            WHERE id=? AND tournament_id=?
            """,
            (
                team_id,
                tournament_id,
            ),
        )

        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "team.delete",
            (
                f"tournament={tournament_id} "
                f"team={team_id} "
                f"name={team['emoji']} {team['name']} "
                f"roster_removed={roster_count['total']} "
                f"matches_removed={match_count['total']}"
            ),
        )

        await interaction.followup.send(
            (
                f"🗑️ Deleted **{team['emoji']} {team['name']}**.\n"
                f"Players removed from this tournament roster: "
                f"**{roster_count['total']}**\n"
                f"Scheduled or completed matches removed: "
                f"**{match_count['total']}**"
            ),
            ephemeral=True,
        )

    @team.command(name="add-five", description="Add up to five Discord members at once.")
    async def add_five(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        team_id: int,
        member_1: discord.Member,
        member_2: discord.Member | None = None,
        member_3: discord.Member | None = None,
        member_4: discord.Member | None = None,
        member_5: discord.Member | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        team = await self.get_team(tournament_id, team_id)
        if not team:
            await interaction.response.send_message("❌ Team not found.", ephemeral=True)
            return
        if team["locked"]:
            await interaction.response.send_message("🔒 Team is locked.", ephemeral=True)
            return
        members = [m for m in [member_1, member_2, member_3, member_4, member_5] if m]
        capacity, current, limit = await self._has_capacity(tournament_id, team_id, len(members))
        if not capacity:
            await interaction.response.send_message(
                f"This event is limited to {limit} starters per team; this roster has {current}.", ephemeral=True)
            return
        if len({m.id for m in members}) != len(members):
            await interaction.response.send_message("❌ Duplicate member selected.", ephemeral=True)
            return
        added, skipped = [], []
        player_cog = self.bot.get_cog("PlayerCog")
        for member in members:
            existing = await self.bot.db.fetchone(
                "SELECT * FROM roster_members WHERE tournament_id=? AND user_id=?",
                (tournament_id, member.id),
            )
            if existing:
                skipped.append(member.mention)
                continue
            registered_position = (
                await player_cog.registered_position(member)
                if player_cog else None
            )
            if not registered_position:
                skipped.append(f"{member.mention} — choose exactly one Position role")
                continue
            await self.bot.db.execute(
                "INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub) VALUES(?,?,?,?,?,0)",
                (
                    tournament_id,
                    team_id,
                    member.id,
                    member.display_name,
                    registered_position,
                ),
            )
            added.append(member.mention)
        msg = []
        if added:
            msg.append("**Added:**\n" + "\n".join(f"✅ {x}" for x in added))
        if skipped:
            msg.append("**Skipped (already rostered):**\n" + "\n".join(f"⚠️ {x}" for x in skipped))
        await interaction.response.send_message("\n\n".join(msg) or "No changes.", ephemeral=True)
        if interaction.guild and added:
            await self._sync_headquarters(interaction.guild, team_id)

    @team.command(name="add-names", description="Add five name-only roster entries at once.")
    async def add_names(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        team_id: int,
        player_1: str,
        player_2: str,
        player_3: str,
        player_4: str,
        player_5: str,
        position: str,
    ) -> None:
        if not await require_staff(interaction):
            return
        team = await self.get_team(tournament_id, team_id)
        if not team:
            await interaction.response.send_message("❌ Team not found.", ephemeral=True)
            return
        names = [player_1, player_2, player_3, player_4, player_5]
        position = position.strip().title()
        if position not in {"Goalkeeper", "Defender", "Midfielder", "Attacker"}:
            await interaction.response.send_message(
                "Position must be Goalkeeper, Defender, Midfielder, or Attacker.",
                ephemeral=True,
            )
            return
        capacity, current, limit = await self._has_capacity(tournament_id, team_id, len(names))
        if not capacity:
            await interaction.response.send_message(
                f"This event is limited to {limit} starters per team; this roster has {current}.", ephemeral=True)
            return
        added, skipped = [], []
        for name in names:
            existing = await self.bot.db.fetchone(
                "SELECT * FROM roster_members WHERE tournament_id=? AND lower(display_name)=lower(?)",
                (tournament_id, name.strip()),
            )
            if existing:
                skipped.append(name.strip())
                continue
            await self.bot.db.execute(
                "INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub) VALUES(?,?,NULL,?,?,0)",
                (tournament_id, team_id, name.strip(), position),
            )
            added.append(name.strip())
        await interaction.response.send_message(
            "\n".join([*(f"✅ {x}" for x in added), *(f"⚠️ Skipped {x}" for x in skipped)]),
            ephemeral=True,
        )
        if interaction.guild and added:
            await self._sync_headquarters(interaction.guild, team_id)

    @team.command(name="add", description="Add one player with mode-aware roster validation.")
    async def add_one(self, interaction: discord.Interaction, tournament_id: int, team_id: int,
                      member: discord.Member, substitute: bool = False) -> None:
        if not await require_staff(interaction):
            return
        team = await self.get_team(tournament_id, team_id)
        if not team or team["locked"]:
            await interaction.response.send_message("Team is missing or locked.", ephemeral=True)
            return
        if not substitute:
            capacity, current, limit = await self._has_capacity(tournament_id, team_id, 1)
            if not capacity:
                await interaction.response.send_message(
                    f"Starter limit reached ({current}/{limit}). Add this player as a substitute instead.", ephemeral=True)
                return
        existing = await self.bot.db.fetchone(
            "SELECT id FROM roster_members WHERE tournament_id=? AND user_id=?", (tournament_id, member.id))
        if existing:
            await interaction.response.send_message("That member is already rostered.", ephemeral=True)
            return
        player_cog = self.bot.get_cog("PlayerCog")
        position = (
            await player_cog.registered_position(member)
            if player_cog else None
        )
        if not position:
            await interaction.response.send_message(
                "That player must choose exactly one Position role before being rostered.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "INSERT INTO roster_members(tournament_id,team_id,user_id,display_name,position,is_sub) VALUES(?,?,?,?,?,?)",
            (tournament_id, team_id, member.id, member.display_name, position[:50], int(substitute)))
        if interaction.guild:
            await self._sync_headquarters(interaction.guild, team_id)
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "team.add", f"team={team_id};user={member.id}")
        await interaction.response.send_message(f"Added {member.mention} to **{team['name']}**.", ephemeral=True)

    @team.command(name="validate", description="Validate every roster against its 1v1, 3v3, or 5v5 limit.")
    async def validate_rosters(self, interaction: discord.Interaction, tournament_id: int) -> None:
        teams = await self.bot.db.fetchall("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
        limit = await self._roster_limit(tournament_id)
        lines = []
        valid = True
        for team in teams:
            row = await self.bot.db.fetchone(
                "SELECT SUM(CASE WHEN is_sub=0 THEN 1 ELSE 0 END) starters,SUM(CASE WHEN is_sub=1 THEN 1 ELSE 0 END) subs FROM roster_members WHERE team_id=?",
                (team["id"],))
            starters, subs = row["starters"] or 0, row["subs"] or 0
            okay = starters == limit
            valid &= okay
            lines.append(f"{'✅' if okay else '❌'} {team['name']}: {starters}/{limit} starters, {subs} subs")
        await interaction.response.send_message(
            ("All rosters are event-ready.\n" if valid else "Roster corrections are required.\n") + "\n".join(lines),
            ephemeral=True)

    @team.command(name="link-five", description="Convert five stored names into real Discord accounts.")
    async def link_five(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        team_id: int,
        outgoing_1: str,
        member_1: discord.Member,
        outgoing_2: str,
        member_2: discord.Member,
        outgoing_3: str,
        member_3: discord.Member,
        outgoing_4: str,
        member_4: discord.Member,
        outgoing_5: str,
        member_5: discord.Member,
    ) -> None:
        if not await require_staff(interaction):
            return
        pairs = [
            (outgoing_1.strip(), member_1), (outgoing_2.strip(), member_2),
            (outgoing_3.strip(), member_3), (outgoing_4.strip(), member_4),
            (outgoing_5.strip(), member_5),
        ]
        if len({m.id for _, m in pairs}) != 5:
            await interaction.response.send_message("❌ Each Discord member must be different.", ephemeral=True)
            return
        rows, missing = [], []
        for name, member in pairs:
            row = await self.bot.db.fetchone(
                "SELECT * FROM roster_members WHERE tournament_id=? AND team_id=? AND lower(display_name)=lower(?)",
                (tournament_id, team_id, name),
            )
            if row:
                rows.append((row, name, member))
            else:
                missing.append(name)
        if missing:
            await interaction.response.send_message(
                "❌ Nothing changed. Missing stored names:\n" + "\n".join(f"• `{x}`" for x in missing),
                ephemeral=True,
            )
            return
        player_cog = self.bot.get_cog("PlayerCog")
        resolved_positions = {}
        for _, _, member in rows:
            position = (
                await player_cog.registered_position(member)
                if player_cog else None
            )
            if not position:
                await interaction.response.send_message(
                    f"Nothing changed. {member.mention} must choose exactly one Position role.",
                    ephemeral=True,
                )
                return
            resolved_positions[member.id] = position
        for row, _, member in rows:
            await self.bot.db.execute(
                "UPDATE roster_members SET user_id=?, display_name=?, position=? WHERE id=?",
                (member.id, member.display_name, resolved_positions[member.id], row["id"]),
            )
        await interaction.response.send_message(
            "\n".join(f"✅ **{name}** → {member.mention}" for _, name, member in rows),
            ephemeral=True,
        )

    @team.command(name="sync-positions", description="Sync every linked roster player from Discord Position roles.")
    async def sync_positions(self, interaction: discord.Interaction, tournament_id: int) -> None:
        if not await require_staff(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message("This command must be used in the server.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.bot.db.fetchall(
            "SELECT id,user_id,display_name,position FROM roster_members "
            "WHERE tournament_id=? AND user_id IS NOT NULL ORDER BY id",
            (tournament_id,),
        )
        player_cog = self.bot.get_cog("PlayerCog")
        updated = 0
        unresolved = []
        for row in rows:
            member = interaction.guild.get_member(row["user_id"])
            if member is None:
                try:
                    member = await interaction.guild.fetch_member(row["user_id"])
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    unresolved.append(f"{row['display_name']} — member not found")
                    continue
            position = await player_cog.registered_position(member) if player_cog else None
            if not position:
                unresolved.append(f"{member.display_name} — choose exactly one Position role")
                continue
            if row["position"] != position:
                await self.bot.db.execute(
                    "UPDATE roster_members SET position=?,display_name=? WHERE id=?",
                    (position, member.display_name, row["id"]),
                )
                updated += 1
        lines = [
            f"Checked **{len(rows)}** linked roster players.",
            f"Updated **{updated}** stored positions.",
        ]
        if unresolved:
            lines.append(
                "\n**Needs attention:**\n"
                + "\n".join(f"• {item}" for item in unresolved[:20])
            )
        else:
            lines.append("✅ Every linked player has one of the four registered positions.")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @team.command(name="captain", description="Set a team captain.")
    async def captain(self, interaction: discord.Interaction, tournament_id: int, team_id: int, member: discord.Member) -> None:
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            "UPDATE teams SET captain_id=? WHERE id=? AND tournament_id=?",
            (member.id, team_id, tournament_id),
        )
        if interaction.guild:
            await self._sync_headquarters(interaction.guild, team_id)
        await interaction.response.send_message(f"⭐ Captain set to {member.mention}.", ephemeral=True)

    @team.command(name="remove", description="Remove one roster player.")
    async def remove(self, interaction: discord.Interaction, tournament_id: int, player_name: str) -> None:
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone(
            "SELECT * FROM roster_members WHERE tournament_id=? AND lower(display_name)=lower(?)",
            (tournament_id, player_name.strip()),
        )
        if not row:
            await interaction.response.send_message("❌ Player not found.", ephemeral=True)
            return
        await self.bot.db.execute("DELETE FROM roster_members WHERE id=?", (row["id"],))
        if interaction.guild:
            await self._sync_headquarters(interaction.guild, row["team_id"])
        await interaction.response.send_message(f"✅ Removed **{row['display_name']}**.", ephemeral=True)

    @team.command(name="lock", description="Lock or unlock a roster.")
    async def lock(self, interaction: discord.Interaction, tournament_id: int, team_id: int, locked: bool = True) -> None:
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            "UPDATE teams SET locked=? WHERE id=? AND tournament_id=?",
            (int(locked), team_id, tournament_id),
        )
        await interaction.response.send_message("🔒 Locked." if locked else "🔓 Unlocked.", ephemeral=True)

    @team.command(name="publish", description="Publish all tournament lineups.")
    async def publish(self, interaction: discord.Interaction, tournament_id: int) -> None:
        if not await require_staff(interaction):
            return
        teams = await self.bot.db.fetchall("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
        embed = discord.Embed(title="🏆 TEAM LINEUPS", color=discord.Color.blurple())
        for team in teams:
            roster = await self.bot.db.fetchall("SELECT * FROM roster_members WHERE team_id=? ORDER BY id", (team["id"],))
            captain = f"<@{team['captain_id']}>" if team["captain_id"] else "Not assigned"
            players = "\n".join(
                f"<@{row['user_id']}>" if row["user_id"] else row["display_name"]
                for row in roster
            ) or "No players"
            embed.add_field(
                name=f"{team['emoji']} {team['name']}",
                value=f"Captain: {captain}\n\n{players}",
                inline=False,
            )
        await interaction.response.send_message(embed=embed)

    @team.command(name="my-team", description="Show your team, captain, and roster for an event.")
    async def my_team(self, interaction: discord.Interaction, tournament_id: int) -> None:
        team = await self.bot.db.fetchone(
            """SELECT t.* FROM teams t JOIN roster_members r ON r.team_id=t.id
               WHERE t.tournament_id=? AND r.user_id=?""",
            (tournament_id, interaction.user.id),
        )
        if not team:
            await interaction.response.send_message("You are not rostered for that event.", ephemeral=True)
            return
        roster = await self.bot.db.fetchall("SELECT * FROM roster_members WHERE team_id=? ORDER BY is_sub,id", (team["id"],))
        hq = await self.bot.db.fetchone("SELECT * FROM team_headquarters WHERE team_id=?", (team["id"],))
        player_lines = []
        for row in roster:
            player = f"<@{row['user_id']}>" if row["user_id"] else row["display_name"]
            player_lines.append(f"{'SUB · ' if row['is_sub'] else ''}{player}")
        players = "\n".join(player_lines)
        embed = discord.Embed(title=f"{team['emoji']} {team['name']}", description=players or "No players")
        embed.add_field(name="Captain", value=f"<@{team['captain_id']}>" if team["captain_id"] else "Not assigned")
        if hq and hq["text_channel_id"]:
            embed.add_field(name="Headquarters", value=f"<#{hq['text_channel_id']}>")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @team.command(name="create-headquarters", description="Create private text and voice channels for a team.")
    async def create_headquarters(self, interaction: discord.Interaction, tournament_id: int, team_id: int) -> None:
        if not await require_staff(interaction):
            return
        team = await self._team_for_event(team_id, tournament_id)
        guild = interaction.guild
        if not team or not guild:
            await interaction.response.send_message("Team not found.", ephemeral=True)
            return
        existing = await self.bot.db.fetchone("SELECT * FROM team_headquarters WHERE team_id=?", (team_id,))
        if existing:
            await interaction.response.send_message("Headquarters already exists for this team.", ephemeral=True)
            return
        members = [guild.get_member(r["user_id"]) for r in await self.bot.db.fetchall(
            "SELECT user_id FROM roster_members WHERE team_id=? AND user_id IS NOT NULL", (team_id,))]
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                      guild.me: discord.PermissionOverwrite(view_channel=True, manage_channels=True)}
        for member in filter(None, members):
            overwrites[member] = discord.PermissionOverwrite(view_channel=True, send_messages=True, connect=True)
        category = await guild.create_category(f"{team['name']} HQ", overwrites=overwrites,
                                               reason=f"Globo team headquarters by {interaction.user}")
        text = await category.create_text_channel("team-room")
        voice = await category.create_voice_channel("Team Voice")
        await self.bot.db.execute(
            "INSERT INTO team_headquarters(team_id,guild_id,category_id,text_channel_id,voice_channel_id,created_at) VALUES(?,?,?,?,?,?)",
            (team_id, guild.id, category.id, text.id, voice.id, discord.utils.utcnow().isoformat()),
        )
        await self.bot.db.audit(guild.id, interaction.user.id, "team.create_headquarters", str(team_id))
        await interaction.response.send_message(f"Private headquarters created: {text.mention}", ephemeral=True)

    @team.command(name="sync-headquarters", description="Repair names and permissions for a team's private channels.")
    async def sync_headquarters(self, interaction: discord.Interaction, tournament_id: int, team_id: int) -> None:
        if not await require_staff(interaction):
            return
        team = await self.get_team(tournament_id, team_id)
        if not team or not interaction.guild:
            await interaction.response.send_message("Team or server not found.", ephemeral=True)
            return
        success = await self._sync_headquarters(interaction.guild, team_id)
        await interaction.response.send_message(
            "Headquarters synchronized." if success else "Headquarters is missing or Discord denied access.",
            ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TeamCog(bot))
