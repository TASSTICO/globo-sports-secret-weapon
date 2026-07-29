from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import re

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from competition_integrity import (
    match_has_official_history,
    protected_match_count,
)
from database import utc_now


@dataclass(frozen=True)
class ParsedMatch:
    round_number: int
    team1_token: str
    team2_token: str


def normalize(value: str) -> str:
    return " ".join(
        re.sub(
            r"[^a-z0-9 ]+",
            " ",
            value.lower(),
        ).split()
    )


def parse_schedule_text(text: str) -> list[ParsedMatch]:
    """
    Supported examples:

    ROUND 1
    B vs C
    D vs E
    A vs F

    Round 2
    Team A vs Team D
    """
    current_round: int | None = None
    parsed: list[ParsedMatch] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()

        if not line:
            continue

        round_match = re.match(
            r"^(?:round|r)\s*#?\s*(\d+)\s*:?\s*$",
            line,
            flags=re.IGNORECASE,
        )
        if round_match:
            current_round = int(round_match.group(1))
            continue

        match_line = re.match(
            r"^(.+?)\s+(?:vs\.?|v)\s+(.+?)$",
            line,
            flags=re.IGNORECASE,
        )
        if match_line:
            if current_round is None:
                raise ValueError(
                    f"Match appears before a round heading: {line}"
                )

            parsed.append(
                ParsedMatch(
                    round_number=current_round,
                    team1_token=match_line.group(1).strip(),
                    team2_token=match_line.group(2).strip(),
                )
            )
            continue

        # Ignore decorative headings and divider lines.
        if (
            set(line) <= {"━", "-", "═", "_"}
            or line.startswith(("🏆", "⚔️", "⚽"))
        ):
            continue

        raise ValueError(
            f"Could not understand schedule line: {line}"
        )

    if not parsed:
        raise ValueError("No matches were found in the schedule text.")

    return parsed


class ScheduleCog(commands.Cog):
    schedule = app_commands.Group(
        name="schedule",
        description="Commissioner-controlled match scheduling.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def is_locked(self, tournament_id: int) -> bool:
        row = await self.bot.db.fetchone(
            """
            SELECT locked
            FROM schedule_settings
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )
        return bool(row and row["locked"])

    async def record_history(
        self,
        tournament_id: int,
        actor_id: int,
        action: str,
        details: str,
    ) -> None:
        await self.bot.db.execute(
            """
            INSERT INTO schedule_history(
                tournament_id,
                actor_id,
                action,
                details,
                created_at
            )
            VALUES(?,?,?,?,?)
            """,
            (
                tournament_id,
                actor_id,
                action,
                details,
                utc_now(),
            ),
        )

    async def teams_for(
        self,
        tournament_id: int,
    ):
        return await self.bot.db.fetchall(
            """
            SELECT *
            FROM teams
            WHERE tournament_id=?
            ORDER BY id
            """,
            (tournament_id,),
        )

    def aliases_for(self, teams) -> dict[str, int]:
        aliases: dict[str, int] = {}

        for index, team in enumerate(teams):
            letter = chr(ord("A") + index)
            name = team["name"]

            candidates = {
                str(team["id"]),
                letter,
                f"team {letter}",
                name,
                f"{team['emoji']} {name}",
            }

            # Also support captain/name text after an em dash.
            if "—" in name:
                candidates.add(name.split("—", 1)[1].strip())

            for candidate in candidates:
                aliases[normalize(candidate)] = team["id"]

        return aliases

    def resolve_team(
        self,
        token: str,
        aliases: dict[str, int],
    ) -> int:
        key = normalize(token)

        if key in aliases:
            return aliases[key]

        # Safe partial match only when exactly one alias resolves.
        matching_ids = {
            team_id
            for alias, team_id in aliases.items()
            if key and (key in alias or alias in key)
        }

        if len(matching_ids) == 1:
            return next(iter(matching_ids))

        if not matching_ids:
            raise ValueError(f"Unknown team: {token}")

        raise ValueError(f"Ambiguous team name: {token}")

    async def rows_for(self, tournament_id: int):
        return await self.bot.db.fetchall(
            """
            SELECT
                m.*,
                t1.name AS team1_name,
                t1.emoji AS team1_emoji,
                t2.name AS team2_name,
                t2.emoji AS team2_emoji
            FROM matches m
            JOIN teams t1 ON t1.id=m.team1_id
            JOIN teams t2 ON t2.id=m.team2_id
            WHERE m.tournament_id=?
            ORDER BY
                m.round_number,
                m.schedule_order,
                m.id
            """,
            (tournament_id,),
        )

    def schedule_embed(
        self,
        tournament_name: str,
        rows,
        locked: bool,
    ) -> discord.Embed:
        embed = discord.Embed(
            title="🏆┃𝗠𝗔𝗧𝗖𝗛 𝗦𝗖𝗛𝗘𝗗𝗨𝗟𝗘",
            description=(
                f"**{tournament_name}**\n"
                "⚔️ ALL MATCHES — BEST OF 3\n"
                f"{'🔒 Schedule Locked' if locked else '🟢 Schedule Editable'}"
            ),
            color=discord.Color.gold(),
        )

        grouped: dict[int, list] = defaultdict(list)
        for row in rows:
            grouped[row["round_number"]].append(row)

        for round_number, round_rows in grouped.items():
            lines = []

            for position, row in enumerate(round_rows, 1):
                status_icon = {
                    "scheduled": "⚪",
                    "reported": "🟠",
                    "completed": "✅",
                    "live": "🟡",
                }.get(row["status"], "⚪")

                extra = []
                if row["pitch"]:
                    extra.append(f"🏟️ {row['pitch']}")
                if row["scheduled_at"]:
                    extra.append(f"🕒 {row['scheduled_at']}")

                lines.append(
                    (
                        f"**Match {row['id']}** {status_icon}\n"
                        f"{row['team1_emoji']} {row['team1_name']}\n"
                        "**vs**\n"
                        f"{row['team2_emoji']} {row['team2_name']}"
                        + (
                            "\n" + " • ".join(extra)
                            if extra
                            else ""
                        )
                    )
                )

            embed.add_field(
                name=f"⚽ ROUND {round_number}",
                value="\n\n".join(lines)[:1024],
                inline=False,
            )

        if not rows:
            embed.description += "\n\nNo matches have been created."

        return embed

    @schedule.command(
        name="import",
        description="Paste an exact round and match order.",
    )
    async def import_schedule(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        schedule_text: str,
        replace_existing: bool = False,
        best_of: int | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        if await self.is_locked(tournament_id):
            await interaction.followup.send(
                "🔒 Unlock the schedule before importing changes.",
                ephemeral=True,
            )
            return

        tournament = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        if not tournament:
            await interaction.followup.send(
                "❌ Tournament not found.",
                ephemeral=True,
            )
            return

        teams = await self.teams_for(tournament_id)

        if len(teams) < 2:
            await interaction.followup.send(
                "❌ Create the tournament teams first.",
                ephemeral=True,
            )
            return

        try:
            parsed = parse_schedule_text(schedule_text)
            aliases = self.aliases_for(teams)

            resolved: list[tuple[int, int, int]] = []

            for item in parsed:
                team1_id = self.resolve_team(
                    item.team1_token,
                    aliases,
                )
                team2_id = self.resolve_team(
                    item.team2_token,
                    aliases,
                )

                if team1_id == team2_id:
                    raise ValueError(
                        f"A team cannot play itself in Round "
                        f"{item.round_number}."
                    )

                resolved.append(
                    (
                        item.round_number,
                        team1_id,
                        team2_id,
                    )
                )

            duplicates = []
            seen_pairs = set()

            for round_number, team1_id, team2_id in resolved:
                pair = tuple(
                    sorted((team1_id, team2_id))
                )
                if pair in seen_pairs:
                    duplicates.append(
                        f"Round {round_number}: "
                        f"{team1_id} vs {team2_id}"
                    )
                seen_pairs.add(pair)

            if duplicates:
                raise ValueError(
                    "Duplicate matchups found:\n"
                    + "\n".join(duplicates)
                )

        except ValueError as exc:
            await interaction.followup.send(
                f"❌ Schedule import failed:\n{exc}",
                ephemeral=True,
            )
            return

        existing = await self.bot.db.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM matches
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        if existing["total"] and not replace_existing:
            await interaction.followup.send(
                (
                    f"❌ This tournament already has "
                    f"**{existing['total']}** matches.\n"
                    "Set `replace_existing` to `True` only when you "
                    "intend to replace the entire current schedule."
                ),
                ephemeral=True,
            )
            return

        if replace_existing:
            protected = await protected_match_count(
                self.bot.db, tournament_id
            )
            if protected:
                await interaction.followup.send(
                    f"🔒 Schedule replacement blocked: **{protected}** match(es) "
                    "contain official evidence or statistics. Use the "
                    "Commissioner archive/void workflow instead.",
                    ephemeral=True,
                )
                return
            await self.bot.db.execute(
                "DELETE FROM matches WHERE tournament_id=?",
                (tournament_id,),
            )

        chosen_best_of = (
            best_of
            if best_of is not None
            else tournament["best_of"]
        )

        order_by_round: dict[int, int] = defaultdict(int)

        for round_number, team1_id, team2_id in resolved:
            order_by_round[round_number] += 1

            await self.bot.db.execute(
                """
                INSERT INTO matches(
                    tournament_id,
                    round_number,
                    team1_id,
                    team2_id,
                    best_of,
                    schedule_order,
                    status
                )
                VALUES(?,?,?,?,?,?,'scheduled')
                """,
                (
                    tournament_id,
                    round_number,
                    team1_id,
                    team2_id,
                    chosen_best_of,
                    order_by_round[round_number],
                ),
            )

        await self.bot.db.execute(
            """
            INSERT INTO schedule_settings(
                tournament_id,
                locked,
                updated_at
            )
            VALUES(?,0,?)
            ON CONFLICT(tournament_id)
            DO UPDATE SET
                locked=0,
                updated_at=excluded.updated_at
            """,
            (
                tournament_id,
                utc_now(),
            ),
        )

        await self.record_history(
            tournament_id,
            interaction.user.id,
            "schedule.import",
            (
                f"matches={len(resolved)} "
                f"replace_existing={replace_existing}"
            ),
        )

        await interaction.followup.send(
            (
                f"✅ Imported **{len(resolved)}** matches "
                f"in **{len(order_by_round)}** rounds.\n"
                "Use `/schedule validate` before locking it."
            ),
            ephemeral=True,
        )

    @schedule.command(
        name="top25-preset",
        description="Create the official Globo Top 25 schedule.",
    )
    async def top25_preset(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        replace_existing: bool = False,
    ) -> None:
        schedule_text = """
ROUND 1
B vs C
D vs E
A vs F

ROUND 2
A vs D
B vs E
C vs F

ROUND 3
A vs E
B vs F
C vs D

ROUND 4
A vs C
B vs D
E vs F

ROUND 5
A vs B
D vs F
C vs E
""".strip()

        # Reuse the exact import implementation through a local helper
        # interaction is acknowledged by import_schedule.
        await self.import_schedule.callback(
            self,
            interaction,
            tournament_id,
            schedule_text,
            replace_existing,
            3,
        )

    @schedule.command(
        name="add-match",
        description="Add one match at an exact round position.",
    )
    async def add_match(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        round_number: int,
        team1_id: int,
        team2_id: int,
        position: int = 1,
        best_of: int | None = None,
        pitch: str | None = None,
        scheduled_at: str | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        if await self.is_locked(tournament_id):
            await interaction.followup.send(
                "🔒 Unlock the schedule before adding a match.",
                ephemeral=True,
            )
            return

        if team1_id == team2_id:
            await interaction.followup.send(
                "❌ A team cannot play itself.",
                ephemeral=True,
            )
            return

        teams = await self.bot.db.fetchall(
            """
            SELECT id
            FROM teams
            WHERE tournament_id=?
              AND id IN (?,?)
            """,
            (
                tournament_id,
                team1_id,
                team2_id,
            ),
        )
        if len(teams) != 2:
            await interaction.followup.send(
                "❌ One or both team IDs are invalid.",
                ephemeral=True,
            )
            return

        existing_pair = await self.bot.db.fetchone(
            """
            SELECT id
            FROM matches
            WHERE tournament_id=?
              AND (
                    (team1_id=? AND team2_id=?)
                 OR (team1_id=? AND team2_id=?)
              )
            """,
            (
                tournament_id,
                team1_id,
                team2_id,
                team2_id,
                team1_id,
            ),
        )
        if existing_pair:
            await interaction.followup.send(
                (
                    f"❌ Those teams already meet in "
                    f"Match `{existing_pair['id']}`."
                ),
                ephemeral=True,
            )
            return

        tournament = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        chosen_best_of = (
            best_of
            if best_of is not None
            else (
                tournament["best_of"]
                if tournament
                else 3
            )
        )

        await self.bot.db.execute(
            """
            UPDATE matches
            SET schedule_order=schedule_order+1
            WHERE tournament_id=?
              AND round_number=?
              AND schedule_order>=?
            """,
            (
                tournament_id,
                round_number,
                position,
            ),
        )

        match_id = await self.bot.db.execute(
            """
            INSERT INTO matches(
                tournament_id,
                round_number,
                team1_id,
                team2_id,
                best_of,
                schedule_order,
                pitch,
                scheduled_at,
                status
            )
            VALUES(?,?,?,?,?,?,?,?, 'scheduled')
            """,
            (
                tournament_id,
                round_number,
                team1_id,
                team2_id,
                chosen_best_of,
                position,
                pitch,
                scheduled_at,
            ),
        )

        await self.record_history(
            tournament_id,
            interaction.user.id,
            "schedule.add_match",
            f"match={match_id}",
        )

        await interaction.followup.send(
            f"✅ Added Match `{match_id}`.",
            ephemeral=True,
        )

    @schedule.command(
        name="move",
        description="Move a match to another round or position.",
    )
    async def move(
        self,
        interaction: discord.Interaction,
        match_id: int,
        new_round: int,
        new_position: int,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        match = await self.bot.db.fetchone(
            "SELECT * FROM matches WHERE id=?",
            (match_id,),
        )
        if not match:
            await interaction.followup.send(
                "❌ Match not found.",
                ephemeral=True,
            )
            return

        if await self.is_locked(match["tournament_id"]):
            await interaction.followup.send(
                "🔒 Unlock the schedule before moving a match.",
                ephemeral=True,
            )
            return

        old_round = match["round_number"]
        old_position = match["schedule_order"]

        await self.bot.db.execute(
            """
            UPDATE matches
            SET schedule_order=schedule_order-1
            WHERE tournament_id=?
              AND round_number=?
              AND schedule_order>?
            """,
            (
                match["tournament_id"],
                old_round,
                old_position,
            ),
        )

        await self.bot.db.execute(
            """
            UPDATE matches
            SET schedule_order=schedule_order+1
            WHERE tournament_id=?
              AND round_number=?
              AND schedule_order>=?
            """,
            (
                match["tournament_id"],
                new_round,
                new_position,
            ),
        )

        await self.bot.db.execute(
            """
            UPDATE matches
            SET round_number=?,
                schedule_order=?
            WHERE id=?
            """,
            (
                new_round,
                new_position,
                match_id,
            ),
        )

        await self.record_history(
            match["tournament_id"],
            interaction.user.id,
            "schedule.move",
            (
                f"match={match_id} "
                f"from={old_round}:{old_position} "
                f"to={new_round}:{new_position}"
            ),
        )

        await interaction.followup.send(
            (
                f"✅ Match `{match_id}` moved to "
                f"Round **{new_round}**, position **{new_position}**."
            ),
            ephemeral=True,
        )

    @schedule.command(
        name="delete-match",
        description="Delete one scheduled match.",
    )
    async def delete_match(
        self,
        interaction: discord.Interaction,
        match_id: int,
        confirm: bool = False,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        match = await self.bot.db.fetchone(
            "SELECT * FROM matches WHERE id=?",
            (match_id,),
        )
        if not match:
            await interaction.followup.send(
                "❌ Match not found.",
                ephemeral=True,
            )
            return

        if await self.is_locked(match["tournament_id"]):
            await interaction.followup.send(
                "🔒 Unlock the schedule before deleting a match.",
                ephemeral=True,
            )
            return

        if not confirm:
            await interaction.followup.send(
                (
                    f"⚠️ Nothing deleted. Run `/schedule delete-match` "
                    f"again with `confirm:True` for Match `{match_id}`."
                ),
                ephemeral=True,
            )
            return

        if await match_has_official_history(self.bot.db, match_id):
            await interaction.followup.send(
                "🔒 This match contains official evidence or statistics and "
                "cannot be deleted. Archive or void it through the "
                "Commissioner workflow.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "DELETE FROM matches WHERE id=?",
            (match_id,),
        )

        await self.bot.db.execute(
            """
            UPDATE matches
            SET schedule_order=schedule_order-1
            WHERE tournament_id=?
              AND round_number=?
              AND schedule_order>?
            """,
            (
                match["tournament_id"],
                match["round_number"],
                match["schedule_order"],
            ),
        )

        await self.record_history(
            match["tournament_id"],
            interaction.user.id,
            "schedule.delete_match",
            f"match={match_id}",
        )

        await interaction.followup.send(
            f"🗑️ Match `{match_id}` deleted.",
            ephemeral=True,
        )

    @schedule.command(
        name="clear",
        description="Delete the entire schedule for one tournament.",
    )
    async def clear(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        confirm: bool = False,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        if await self.is_locked(tournament_id):
            await interaction.followup.send(
                "🔒 Unlock the schedule before clearing it.",
                ephemeral=True,
            )
            return

        count = await self.bot.db.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM matches
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        if not confirm:
            await interaction.followup.send(
                (
                    f"⚠️ Nothing deleted. This would remove "
                    f"**{count['total']}** matches.\n"
                    "Run again with `confirm:True`."
                ),
                ephemeral=True,
            )
            return

        protected = await protected_match_count(
            self.bot.db, tournament_id
        )
        if protected:
            await interaction.followup.send(
                f"🔒 Schedule clearing blocked: **{protected}** match(es) "
                "contain official evidence or statistics. Archive or void "
                "those matches instead.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            "DELETE FROM matches WHERE tournament_id=?",
            (tournament_id,),
        )

        await self.record_history(
            tournament_id,
            interaction.user.id,
            "schedule.clear",
            f"matches={count['total']}",
        )

        await interaction.followup.send(
            f"🗑️ Cleared **{count['total']}** matches.",
            ephemeral=True,
        )

    @schedule.command(
        name="validate",
        description="Check fairness, duplicates, and round conflicts.",
    )
    async def validate(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        teams = await self.teams_for(tournament_id)
        rows = await self.rows_for(tournament_id)

        errors = []
        warnings = []
        pair_counts: dict[tuple[int, int], int] = defaultdict(int)
        appearances: dict[int, int] = defaultdict(int)
        per_round: dict[int, set[int]] = defaultdict(set)

        for row in rows:
            pair = tuple(
                sorted(
                    (
                        row["team1_id"],
                        row["team2_id"],
                    )
                )
            )
            pair_counts[pair] += 1
            appearances[row["team1_id"]] += 1
            appearances[row["team2_id"]] += 1

            for team_id in (
                row["team1_id"],
                row["team2_id"],
            ):
                if team_id in per_round[row["round_number"]]:
                    errors.append(
                        (
                            f"Team ID `{team_id}` appears twice "
                            f"in Round {row['round_number']}."
                        )
                    )
                per_round[row["round_number"]].add(team_id)

        duplicate_pairs = [
            pair
            for pair, count in pair_counts.items()
            if count > 1
        ]
        if duplicate_pairs:
            errors.append(
                f"Duplicate matchups: {len(duplicate_pairs)}"
            )

        expected_games = max(len(teams) - 1, 0)

        for team in teams:
            played = appearances[team["id"]]
            if played != expected_games:
                warnings.append(
                    (
                        f"{team['emoji']} {team['name']} "
                        f"has {played} matches; expected {expected_games}."
                    )
                )

        expected_total = (
            len(teams) * (len(teams) - 1) // 2
        )

        if len(rows) != expected_total:
            warnings.append(
                (
                    f"Schedule has {len(rows)} matches; "
                    f"a full round robin with {len(teams)} teams "
                    f"has {expected_total}."
                )
            )

        embed = discord.Embed(
            title="🧪 Schedule Validation",
            color=(
                discord.Color.green()
                if not errors and not warnings
                else discord.Color.orange()
            ),
        )
        embed.add_field(
            name="Summary",
            value=(
                f"Teams: **{len(teams)}**\n"
                f"Matches: **{len(rows)}**\n"
                f"Rounds: **{len(per_round)}**"
            ),
            inline=False,
        )
        embed.add_field(
            name=f"Errors ({len(errors)})",
            value=(
                "\n".join(f"❌ {item}" for item in errors)[:1024]
                or "✅ None"
            ),
            inline=False,
        )
        embed.add_field(
            name=f"Warnings ({len(warnings)})",
            value=(
                "\n".join(f"⚠️ {item}" for item in warnings)[:1024]
                or "✅ None"
            ),
            inline=False,
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )

    @schedule.command(
        name="view",
        description="Preview the exact current schedule.",
    )
    async def view(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
    ) -> None:
        await interaction.response.defer(ephemeral=True)

        tournament = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        if not tournament:
            await interaction.followup.send(
                "❌ Tournament not found.",
                ephemeral=True,
            )
            return

        rows = await self.rows_for(tournament_id)

        await interaction.followup.send(
            embed=self.schedule_embed(
                tournament["name"],
                rows,
                await self.is_locked(tournament_id),
            ),
            ephemeral=True,
        )

    @schedule.command(
        name="publish",
        description="Publish or refresh the official schedule post.",
    )
    async def publish(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        tournament = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=?",
            (tournament_id,),
        )
        if not tournament:
            await interaction.followup.send(
                "❌ Tournament not found.",
                ephemeral=True,
            )
            return

        rows = await self.rows_for(tournament_id)
        embed = self.schedule_embed(
            tournament["name"],
            rows,
            await self.is_locked(tournament_id),
        )

        settings_row = await self.bot.db.fetchone(
            """
            SELECT *
            FROM schedule_settings
            WHERE tournament_id=?
            """,
            (tournament_id,),
        )

        message = None

        if (
            settings_row
            and settings_row["published_channel_id"]
            and settings_row["published_message_id"]
        ):
            old_channel = interaction.guild.get_channel(
                settings_row["published_channel_id"]
            )
            if isinstance(old_channel, discord.TextChannel):
                try:
                    message = await old_channel.fetch_message(
                        settings_row["published_message_id"]
                    )
                    await message.edit(embed=embed)
                except discord.HTTPException:
                    message = None

        if message is None:
            message = await channel.send(embed=embed)

        await self.bot.db.execute(
            """
            INSERT INTO schedule_settings(
                tournament_id,
                locked,
                published_channel_id,
                published_message_id,
                updated_at
            )
            VALUES(
                ?,
                COALESCE(
                    (
                        SELECT locked
                        FROM schedule_settings
                        WHERE tournament_id=?
                    ),
                    0
                ),
                ?,
                ?,
                ?
            )
            ON CONFLICT(tournament_id)
            DO UPDATE SET
                published_channel_id=excluded.published_channel_id,
                published_message_id=excluded.published_message_id,
                updated_at=excluded.updated_at
            """,
            (
                tournament_id,
                tournament_id,
                message.channel.id,
                message.id,
                utc_now(),
            ),
        )

        await interaction.followup.send(
            f"✅ Official schedule published: {message.jump_url}",
            ephemeral=True,
        )

    @schedule.command(
        name="lock",
        description="Lock or unlock the official schedule.",
    )
    async def lock(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        locked: bool = True,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        await self.bot.db.execute(
            """
            INSERT INTO schedule_settings(
                tournament_id,
                locked,
                updated_at
            )
            VALUES(?,?,?)
            ON CONFLICT(tournament_id)
            DO UPDATE SET
                locked=excluded.locked,
                updated_at=excluded.updated_at
            """,
            (
                tournament_id,
                int(locked),
                utc_now(),
            ),
        )

        await self.record_history(
            tournament_id,
            interaction.user.id,
            (
                "schedule.lock"
                if locked
                else "schedule.unlock"
            ),
            "",
        )

        await interaction.followup.send(
            (
                "🔒 Schedule locked."
                if locked
                else "🔓 Schedule unlocked."
            ),
            ephemeral=True,
        )

    @schedule.command(
        name="history",
        description="Show recent schedule changes.",
    )
    async def history(
        self,
        interaction: discord.Interaction,
        tournament_id: int,
        limit: app_commands.Range[int, 1, 20] = 10,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(ephemeral=True)

        rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM schedule_history
            WHERE tournament_id=?
            ORDER BY id DESC
            LIMIT ?
            """,
            (
                tournament_id,
                limit,
            ),
        )

        await interaction.followup.send(
            embed=discord.Embed(
                title="📋 Schedule Change History",
                description=(
                    "\n\n".join(
                        (
                            f"`{row['created_at'][:19]}` "
                            f"<@{row['actor_id']}>\n"
                            f"**{row['action']}** — "
                            f"{row['details'] or 'No details'}"
                        )
                        for row in rows
                    )[:4000]
                    or "No schedule changes recorded."
                ),
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ScheduleCog(bot))
