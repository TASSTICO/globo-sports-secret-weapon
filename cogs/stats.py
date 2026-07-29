from __future__ import annotations

import json

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now
from server_architecture import channel_id

DEFAULT_PERFORMANCE_CHANNEL_ID = channel_id("tournament_performance")
TOP25_EVENT_ONE_PERFORMANCE_MESSAGE_ID = 1530477154280935607


def points(goals: int, assists: int, interceptions: int, saves: int, wins: int, mvps: int) -> int:
    return goals*3 + assists*2 + interceptions + saves + wins*2 + mvps*2


class StatsCog(commands.Cog):
    stats = app_commands.Group(name="stats", description="Placement stats and rankings.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def performance_embeds(self, tournament_id: int) -> list[discord.Embed]:
        event = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        rows = await self.bot.db.fetchall(
            """SELECT s.*,p.rank_number
               FROM player_event_stats s
               LEFT JOIN placement_rankings p
                 ON p.tournament_id=s.tournament_id AND p.user_id=s.user_id
               WHERE s.tournament_id=?
               ORDER BY s.performance_points DESC,s.goals DESC,s.assists DESC,
                        s.interceptions DESC,s.saves DESC,s.display_name""",
            (tournament_id,),
        )
        page_size = 16
        pages = [
            rows[index:index + page_size]
            for index in range(0, len(rows), page_size)
        ] or [[]]
        embeds: list[discord.Embed] = []
        for page_index, page in enumerate(pages, 1):
            lines: list[str] = []
            offset = (page_index - 1) * page_size
            for local_index, row in enumerate(page, 1):
                position = offset + local_index
                medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(position, "▫️")
                player = (
                    f"<@{row['user_id']}>"
                    if row["user_id"] else row["display_name"]
                )
                rank = (
                    f"🏆 Official #{row['rank_number']}"
                    if row["rank_number"] is not None
                    else "⚪ Unranked participant"
                )
                lines.append(
                    f"{medal} **{position:02d} · {player} — "
                    f"{row['performance_points']} PTS** · {rank}\n"
                    f"　⚽ {row['goals']} · 🎯 {row['assists']} · "
                    f"🛡️ {row['interceptions']} · 🧤 {row['saves']} · "
                    f"🏆 {row['wins']} · ⭐ {row['mvps']}"
                )
            embed = discord.Embed(
                title=(
                    "📊 TOP 25 PLACEMENT EVENT — ALL PLAYER PERFORMANCE "
                    f"({page_index}/{len(pages)})"
                ),
                description=(
                    f"**{len(rows)} players recorded approved tournament statistics.**\n"
                    "Performance order includes starters, substitutes, and fill-ins.\n\n"
                    + ("\n\n".join(lines) or "No approved statistics.")
                ),
                color=discord.Color.gold(),
            )
            if page_index == 1:
                embed.add_field(
                    name="📖 Performance Key",
                    value=(
                        "⚽ Goal +3 · 🎯 Assist +2 · 🛡️ Interception +1 · "
                        "🧤 Save +1 · 🏆 Series Win +2 · ⭐ MVP +2"
                    ),
                    inline=False,
                )
            if page_index == len(pages):
                embed.add_field(
                    name="🏆 Ranking clarification",
                    value=(
                        "This is the complete **performance-stat order**. Official "
                        "Top 25 rank is determined first by team finishing tier, then "
                        "by performance inside that tier. Fill-ins still keep their "
                        "approved career statistics even when unranked."
                    ),
                    inline=False,
                )
            embed.set_footer(
                text=(
                    f"Globo Sports • {event['name'] if event else 'Tournament'} • "
                    "Staff-approved screenshot statistics"
                )
            )
            embeds.append(embed)
        return embeds

    async def publish_performance_leaderboard(
        self,
        guild: discord.Guild,
        tournament_id: int,
        channel: discord.TextChannel,
    ) -> list[discord.Message]:
        embeds = await self.performance_embeds(tournament_id)
        messages: list[discord.Message] = []
        for page_index, embed in enumerate(embeds, 1):
            setting = f"event_{tournament_id}_performance_message_{page_index}"
            stored = await self.bot.db.get_setting(guild.id, setting)
            if (
                not stored
                and tournament_id == 1
                and page_index == 1
                and channel.id == DEFAULT_PERFORMANCE_CHANNEL_ID
            ):
                stored = str(TOP25_EVENT_ONE_PERFORMANCE_MESSAGE_ID)
            message = None
            if stored and stored.isdigit():
                try:
                    candidate = await channel.fetch_message(int(stored))
                    if candidate.author.id == self.bot.user.id:
                        message = candidate
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    message = None
            if message is None:
                message = await channel.send(embed=embed)
            else:
                await message.edit(content=None, embed=embed, view=None)
            await self.bot.db.set_setting(
                guild.id, setting, str(message.id)
            )
            messages.append(message)
        return messages

    @staticmethod
    def ordered_team_standings(
        teams: list,
        matches: list,
        game_goals: dict[tuple[int, int], int] | None = None,
    ) -> list[dict]:
        """Apply the published order: points, GD, GF, then head-to-head."""
        standing = {
            team["id"]: {
                "team": team,
                "pts": 0,
                "gd": 0,
                "gf": 0,
                "h2h": 0,
            }
            for team in teams
        }
        for match in matches:
            first = standing[match["team1_id"]]
            second = standing[match["team2_id"]]
            first_goals = (
                game_goals.get((match["id"], match["team1_id"]))
                if game_goals else None
            )
            second_goals = (
                game_goals.get((match["id"], match["team2_id"]))
                if game_goals else None
            )
            # Series scores establish the win. Actual goals visible on the
            # individual game sheets establish GF and GD.
            first_goals = (
                match["team1_score"] if first_goals is None else first_goals
            )
            second_goals = (
                match["team2_score"] if second_goals is None else second_goals
            )
            first["gf"] += first_goals
            second["gf"] += second_goals
            first["gd"] += first_goals - second_goals
            second["gd"] += second_goals - first_goals
            if match["team1_score"] > match["team2_score"]:
                first["pts"] += 3
            elif match["team2_score"] > match["team1_score"]:
                second["pts"] += 3
            else:
                first["pts"] += 1
                second["pts"] += 1

        # Head-to-head is consulted only when points, GD, and GF are all tied.
        tie_groups: dict[tuple[int, int, int], set[int]] = {}
        for team_id, item in standing.items():
            tie_groups.setdefault(
                (item["pts"], item["gd"], item["gf"]), set()
            ).add(team_id)
        for tied_ids in tie_groups.values():
            if len(tied_ids) < 2:
                continue
            for match in matches:
                if (
                    match["team1_id"] not in tied_ids
                    or match["team2_id"] not in tied_ids
                ):
                    continue
                first = standing[match["team1_id"]]
                second = standing[match["team2_id"]]
                if match["team1_score"] > match["team2_score"]:
                    first["h2h"] += 3
                elif match["team2_score"] > match["team1_score"]:
                    second["h2h"] += 3
                else:
                    first["h2h"] += 1
                    second["h2h"] += 1
        return sorted(
            standing.values(),
            key=lambda item: (
                item["pts"],
                item["gd"],
                item["gf"],
                item["h2h"],
            ),
            reverse=True,
        )

    async def approved_game_goals(
        self, tournament_id: int
    ) -> dict[tuple[int, int], int]:
        rows = await self.bot.db.fetchall(
            """SELECT c.match_id,c.team_id,SUM(c.goals) goals
               FROM career_match_stats c
               JOIN matches m ON m.id=c.match_id
               WHERE m.tournament_id=?
               GROUP BY c.match_id,c.team_id""",
            (tournament_id,),
        )
        return {
            (row["match_id"], row["team_id"]): row["goals"]
            for row in rows
        }

    async def missing_game_sheets(
        self, tournament_id: int, matches: list
    ) -> list[tuple[int, int, int]]:
        missing: list[tuple[int, int, int]] = []
        for match in matches:
            expected = match["team1_score"] + match["team2_score"]
            batches = await self.bot.db.fetchall(
                """SELECT image_urls FROM stat_scan_batches
                   WHERE match_id=? AND status='approved'""",
                (match["id"],),
            )
            urls = {
                url.split("?", 1)[0]
                for batch in batches
                for url in json.loads(batch["image_urls"] or "[]")
            }
            if len(urls) < expected:
                missing.append((match["id"], len(urls), expected))
        return missing

    async def generate_placement_automatically(
        self, tournament_id: int
    ) -> tuple[bool, str]:
        """Run the existing placement calculation without a Discord interaction."""
        teams = await self.bot.db.fetchall(
            "SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,)
        )
        if len(teams) != 6:
            return False, "Exactly six teams are required."
        matches = await self.bot.db.fetchall(
            "SELECT * FROM matches WHERE tournament_id=? AND status='completed'",
            (tournament_id,),
        )
        missing = await self.missing_game_sheets(tournament_id, matches)
        if missing:
            detail = ", ".join(
                f"Match {match_id} ({actual}/{expected})"
                for match_id, actual, expected in missing
            )
            return False, f"Game-sheet evidence pending: {detail}."
        ordered = self.ordered_team_standings(
            teams,
            matches,
            await self.approved_game_goals(tournament_id),
        )
        roster_count = (
            await self.bot.db.fetchone(
                "SELECT COUNT(*) total FROM roster_members "
                "WHERE tournament_id=? AND is_sub=0",
                (tournament_id,),
            )
        )["total"]
        stats_count = (
            await self.bot.db.fetchone(
                "SELECT COUNT(*) total FROM player_event_stats WHERE tournament_id=?",
                (tournament_id,),
            )
        )["total"]
        if stats_count < roster_count:
            return False, f"Stats pending: {stats_count} of {roster_count} players."
        await self.bot.db.execute(
            "DELETE FROM placement_rankings WHERE tournament_id=?", (tournament_id,)
        )
        for team_position, item in enumerate(ordered, 1):
            players = await self.bot.db.fetchall(
                "SELECT * FROM player_event_stats WHERE tournament_id=? AND team_id=? "
                "ORDER BY performance_points DESC,goals DESC,assists DESC,"
                "interceptions DESC,saves DESC",
                (tournament_id, item["team"]["id"]),
            )
            for player_index, player in enumerate(players):
                rank_number = (
                    ((team_position - 1) * 5) + player_index + 1
                    if team_position <= 5 and player_index < 5
                    else None
                )
                await self.bot.db.execute(
                    """INSERT INTO placement_rankings(
                       tournament_id,rank_number,team_position,team_id,user_id,
                       display_name,performance_points,generated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (
                        tournament_id, rank_number, team_position,
                        item["team"]["id"], player["user_id"],
                        player["display_name"], player["performance_points"], utc_now(),
                    ),
                )
        return True, "Top 25 placement generated."

    @stats.command(name="set", description="Enter one Discord member's event totals.")
    async def set_stats(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        member: discord.Member,
        goals: int = 0,
        assists: int = 0,
        interceptions: int = 0,
        saves: int = 0,
        wins: int = 0,
        mvps: int = 0,
    ):
        if not await require_staff(interaction):
            return
        roster = await self.bot.db.fetchone(
            "SELECT * FROM roster_members WHERE tournament_id=? AND user_id=?",
            (tournament_id, member.id),
        )
        if not roster:
            await interaction.response.send_message("❌ Member is not rostered.", ephemeral=True)
            return
        total = points(goals, assists, interceptions, saves, wins, mvps)
        await self.bot.db.execute(
            """
            INSERT INTO player_event_stats(tournament_id,team_id,user_id,display_name,goals,assists,interceptions,saves,wins,mvps,performance_points,updated_by,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(tournament_id,display_name) DO UPDATE SET
                goals=excluded.goals,assists=excluded.assists,interceptions=excluded.interceptions,
                saves=excluded.saves,wins=excluded.wins,mvps=excluded.mvps,
                performance_points=excluded.performance_points,updated_by=excluded.updated_by,updated_at=excluded.updated_at
            """,
            (tournament_id, roster["team_id"], member.id, member.display_name, goals, assists, interceptions, saves, wins, mvps, total, interaction.user.id, utc_now()),
        )
        await interaction.response.send_message(f"✅ Saved **{member.display_name}** — **{total} points**.", ephemeral=True)

    @stats.command(name="leaderboard", description="Show raw performance points.")
    async def leaderboard(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            "SELECT * FROM player_event_stats WHERE tournament_id=? ORDER BY performance_points DESC,goals DESC,assists DESC",
            (tournament_id,),
        )
        text = "\n".join(
            f"**{i}.** {row['display_name']} — **{row['performance_points']} pts**"
            for i, row in enumerate(rows, 1)
        ) or "No stats."
        await interaction.response.send_message(
            embed=discord.Embed(
                title="📊 Performance Leaderboard",
                description=text[:4000],
                color=discord.Color.gold(),
            ),
            delete_after=120,
        )

    @stats.command(
        name="publish-leaderboard",
        description="Publish every tournament participant across clean permanent pages.",
    )
    async def publish_leaderboard(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        channel: discord.TextChannel | discord.ForumChannel | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        event = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        if not event:
            await interaction.response.send_message(
                "Tournament not found.", ephemeral=True
            )
            return
        channel = channel or interaction.guild.get_channel(
            DEFAULT_PERFORMANCE_CHANNEL_ID
        )
        if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
            await interaction.response.send_message(
                "Choose a valid text channel or performance forum.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        if isinstance(channel, discord.ForumChannel):
            library = self.bot.get_cog("ContentLibraryCog")
            thread = (
                await library.refresh_performance_forum(
                    interaction.guild,
                    tournament_id,
                    interaction.user.id,
                )
                if library
                else None
            )
            if thread is None:
                await interaction.followup.send(
                    "❌ I could not publish to the performance forum. Check the "
                    "forum permissions and confirm ContentLibraryCog loaded.",
                    ephemeral=True,
                )
                return
            await interaction.followup.send(
                f"✅ Performance pages were refreshed in {thread.mention}.",
                ephemeral=True,
            )
            return
        messages = await self.publish_performance_leaderboard(
            interaction.guild, tournament_id, channel
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "stats.publish_leaderboard",
            f"event={tournament_id};channel={channel.id};pages={len(messages)}",
        )
        links = "\n".join(
            f"• [Page {index}]({message.jump_url})"
            for index, message in enumerate(messages, 1)
        )
        await interaction.followup.send(
            f"✅ Published **{len(messages)}** complete performance pages "
            f"for **{event['name']}**.\n{links}",
            ephemeral=True,
        )

    @stats.command(name="calculate-placement", description="Generate the Top 25 from team finish and player points.")
    async def calculate(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction):
            return
        teams = await self.bot.db.fetchall("SELECT * FROM teams WHERE tournament_id=? ORDER BY id", (tournament_id,))
        if len(teams) != 6:
            await interaction.response.send_message("❌ Exactly six teams are required.", ephemeral=True)
            return
        # Calculate team standings from completed matches
        matches = await self.bot.db.fetchall("SELECT * FROM matches WHERE tournament_id=? AND status='completed'", (tournament_id,))
        missing = await self.missing_game_sheets(tournament_id, matches)
        if missing:
            detail = ", ".join(
                f"Match {match_id} ({actual}/{expected})"
                for match_id, actual, expected in missing
            )
            await interaction.response.send_message(
                f"âŒ Game-sheet evidence pending: {detail}.",
                ephemeral=True,
            )
            return
        ordered = self.ordered_team_standings(
            teams,
            matches,
            await self.approved_game_goals(tournament_id),
        )
        roster_count = await self.bot.db.fetchone("SELECT COUNT(*) AS total FROM roster_members WHERE tournament_id=? AND is_sub=0", (tournament_id,))
        stats_count = await self.bot.db.fetchone("SELECT COUNT(*) AS total FROM player_event_stats WHERE tournament_id=?", (tournament_id,))
        if stats_count["total"] < roster_count["total"]:
            await interaction.response.send_message(
                f"❌ Stats missing. Entered {stats_count['total']} of {roster_count['total']} players.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute("DELETE FROM placement_rankings WHERE tournament_id=?", (tournament_id,))
        for team_position, item in enumerate(ordered, 1):
            players = await self.bot.db.fetchall(
                "SELECT * FROM player_event_stats WHERE tournament_id=? AND team_id=? ORDER BY performance_points DESC,goals DESC,assists DESC,interceptions DESC,saves DESC",
                (tournament_id, item["team"]["id"]),
            )
            for player_index, player in enumerate(players):
                rank_number = (
                    ((team_position - 1) * 5) + player_index + 1
                    if team_position <= 5 and player_index < 5
                    else None
                )
                await self.bot.db.execute(
                    "INSERT INTO placement_rankings(tournament_id,rank_number,team_position,team_id,user_id,display_name,performance_points,generated_at) VALUES(?,?,?,?,?,?,?,?)",
                    (tournament_id, rank_number, team_position, item["team"]["id"], player["user_id"], player["display_name"], player["performance_points"], utc_now()),
                )
        await interaction.response.send_message("✅ Top 25 placement generated.", ephemeral=True)

    @stats.command(name="placement", description="Show the saved Top 25 placement.")
    async def placement(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """
            SELECT p.*,t.emoji AS team_emoji
            FROM placement_rankings p JOIN teams t ON t.id=p.team_id
            WHERE p.tournament_id=?
            ORDER BY CASE WHEN p.rank_number IS NULL THEN 999 ELSE p.rank_number END
            """,
            (tournament_id,),
        )
        lines = []
        for row in rows:
            rank = f"#{row['rank_number']}" if row["rank_number"] else "Unranked"
            player = f"<@{row['user_id']}>" if row["user_id"] else row["display_name"]
            lines.append(f"**{rank}** — {row['team_emoji']} {player} — {row['performance_points']} pts")
        await interaction.response.send_message(
            embed=discord.Embed(
                title="🏆 Official Top 25 Placement",
                description="\n".join(lines)[:4000],
                color=discord.Color.gold(),
            ),
            delete_after=120,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(StatsCog(bot))
