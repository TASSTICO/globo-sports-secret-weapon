from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import asyncio
import json
import sqlite3
import aiosqlite


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self.connection: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        database_file = Path(self.path).expanduser().resolve()
        database_file.parent.mkdir(parents=True, exist_ok=True)
        existed = database_file.exists() and database_file.stat().st_size > 0
        self.connection = await aiosqlite.connect(self.path)
        self.connection.row_factory = aiosqlite.Row
        await self.connection.execute("PRAGMA foreign_keys = ON")
        await self.connection.execute("PRAGMA journal_mode = WAL")
        await self.connection.execute("PRAGMA busy_timeout = 5000")
        await self.connection.commit()
        if existed:
            await self.backup(reason="startup")

    async def close(self) -> None:
        if self.connection:
            await self.connection.close()

    async def execute(self, sql: str, params: tuple = ()) -> int:
        assert self.connection
        async with self._write_lock:
            cursor = await self.connection.execute(sql, params)
            await self.connection.commit()
            return cursor.lastrowid

    async def fetchone(self, sql: str, params: tuple = ()):
        assert self.connection
        cursor = await self.connection.execute(sql, params)
        return await cursor.fetchone()

    async def fetchall(self, sql: str, params: tuple = ()):
        assert self.connection
        cursor = await self.connection.execute(sql, params)
        return await cursor.fetchall()

    async def transaction(self):
        """Return the connection for explicit multi-statement transactions."""
        assert self.connection
        return self.connection

    async def apply_ladder_result(
        self,
        *,
        challenge_id: int,
        reviewer_id: int,
        review_note: str,
    ) -> tuple[aiosqlite.Row, str, int]:
        """Approve one ladder series and move ranks as one idempotent transaction."""
        assert self.connection
        async with self._write_lock:
            await self.connection.execute("BEGIN IMMEDIATE")
            try:
                row = await (
                    await self.connection.execute(
                        """SELECT c.*,d.challenger_score,d.defender_score,d.evidence_url
                           FROM challenges c
                           JOIN ladder_challenge_details d ON d.challenge_id=c.id
                           WHERE c.id=? AND c.status='awaiting_review'""",
                        (challenge_id,),
                    )
                ).fetchone()
                if not row:
                    raise ValueError("No submitted result is awaiting review.")
                scores = (row["challenger_score"], row["defender_score"])
                if (
                    any(score is None for score in scores)
                    or max(scores) != 2
                    or min(scores) not in (0, 1)
                    or scores[0] == scores[1]
                ):
                    raise ValueError("The submitted Best-of-3 score is invalid.")
                evidence = [
                    value.strip()
                    for value in (row["evidence_url"] or "").splitlines()
                    if value.strip()
                ]
                if len(evidence) != sum(scores) or len(evidence) != len(set(evidence)):
                    raise ValueError(
                        "The series does not have one unique game sheet per game."
                    )
                package = await (
                    await self.connection.execute(
                        """SELECT * FROM ladder_evidence_packages
                           WHERE challenge_id=? AND active=1
                             AND status='pending'""",
                        (challenge_id,),
                    )
                ).fetchone()
                if not package:
                    raise ValueError(
                        "A secure ladder evidence package is required."
                    )
                if (
                    package["challenger_score"] != scores[0]
                    or package["defender_score"] != scores[1]
                ):
                    raise ValueError(
                        "The evidence-package score does not match the result."
                    )
                archive_check = await (
                    await self.connection.execute(
                        """SELECT COUNT(*) total,
                                  SUM(CASE WHEN archive_url IS NOT NULL
                                           AND archive_hash=content_hash
                                           THEN 1 ELSE 0 END) verified
                           FROM ladder_evidence_items WHERE package_id=?""",
                        (package["id"],),
                    )
                ).fetchone()
                if (
                    int(archive_check["total"] or 0) != sum(scores)
                    or int(archive_check["verified"] or 0) != sum(scores)
                ):
                    raise ValueError(
                        "Every ladder screenshot must be verified in the archive."
                    )

                challenger = await (
                    await self.connection.execute(
                        """SELECT * FROM placement_rankings
                           WHERE user_id=? ORDER BY generated_at DESC LIMIT 1""",
                        (row["challenger_id"],),
                    )
                ).fetchone()
                defender = await (
                    await self.connection.execute(
                        """SELECT * FROM placement_rankings
                           WHERE user_id=? ORDER BY generated_at DESC LIMIT 1""",
                        (row["defender_id"],),
                    )
                ).fetchone()
                if not challenger or not defender:
                    raise ValueError("A captain placement record is missing.")
                tournament_id = defender["tournament_id"]
                rank_rows = await (
                    await self.connection.execute(
                        """SELECT tournament_id,user_id,rank_number
                           FROM placement_rankings
                           WHERE tournament_id=? AND user_id IS NOT NULL
                           ORDER BY user_id""",
                        (tournament_id,),
                    )
                ).fetchall()
                stat_rows = await (
                    await self.connection.execute(
                        """SELECT * FROM challenge_player_stats
                           WHERE guild_id=? AND user_id IN (?,?)
                           ORDER BY user_id""",
                        (
                            row["guild_id"],
                            row["challenger_id"],
                            row["defender_id"],
                        ),
                    )
                ).fetchall()
                await self.connection.execute(
                    """INSERT INTO ladder_result_snapshots(
                       challenge_id,guild_id,tournament_id,ranks_json,
                       stats_json,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        challenge_id,
                        row["guild_id"],
                        tournament_id,
                        json.dumps([dict(item) for item in rank_rows], sort_keys=True),
                        json.dumps([dict(item) for item in stat_rows], sort_keys=True),
                        utc_now(),
                    ),
                )

                climbed = 0
                if row["challenger_score"] > row["defender_score"]:
                    target_rank = row["defender_rank"]
                    current_rank = challenger["rank_number"] or 26
                    await self.connection.execute(
                        """UPDATE placement_rankings SET rank_number=rank_number+1
                           WHERE tournament_id=? AND rank_number>=? AND rank_number<?""",
                        (tournament_id, target_rank, current_rank),
                    )
                    await self.connection.execute(
                        """UPDATE placement_rankings SET rank_number=?
                           WHERE tournament_id=? AND user_id=?""",
                        (target_rank, tournament_id, row["challenger_id"]),
                    )
                    await self.connection.execute(
                        """UPDATE placement_rankings SET rank_number=NULL
                           WHERE tournament_id=? AND rank_number>25""",
                        (tournament_id,),
                    )
                    climbed = current_rank - target_rank
                    previous = "Unranked" if current_rank == 26 else f"#{current_rank}"
                    movement = (
                        f"<@{row['challenger_id']}> moved from **{previous}** "
                        f"to **#{target_rank}**.\nPlayers previously ranked "
                        f"**#{target_rank}–#{current_rank - 1}** shifted down one place."
                    )
                else:
                    movement = (
                        f"<@{row['defender_id']}> successfully defended "
                        f"**#{row['defender_rank']}**.\nNo Top 25 positions changed."
                    )

                now = utc_now()
                await self.connection.execute(
                    "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
                    (now, challenge_id),
                )
                await self.connection.execute(
                    """UPDATE ladder_challenge_details SET review_note=?,reviewed_by=?,
                       reviewed_at=? WHERE challenge_id=?""",
                    (review_note[:500], reviewer_id, now, challenge_id),
                )
                marker = await (
                    await self.connection.execute(
                        """SELECT challenge_id FROM challenge_stats_applied
                           WHERE challenge_id=?""",
                        (challenge_id,),
                    )
                ).fetchone()
                if marker:
                    raise ValueError("This challenge's statistics were already applied.")
                challenger_won = (
                    row["challenger_score"] > row["defender_score"]
                )
                updates = (
                    (
                        row["challenger_id"],
                        int(challenger_won),
                        int(not challenger_won),
                        row["challenger_score"],
                        row["defender_score"],
                        1,
                        0,
                        int(challenger_won),
                        0,
                        climbed if challenger_won else 0,
                    ),
                    (
                        row["defender_id"],
                        int(not challenger_won),
                        int(challenger_won),
                        row["defender_score"],
                        row["challenger_score"],
                        0,
                        1,
                        0,
                        int(not challenger_won),
                        0,
                    ),
                )
                for (
                    user_id,
                    wins,
                    losses,
                    games_won,
                    games_lost,
                    issued,
                    defenses,
                    successful_challenges,
                    successful_defenses,
                    player_climbed,
                ) in updates:
                    await self.connection.execute(
                        """INSERT INTO challenge_player_stats(
                           guild_id,user_id,matches,wins,losses,games_won,games_lost,
                           challenges_issued,defenses,successful_challenges,
                           successful_defenses,current_streak,best_streak,
                           ranks_climbed,updated_at)
                           VALUES(?,?,1,?,?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(guild_id,user_id) DO UPDATE SET
                           matches=matches+1,wins=wins+excluded.wins,
                           losses=losses+excluded.losses,
                           games_won=games_won+excluded.games_won,
                           games_lost=games_lost+excluded.games_lost,
                           challenges_issued=challenges_issued+excluded.challenges_issued,
                           defenses=defenses+excluded.defenses,
                           successful_challenges=successful_challenges+
                               excluded.successful_challenges,
                           successful_defenses=successful_defenses+
                               excluded.successful_defenses,
                           current_streak=CASE WHEN excluded.wins=1
                               THEN current_streak+1 ELSE 0 END,
                           best_streak=MAX(best_streak,CASE WHEN excluded.wins=1
                               THEN current_streak+1 ELSE best_streak END),
                           ranks_climbed=ranks_climbed+excluded.ranks_climbed,
                           updated_at=excluded.updated_at""",
                        (
                            row["guild_id"],
                            user_id,
                            wins,
                            losses,
                            games_won,
                            games_lost,
                            issued,
                            defenses,
                            successful_challenges,
                            successful_defenses,
                            wins,
                            wins,
                            player_climbed,
                            now,
                        ),
                    )
                await self.connection.execute(
                    """INSERT INTO challenge_stats_applied(challenge_id,applied_at)
                       VALUES(?,?)""",
                    (challenge_id, now),
                )
                await self.connection.execute(
                    """UPDATE ladder_evidence_packages SET status='approved',
                       active=0,reviewed_by=?,reviewed_at=?,updated_at=?
                       WHERE id=? AND status='pending'""",
                    (reviewer_id, now, now, package["id"]),
                )
                await self.connection.execute(
                    """INSERT INTO ladder_evidence_events(
                       guild_id,challenge_id,package_id,event_type,actor_id,
                       details,request_key,created_at)
                       VALUES(?,?,?,'approved',?,'{}',?,?)""",
                    (
                        row["guild_id"],
                        challenge_id,
                        package["id"],
                        reviewer_id,
                        f"ladder-approve:{package['id']}",
                        now,
                    ),
                )
                await self.connection.commit()
                return row, movement, climbed
            except Exception:
                await self.connection.rollback()
                raise

    async def reverse_ladder_result(
        self,
        *,
        challenge_id: int,
        reviewer_id: int,
        reason: str,
    ) -> aiosqlite.Row:
        """Reverse one approved ladder result from its immutable pre-approval snapshot."""
        assert self.connection
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValueError("A reversal reason is required.")
        async with self._write_lock:
            await self.connection.execute("BEGIN IMMEDIATE")
            try:
                row = await (
                    await self.connection.execute(
                        """SELECT c.*,s.tournament_id,s.ranks_json,s.stats_json,
                                  s.created_at snapshot_at,s.reversed_at
                           FROM challenges c
                           JOIN ladder_result_snapshots s ON s.challenge_id=c.id
                           WHERE c.id=? AND c.status='completed'""",
                        (challenge_id,),
                    )
                ).fetchone()
                if not row:
                    raise ValueError(
                        "That challenge has no reversible approved-result snapshot."
                    )
                if row["reversed_at"]:
                    raise ValueError("That ladder result was already reversed.")
                later = await (
                    await self.connection.execute(
                        """SELECT c.id FROM challenge_stats_applied a
                           JOIN challenges c ON c.id=a.challenge_id
                           WHERE c.guild_id=? AND a.challenge_id<>?
                             AND a.applied_at>?
                           LIMIT 1""",
                        (row["guild_id"], challenge_id, row["snapshot_at"]),
                    )
                ).fetchone()
                if later:
                    raise ValueError(
                        "A newer ladder result exists. Reverse newer results first."
                    )

                rank_snapshot = json.loads(row["ranks_json"])
                stat_snapshot = json.loads(row["stats_json"])
                await self.connection.execute(
                    """UPDATE placement_rankings SET rank_number=NULL
                       WHERE tournament_id=?""",
                    (row["tournament_id"],),
                )
                for item in rank_snapshot:
                    await self.connection.execute(
                        """UPDATE placement_rankings SET rank_number=?
                           WHERE tournament_id=? AND user_id=?""",
                        (
                            item["rank_number"],
                            item["tournament_id"],
                            item["user_id"],
                        ),
                    )

                participant_ids = (row["challenger_id"], row["defender_id"])
                await self.connection.execute(
                    """DELETE FROM challenge_player_stats
                       WHERE guild_id=? AND user_id IN (?,?)""",
                    (row["guild_id"], *participant_ids),
                )
                for item in stat_snapshot:
                    columns = tuple(item.keys())
                    placeholders = ",".join("?" for _ in columns)
                    await self.connection.execute(
                        f"""INSERT INTO challenge_player_stats(
                            {','.join(columns)}) VALUES({placeholders})""",
                        tuple(item[column] for column in columns),
                    )

                now = utc_now()
                await self.connection.execute(
                    "DELETE FROM challenge_stats_applied WHERE challenge_id=?",
                    (challenge_id,),
                )
                await self.connection.execute(
                    """UPDATE challenges SET status='void',completed_at=?
                       WHERE id=?""",
                    (now, challenge_id),
                )
                await self.connection.execute(
                    """UPDATE ladder_challenge_details
                       SET review_note=?,reviewed_by=?,reviewed_at=?
                       WHERE challenge_id=?""",
                    (
                        f"Approved result reversed: {clean_reason}"[:500],
                        reviewer_id,
                        now,
                        challenge_id,
                    ),
                )
                await self.connection.execute(
                    """UPDATE ladder_result_snapshots
                       SET reversed_at=?,reversed_by=?,reversal_reason=?
                       WHERE challenge_id=?""",
                    (now, reviewer_id, clean_reason[:500], challenge_id),
                )
                package = await (
                    await self.connection.execute(
                        """SELECT id FROM ladder_evidence_packages
                           WHERE challenge_id=? ORDER BY revision DESC LIMIT 1""",
                        (challenge_id,),
                    )
                ).fetchone()
                if package:
                    await self.connection.execute(
                        """INSERT OR IGNORE INTO ladder_evidence_events(
                           guild_id,challenge_id,package_id,event_type,actor_id,
                           details,request_key,created_at)
                           VALUES(?,?,?,'reversed',?,?,?,?)""",
                        (
                            row["guild_id"],
                            challenge_id,
                            package["id"],
                            reviewer_id,
                            json.dumps({"reason": clean_reason[:500]}),
                            f"ladder-reverse:{challenge_id}",
                            now,
                        ),
                    )
                await self.connection.execute(
                    """INSERT INTO audit_log(
                       guild_id,actor_id,action,details,created_at)
                       VALUES(?,?,'top25.reverse',?,?)""",
                    (
                        row["guild_id"],
                        reviewer_id,
                        f"challenge={challenge_id};reason={clean_reason[:500]}",
                        now,
                    ),
                )
                await self.connection.commit()
                return row
            except Exception:
                await self.connection.rollback()
                raise

    async def replace_ladder_squad(
        self,
        *,
        challenge_id: int,
        side: str,
        captain_id: int,
        starter_ids: tuple[int, int],
        substitute_id: int | None,
        actor_id: int,
        server_region: str = "Central",
    ) -> None:
        """Atomically validate and replace one unlocked 3v3 challenge squad."""
        assert self.connection
        player_ids = [captain_id, *starter_ids]
        if substitute_id is not None:
            player_ids.append(substitute_id)
        if len(player_ids) != len(set(player_ids)):
            raise ValueError("A player can appear only once on a squad.")
        if side not in {"challenger", "defender"}:
            raise ValueError("Unknown challenge side.")

        active_statuses = (
            "pending",
            "accepted",
            "scheduled",
            "awaiting_review",
            "overdue",
        )
        async with self._write_lock:
            await self.connection.execute("BEGIN IMMEDIATE")
            try:
                challenge = await (
                    await self.connection.execute(
                        "SELECT status FROM challenges WHERE id=?",
                        (challenge_id,),
                    )
                ).fetchone()
                if not challenge or challenge["status"] != "accepted":
                    raise ValueError(
                        "Squads may be changed only after acceptance and "
                        "before the match time is confirmed."
                    )
                current = await (
                    await self.connection.execute(
                        """SELECT locked_at FROM ladder_challenge_squads
                           WHERE challenge_id=? AND side=?""",
                        (challenge_id, side),
                    )
                ).fetchone()
                if current and current["locked_at"]:
                    raise ValueError("This squad is locked.")

                placeholders = ",".join("?" for _ in player_ids)
                status_marks = ",".join("?" for _ in active_statuses)
                conflict = await (
                    await self.connection.execute(
                        f"""SELECT r.user_id FROM ladder_challenge_roster_members r
                            JOIN challenges c ON c.id=r.challenge_id
                            WHERE r.active=1
                              AND r.user_id IN ({placeholders})
                              AND c.status IN ({status_marks})
                              AND r.challenge_id<>?
                            LIMIT 1""",
                        (*player_ids, *active_statuses, challenge_id),
                    )
                ).fetchone()
                if conflict:
                    raise ValueError(
                        f"<@{conflict['user_id']}> is already locked into "
                        "another active ladder challenge."
                    )
                opponent = await (
                    await self.connection.execute(
                        f"""SELECT user_id FROM ladder_challenge_roster_members
                            WHERE challenge_id=? AND side<>? AND active=1
                              AND user_id IN ({placeholders}) LIMIT 1""",
                        (challenge_id, side, *player_ids),
                    )
                ).fetchone()
                if opponent:
                    raise ValueError(
                        f"<@{opponent['user_id']}> is already on the opposing squad."
                    )

                now = utc_now()
                await self.connection.execute(
                    """INSERT INTO ladder_challenge_squads(
                           challenge_id,side,server_region,updated_by,updated_at)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(challenge_id,side) DO UPDATE SET
                           server_region=excluded.server_region,
                           updated_by=excluded.updated_by,
                           updated_at=excluded.updated_at""",
                    (challenge_id, side, server_region, actor_id, now),
                )
                await self.connection.execute(
                    """DELETE FROM ladder_challenge_roster_members
                       WHERE challenge_id=? AND side=?""",
                    (challenge_id, side),
                )
                members = [
                    (captain_id, "captain"),
                    (starter_ids[0], "starter"),
                    (starter_ids[1], "starter"),
                ]
                if substitute_id is not None:
                    members.append((substitute_id, "substitute"))
                await self.connection.executemany(
                    """INSERT INTO ladder_challenge_roster_members(
                           challenge_id,side,user_id,squad_role,active,
                           added_by,added_at)
                       VALUES(?,?,?,?,1,?,?)""",
                    [
                        (
                            challenge_id,
                            side,
                            user_id,
                            squad_role,
                            actor_id,
                            now,
                        )
                        for user_id, squad_role in members
                    ],
                )
                await self.connection.commit()
            except Exception:
                await self.connection.rollback()
                raise

    async def grant_series_result_exception(
        self,
        *,
        guild_id: int,
        match_id: int,
        missing_game_number: int,
        known_winner_team_id: int,
        reason: str,
        evidence_basis: str,
        approved_by: int,
    ) -> int:
        """Record a reversible series-only ruling without inventing game stats."""
        assert self.connection
        if missing_game_number not in (1, 2, 3):
            raise ValueError("Missing game number must be 1, 2, or 3.")
        if len(reason.strip()) < 10 or len(evidence_basis.strip()) < 10:
            raise ValueError("Provide a clear reason and evidence basis.")
        async with self._write_lock:
            await self.connection.execute("BEGIN IMMEDIATE")
            try:
                match = await (
                    await self.connection.execute(
                        """SELECT m.*,t.guild_id FROM matches m
                           JOIN tournaments t ON t.id=m.tournament_id
                           WHERE m.id=?""",
                        (match_id,),
                    )
                ).fetchone()
                if not match or match["guild_id"] != guild_id:
                    raise ValueError("Match not found in this server.")
                if known_winner_team_id not in (
                    match["team1_id"],
                    match["team2_id"],
                ):
                    raise ValueError("Known winner is not part of this match.")
                if (
                    match["status"] != "completed"
                    or match["approved_by"] is None
                    or match["team1_score"] is None
                    or match["team2_score"] is None
                ):
                    raise ValueError(
                        "The staff-approved series result must exist first."
                    )
                expected_winner = (
                    match["team1_id"]
                    if match["team1_score"] > match["team2_score"]
                    else match["team2_id"]
                )
                if expected_winner != known_winner_team_id:
                    raise ValueError(
                        "Known winner contradicts the approved series result."
                    )
                now = utc_now()
                cursor = await self.connection.execute(
                    """INSERT INTO match_evidence_exceptions(
                       guild_id,tournament_id,match_id,scope,missing_game_number,
                       known_winner_team_id,reason,evidence_basis,approved_by,approved_at)
                       VALUES(?,?,?,'series_result_only',?,?,?,?,?,?)""",
                    (
                        guild_id,
                        match["tournament_id"],
                        match_id,
                        missing_game_number,
                        known_winner_team_id,
                        reason.strip()[:1000],
                        evidence_basis.strip()[:1500],
                        approved_by,
                        now,
                    ),
                )
                await self.connection.execute(
                    """INSERT INTO audit_log(
                       guild_id,actor_id,action,details,created_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        guild_id,
                        approved_by,
                        "commissioner.series_result_only_exception",
                        (
                            f"match={match_id};missing_game={missing_game_number};"
                            f"known_winner_team={known_winner_team_id};"
                            "player_stats=not_awarded;gd_gf=not_overridden"
                        ),
                        now,
                    ),
                )
                await self.connection.commit()
                return cursor.lastrowid
            except Exception:
                await self.connection.rollback()
                raise

    async def revoke_series_result_exception(
        self,
        *,
        guild_id: int,
        exception_id: int,
        revoked_by: int,
        reason: str,
    ) -> None:
        assert self.connection
        async with self._write_lock:
            await self.connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = await self.connection.execute(
                    """UPDATE match_evidence_exceptions
                       SET revoked_by=?,revoked_at=?,revocation_reason=?
                       WHERE id=? AND guild_id=? AND revoked_at IS NULL""",
                    (
                        revoked_by,
                        utc_now(),
                        reason.strip()[:1000],
                        exception_id,
                        guild_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ValueError("Active evidence exception not found.")
                await self.connection.execute(
                    """INSERT INTO audit_log(
                       guild_id,actor_id,action,details,created_at)
                       VALUES(?,?,?,?,?)""",
                    (
                        guild_id,
                        revoked_by,
                        "commissioner.series_result_only_exception_revoked",
                        f"exception={exception_id};reason={reason.strip()[:500]}",
                        utc_now(),
                    ),
                )
                await self.connection.commit()
            except Exception:
                await self.connection.rollback()
                raise

    async def backup(self, *, reason: str = "manual") -> Path:
        """Create a consistent online SQLite backup, including WAL content."""
        assert self.connection
        source = Path(self.path).expanduser().resolve()
        backup_dir = source.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        safe_reason = "".join(c for c in reason if c.isalnum() or c in "-_")[:24]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        destination = backup_dir / f"{source.stem}_{safe_reason}_{stamp}.db"
        await self.connection.commit()
        await self.connection.execute("VACUUM INTO ?", (str(destination),))

        def verify() -> tuple[str] | None:
            target = sqlite3.connect(destination)
            try:
                return target.execute("PRAGMA integrity_check").fetchone()
            finally:
                target.close()

        row = await asyncio.to_thread(verify)
        if not row or row[0] != "ok":
            raise RuntimeError(f"Backup integrity check failed: {row!r}")
        return destination

    async def create_tables(self) -> None:
        assert self.connection
        await self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS guild_settings (
                guild_id INTEGER NOT NULL,
                setting_key TEXT NOT NULL,
                setting_value TEXT NOT NULL,
                PRIMARY KEY(guild_id, setting_key)
            );

            CREATE TABLE IF NOT EXISTS role_config (
                guild_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                role_id INTEGER NOT NULL,
                role_name TEXT NOT NULL,
                PRIMARY KEY(guild_id, category, role_id)
            );

            CREATE TABLE IF NOT EXISTS tournaments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                mode TEXT NOT NULL,
                format TEXT NOT NULL,
                max_teams INTEGER NOT NULL,
                best_of INTEGER NOT NULL DEFAULT 3,
                status TEXT NOT NULL DEFAULT 'draft',
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS event_settings (
                tournament_id INTEGER PRIMARY KEY,
                start_at TEXT,
                registration_open_at TEXT,
                registration_close_at TEXT,
                checkin_open_at TEXT,
                checkin_close_at TEXT,
                timezone TEXT NOT NULL DEFAULT 'America/New_York',
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS teams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                emoji TEXT NOT NULL DEFAULT '⚽',
                captain_id INTEGER,
                locked INTEGER NOT NULL DEFAULT 0,
                UNIQUE(tournament_id, name),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS roster_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                user_id INTEGER,
                display_name TEXT NOT NULL,
                position TEXT NOT NULL DEFAULT '',
                is_sub INTEGER NOT NULL DEFAULT 0,
                UNIQUE(tournament_id, display_name),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
                FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS registrations (
                tournament_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'registered',
                registered_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(tournament_id, user_id),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS checkins (
                tournament_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(tournament_id, user_id),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS panels (
                tournament_id INTEGER NOT NULL,
                panel_type TEXT NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY(tournament_id, panel_type),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                round_number INTEGER NOT NULL,
                team1_id INTEGER NOT NULL,
                team2_id INTEGER NOT NULL,
                best_of INTEGER NOT NULL DEFAULT 3,
                team1_score INTEGER,
                team2_score INTEGER,
                status TEXT NOT NULL DEFAULT 'scheduled',
                reported_by INTEGER,
                approved_by INTEGER,
                screenshot_url TEXT,
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
                FOREIGN KEY(team1_id) REFERENCES teams(id) ON DELETE CASCADE,
                FOREIGN KEY(team2_id) REFERENCES teams(id) ON DELETE CASCADE
            );


            CREATE TABLE IF NOT EXISTS schedule_settings (
                tournament_id INTEGER PRIMARY KEY,
                locked INTEGER NOT NULL DEFAULT 0,
                published_channel_id INTEGER,
                published_message_id INTEGER,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(tournament_id)
                    REFERENCES tournaments(id)
                    ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS schedule_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(tournament_id)
                    REFERENCES tournaments(id)
                    ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS player_event_stats (
                tournament_id INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                user_id INTEGER,
                display_name TEXT NOT NULL,
                goals INTEGER NOT NULL DEFAULT 0,
                assists INTEGER NOT NULL DEFAULT 0,
                interceptions INTEGER NOT NULL DEFAULT 0,
                saves INTEGER NOT NULL DEFAULT 0,
                wins INTEGER NOT NULL DEFAULT 0,
                mvps INTEGER NOT NULL DEFAULT 0,
                performance_points INTEGER NOT NULL DEFAULT 0,
                updated_by INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(tournament_id, display_name),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
                FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS placement_rankings (
                tournament_id INTEGER NOT NULL,
                rank_number INTEGER,
                team_position INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                user_id INTEGER,
                display_name TEXT NOT NULL,
                performance_points INTEGER NOT NULL,
                generated_at TEXT NOT NULL,
                PRIMARY KEY(tournament_id, display_name),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );



            CREATE TABLE IF NOT EXISTS player_card_scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL UNIQUE,
                author_id INTEGER NOT NULL,
                attachment_url TEXT NOT NULL,
                rematch_name TEXT,
                position TEXT,
                playstyle TEXT,
                ego TEXT,
                primary_strength TEXT,
                rank_text TEXT,
                confidence REAL NOT NULL DEFAULT 0,
                role_match INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                raw_result TEXT NOT NULL DEFAULT '',
                reviewed_by INTEGER,
                created_at TEXT NOT NULL,
                reviewed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS card_scan_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                actor_id INTEGER,
                details TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(scan_id) REFERENCES player_card_scans(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS player_profiles (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                rematch_name TEXT,
                player_card_url TEXT,
                card_message_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(guild_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS availability (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                week_key TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(guild_id, user_id, week_key)
            );

            CREATE TABLE IF NOT EXISTS trophies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                trophy_name TEXT NOT NULL,
                tournament_id INTEGER,
                awarded_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS draft_state (
                tournament_id INTEGER PRIMARY KEY,
                current_pick INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'inactive',
                pick_order TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS draft_picks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                pick_number INTEGER NOT NULL,
                team_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                picked_at TEXT NOT NULL,
                UNIQUE(tournament_id, user_id),
                FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
                FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS seasons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                started_at TEXT NOT NULL,
                ended_at TEXT
            );

            CREATE TABLE IF NOT EXISTS challenges (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                challenger_id INTEGER NOT NULL,
                defender_id INTEGER NOT NULL,
                challenger_rank INTEGER NOT NULL,
                defender_rank INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                completed_at TEXT
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

        await self.connection.commit()

        # Safe, repeatable column migrations for older Globo databases.
        match_columns = {
            row["name"]
            for row in await self.fetchall("PRAGMA table_info(matches)")
        }

        migrations = {
            "schedule_order": (
                "ALTER TABLE matches "
                "ADD COLUMN schedule_order INTEGER NOT NULL DEFAULT 0"
            ),
            "pitch": (
                "ALTER TABLE matches "
                "ADD COLUMN pitch TEXT"
            ),
            "scheduled_at": (
                "ALTER TABLE matches "
                "ADD COLUMN scheduled_at TEXT"
            ),
            "notes": (
                "ALTER TABLE matches "
                "ADD COLUMN notes TEXT"
            ),
        }

        for column_name, sql in migrations.items():
            if column_name not in match_columns:
                await self.connection.execute(sql)

        await self._apply_versioned_migrations()

        await self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS
            idx_matches_tournament_order
            ON matches(
                tournament_id,
                round_number,
                schedule_order,
                id
            )
            """
        )
        await self.connection.commit()

    async def _apply_versioned_migrations(self) -> None:
        """Apply ordered, idempotent migrations and record each version."""
        assert self.connection
        await self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
        await self.connection.commit()
        applied = {
            row["version"]
            for row in await self.fetchall("SELECT version FROM schema_migrations")
        }
        migrations: list[tuple[int, str, str]] = [
            (1, "operational_systems", _OPERATIONAL_SCHEMA),
            (2, "integrity_indexes", _INTEGRITY_INDEXES),
            (3, "production_operations", _PRODUCTION_SCHEMA),
            (4, "public_roster_openings", _ROSTER_OPENINGS_SCHEMA),
            (5, "screenshot_stat_batches", _SCREENSHOT_STATS_SCHEMA),
            (6, "event_operations", _EVENT_OPERATIONS_SCHEMA),
            (7, "self_service_player_cards", _SELF_SERVICE_CARDS_SCHEMA),
            (8, "attacker_position_name", _ATTACKER_POSITION_MIGRATION),
            (9, "ordered_substitute_offers", _ORDERED_SUBSTITUTE_OFFERS_MIGRATION),
            (10, "ladder_challenge_center", _LADDER_CHALLENGE_SCHEMA),
            (11, "ladder_staff_ticket_feed", _LADDER_STAFF_FEED_MIGRATION),
            (12, "separate_ladder_statistics", _LADDER_STATISTICS_SCHEMA),
            (13, "dedicated_rankings_channel", _DEDICATED_RANKINGS_CHANNEL_MIGRATION),
            (14, "toxicity_deescalation_cases", _TOXICITY_CASES_SCHEMA),
            (15, "moderation_channel_watch", _MODERATION_WATCH_SCHEMA),
            (16, "automatic_match_result_intake", _AUTOMATIC_RESULT_INTAKE_SCHEMA),
            (17, "duplicate_image_protection", _DUPLICATE_IMAGE_PROTECTION_SCHEMA),
            (18, "thousand_player_scale_indexes", _THOUSAND_PLAYER_SCALE_INDEXES),
            (19, "perceptual_duplicate_image_protection", _PERCEPTUAL_DUPLICATE_SCHEMA),
            (20, "verified_evidence_archives", _EVIDENCE_ARCHIVE_SCHEMA),
            (21, "authoritative_tournament_workflow", _AUTHORITATIVE_WORKFLOW_SCHEMA),
            (22, "ladder_3v3_squads", _LADDER_3V3_SQUADS_SCHEMA),
            (23, "series_result_evidence_exceptions", _SERIES_RESULT_EXCEPTION_SCHEMA),
            (24, "ladder_availability_heatmap", _LADDER_AVAILABILITY_SCHEMA),
            (25, "club_event_polls", _CLUB_EVENT_POLL_SCHEMA),
            (26, "event_os_core", _EVENT_OS_SCHEMA),
            (27, "event_team_building", _EVENT_TEAM_BUILDING_SCHEMA),
            (28, "volunteer_staff_program", _VOLUNTEER_STAFF_SCHEMA),
            (29, "evidence_intake_safety", _EVIDENCE_INTAKE_SAFETY_SCHEMA),
            (30, "member_broadcast_delivery", _MEMBER_BROADCAST_SCHEMA),
            (31, "player_card_design_versions", _PLAYER_CARD_DESIGN_SCHEMA),
            (32, "canonical_match_passports", _MATCH_PASSPORT_SCHEMA),
            (33, "repair_match_passport_foreign_key", _MATCH_PASSPORT_FK_REPAIR_SCHEMA),
            (34, "immutable_stat_ledger", _STAT_LEDGER_SCHEMA),
            (35, "immutable_stat_ledger_guards", _STAT_LEDGER_GUARDS_SCHEMA),
            (36, "immutable_ladder_evidence", _LADDER_EVIDENCE_SCHEMA),
            (37, "restart_safe_evidence_prompts", _EVIDENCE_PROMPT_SCHEMA),
            (38, "evidence_queue_alerts", _EVIDENCE_QUEUE_ALERT_SCHEMA),
            (
                39,
                "expand_evidence_queue_alert_types",
                _EVIDENCE_QUEUE_ALERT_TYPES_SCHEMA,
            ),
            (
                40,
                "reversible_ladder_results",
                _REVERSIBLE_LADDER_RESULTS_SCHEMA,
            ),
        ]
        for version, name, script in migrations:
            if version in applied:
                continue
            await self.connection.execute("BEGIN IMMEDIATE")
            try:
                await self.connection.executescript(script)
                await self.connection.execute(
                    "INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                    (version, name, utc_now()),
                )
                await self.connection.commit()
            except Exception:
                await self.connection.rollback()
                raise

    async def set_setting(self, guild_id: int, key: str, value: str) -> None:
        await self.execute(
            """
            INSERT INTO guild_settings(guild_id,setting_key,setting_value)
            VALUES(?,?,?)
            ON CONFLICT(guild_id,setting_key)
            DO UPDATE SET setting_value=excluded.setting_value
            """,
            (guild_id, key, value),
        )

    async def get_setting(self, guild_id: int, key: str) -> str | None:
        row = await self.fetchone(
            "SELECT setting_value FROM guild_settings WHERE guild_id=? AND setting_key=?",
            (guild_id, key),
        )
        return row["setting_value"] if row else None

    async def audit(self, guild_id: int, actor_id: int, action: str, details: str) -> None:
        await self.execute(
            "INSERT INTO audit_log(guild_id,actor_id,action,details,created_at) VALUES(?,?,?,?,?)",
            (guild_id, actor_id, action, details, utc_now()),
        )

_ATTACKER_POSITION_MIGRATION = """
UPDATE roster_members
SET position='Attacker'
WHERE lower(trim(position))='forward';

UPDATE replacement_queue
SET preferred_positions='Attacker'
WHERE lower(trim(preferred_positions))='forward';

UPDATE roster_openings
SET position='Attacker'
WHERE lower(trim(position))='forward';

UPDATE player_card_details
SET position='Attacker'
WHERE lower(trim(position))='forward';
"""

_TOXICITY_CASES_SCHEMA = """
CREATE TABLE IF NOT EXISTS toxicity_cases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER,
    issued_by INTEGER NOT NULL,
    primary_user_id INTEGER NOT NULL,
    secondary_user_id INTEGER,
    reason TEXT NOT NULL DEFAULT '',
    primary_strike INTEGER NOT NULL,
    secondary_strike INTEGER,
    primary_acknowledged_at TEXT,
    secondary_acknowledged_at TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    resolution_note TEXT,
    resolved_by INTEGER,
    resolved_at TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_toxicity_cases_guild_status
ON toxicity_cases(guild_id, status, created_at);

CREATE INDEX IF NOT EXISTS idx_toxicity_cases_primary
ON toxicity_cases(guild_id, primary_user_id, created_at);

CREATE INDEX IF NOT EXISTS idx_toxicity_cases_secondary
ON toxicity_cases(guild_id, secondary_user_id, created_at);
"""

_MODERATION_WATCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS moderation_watch_channels (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    configured_by INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(guild_id, channel_id)
);

CREATE TABLE IF NOT EXISTS moderation_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    trigger_user_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'staff_review',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_moderation_incidents_guild_time
ON moderation_incidents(guild_id, created_at);
"""

_AUTOMATIC_RESULT_INTAKE_SCHEMA = """
ALTER TABLE scoreboard_submissions ADD COLUMN source_message_id INTEGER;
ALTER TABLE stat_scan_batches ADD COLUMN source_message_id INTEGER;

CREATE UNIQUE INDEX IF NOT EXISTS idx_scoreboard_source_message
ON scoreboard_submissions(source_message_id)
WHERE source_message_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_stat_batch_source_message
ON stat_scan_batches(source_message_id)
WHERE source_message_id IS NOT NULL;
"""

_DUPLICATE_IMAGE_PROTECTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_match_images (
    content_hash TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    attachment_url TEXT NOT NULL,
    match_id INTEGER,
    batch_id INTEGER,
    processed_at TEXT NOT NULL,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE SET NULL,
    FOREIGN KEY(batch_id) REFERENCES stat_scan_batches(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_processed_match_images_message
ON processed_match_images(message_id);
"""

_THOUSAND_PLAYER_SCALE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_registrations_event_status_time
ON registrations(tournament_id,status,registered_at,user_id);

CREATE INDEX IF NOT EXISTS idx_roster_event_user_team
ON roster_members(tournament_id,user_id,team_id);

CREATE INDEX IF NOT EXISTS idx_checkins_event_status_user
ON checkins(tournament_id,status,user_id);

CREATE INDEX IF NOT EXISTS idx_replacement_queue_event_status_time
ON replacement_queue(tournament_id,status,joined_at,user_id);

CREATE INDEX IF NOT EXISTS idx_player_event_rank
ON player_event_stats(tournament_id,performance_points DESC,user_id);

CREATE INDEX IF NOT EXISTS idx_career_stats_guild_user
ON career_match_stats(guild_id,user_id,match_id);

CREATE INDEX IF NOT EXISTS idx_stat_batches_match_status
ON stat_scan_batches(match_id,status,id);

CREATE INDEX IF NOT EXISTS idx_stat_rows_batch_user
ON stat_scan_rows(batch_id,user_id,team_id);

CREATE INDEX IF NOT EXISTS idx_scoreboard_match_status
ON scoreboard_submissions(match_id,status,id);

CREATE INDEX IF NOT EXISTS idx_profiles_guild_rematch
ON player_profiles(guild_id,rematch_name);

CREATE INDEX IF NOT EXISTS idx_alias_lookup
ON player_aliases(guild_id,alias,user_id);
"""

_PERCEPTUAL_DUPLICATE_SCHEMA = """
ALTER TABLE processed_match_images ADD COLUMN perceptual_hash TEXT;

CREATE INDEX IF NOT EXISTS idx_processed_images_perceptual
ON processed_match_images(guild_id,perceptual_hash)
WHERE perceptual_hash IS NOT NULL;
"""

_EVIDENCE_ARCHIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_archives (
    source_message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL,
    archive_channel_id INTEGER NOT NULL,
    archive_message_id INTEGER NOT NULL,
    match_id INTEGER NOT NULL,
    archived_at TEXT NOT NULL,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_evidence_archives_match
ON evidence_archives(match_id,archive_message_id);
"""

_AUTHORITATIVE_WORKFLOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_workflow (
    match_id INTEGER PRIMARY KEY REFERENCES matches(id) ON DELETE CASCADE,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'scheduled'
        CHECK(state IN (
            'scheduled','missing_evidence','evidence_received',
            'extraction_review','identity_review','ready_for_approval',
            'approved','published','archived','needs_correction',
            'rejected','voided','reopened'
        )),
    public_state TEXT NOT NULL DEFAULT 'provisional'
        CHECK(public_state IN (
            'provisional','evidence_complete','official','archived'
        )),
    required_game_sheets INTEGER NOT NULL DEFAULT 0,
    received_game_sheets INTEGER NOT NULL DEFAULT 0,
    expected_players INTEGER NOT NULL DEFAULT 10,
    linked_players INTEGER NOT NULL DEFAULT 0,
    series_result_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(series_result_status IN ('pending','approved','rejected','voided')),
    player_stats_status TEXT NOT NULL DEFAULT 'pending'
        CHECK(player_stats_status IN ('pending','approved','rejected','voided')),
    state_reason TEXT,
    updated_by INTEGER,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    published_at TEXT,
    archived_at TEXT
);

CREATE TABLE IF NOT EXISTS match_workflow_transitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    from_state TEXT,
    to_state TEXT NOT NULL,
    public_state TEXT NOT NULL,
    actor_id INTEGER,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS event_participants (
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL,
    participation_class TEXT NOT NULL
        CHECK(participation_class IN (
            'roster_starter','permanent_replacement','temporary_fill_in',
            'unused_substitute','withdrawn'
        )),
    games_played INTEGER NOT NULL DEFAULT 0,
    ranking_eligible INTEGER NOT NULL DEFAULT 0
        CHECK(ranking_eligible IN (0,1)),
    award_eligible INTEGER NOT NULL DEFAULT 0
        CHECK(award_eligible IN (0,1)),
    source TEXT NOT NULL DEFAULT 'automatic',
    updated_by INTEGER,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(tournament_id,user_id)
);

CREATE INDEX IF NOT EXISTS idx_match_workflow_event_state
ON match_workflow(tournament_id,state,match_id);

CREATE INDEX IF NOT EXISTS idx_workflow_transitions_match
ON match_workflow_transitions(match_id,id);

CREATE INDEX IF NOT EXISTS idx_event_participants_team_class
ON event_participants(tournament_id,team_id,participation_class,user_id);
"""

_ORDERED_SUBSTITUTE_OFFERS_MIGRATION = """
ALTER TABLE replacement_offers ADD COLUMN opening_id INTEGER REFERENCES roster_openings(id) ON DELETE CASCADE;
CREATE INDEX IF NOT EXISTS idx_replacement_offer_opening
ON replacement_offers(opening_id,status,expires_at);
"""

_LADDER_CHALLENGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ladder_settings (
    guild_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    panel_thread_id INTEGER,
    panel_message_id INTEGER,
    timezone TEXT NOT NULL DEFAULT 'America/New_York',
    last_window_state TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ladder_challenge_details (
    challenge_id INTEGER PRIMARY KEY,
    deadline_at TEXT NOT NULL,
    proposed_times TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT,
    challenger_checked_in_at TEXT,
    defender_checked_in_at TEXT,
    challenger_score INTEGER,
    defender_score INTEGER,
    result_reported_by INTEGER,
    evidence_url TEXT,
    review_note TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    announcement_thread_id INTEGER,
    announcement_message_id INTEGER,
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_challenges_active_players
ON challenges(guild_id,status,challenger_id,defender_id);
CREATE INDEX IF NOT EXISTS idx_ladder_deadlines
ON ladder_challenge_details(deadline_at,scheduled_at);
"""

_LADDER_3V3_SQUADS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ladder_challenge_squads (
    challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('challenger','defender')),
    server_region TEXT NOT NULL DEFAULT 'Central',
    locked_at TEXT,
    updated_by INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(challenge_id,side)
);

CREATE TABLE IF NOT EXISTS ladder_challenge_roster_members (
    challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    side TEXT NOT NULL CHECK(side IN ('challenger','defender')),
    user_id INTEGER NOT NULL,
    squad_role TEXT NOT NULL
        CHECK(squad_role IN ('captain','starter','substitute')),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    added_by INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY(challenge_id,user_id),
    FOREIGN KEY(challenge_id,side)
        REFERENCES ladder_challenge_squads(challenge_id,side)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ladder_roster_active_player
ON ladder_challenge_roster_members(user_id,active,challenge_id);

CREATE INDEX IF NOT EXISTS idx_ladder_roster_challenge_side
ON ladder_challenge_roster_members(challenge_id,side,squad_role,active);

CREATE TABLE IF NOT EXISTS ladder_challenge_checkins (
    challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    checked_in_at TEXT NOT NULL,
    PRIMARY KEY(challenge_id,user_id),
    FOREIGN KEY(challenge_id,user_id)
        REFERENCES ladder_challenge_roster_members(challenge_id,user_id)
        ON DELETE CASCADE
);
"""

_LADDER_AVAILABILITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS ladder_challenge_availability (
    challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    option_index INTEGER NOT NULL CHECK(option_index BETWEEN 0 AND 2),
    available INTEGER NOT NULL DEFAULT 1 CHECK(available IN (0,1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(challenge_id,user_id,option_index),
    FOREIGN KEY(challenge_id,user_id)
        REFERENCES ladder_challenge_roster_members(challenge_id,user_id)
        ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_ladder_availability_option
ON ladder_challenge_availability(challenge_id,option_index,available);

CREATE TABLE IF NOT EXISTS ladder_challenge_notifications (
    challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
    notification_type TEXT NOT NULL
        CHECK(notification_type IN ('24h','30m')),
    sent_at TEXT NOT NULL,
    PRIMARY KEY(challenge_id,notification_type)
);
"""

_LADDER_EVIDENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS ladder_evidence_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    challenge_id INTEGER NOT NULL
        REFERENCES challenges(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN (
            'pending','rejected','approved','void','superseded'
        )),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    challenger_score INTEGER NOT NULL CHECK(challenger_score BETWEEN 0 AND 2),
    defender_score INTEGER NOT NULL CHECK(defender_score BETWEEN 0 AND 2),
    submitted_by INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    rejection_reason TEXT,
    reviewed_by INTEGER,
    reviewed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(challenge_id,revision)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ladder_evidence_active
ON ladder_evidence_packages(challenge_id)
WHERE active=1;

CREATE INDEX IF NOT EXISTS idx_ladder_evidence_review
ON ladder_evidence_packages(guild_id,status,created_at,id);

CREATE TABLE IF NOT EXISTS ladder_evidence_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER NOT NULL
        REFERENCES ladder_evidence_packages(id) ON DELETE CASCADE,
    game_number INTEGER NOT NULL CHECK(game_number BETWEEN 1 AND 3),
    competition_evidence_id INTEGER
        REFERENCES competition_evidence(id) ON DELETE SET NULL,
    source_attachment_id INTEGER NOT NULL,
    original_filename TEXT NOT NULL,
    source_url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    perceptual_hash TEXT,
    archive_channel_id INTEGER,
    archive_message_id INTEGER,
    archive_url TEXT,
    archive_hash TEXT,
    archived_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(package_id,game_number),
    UNIQUE(source_attachment_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ladder_evidence_hash
ON ladder_evidence_items(content_hash);

CREATE TABLE IF NOT EXISTS ladder_evidence_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    challenge_id INTEGER NOT NULL
        REFERENCES challenges(id) ON DELETE CASCADE,
    package_id INTEGER
        REFERENCES ladder_evidence_packages(id) ON DELETE SET NULL,
    event_type TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    request_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ladder_evidence_events_challenge
ON ladder_evidence_events(challenge_id,created_at,id);
"""

_EVIDENCE_PROMPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_route_prompts (
    source_message_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL,
    prompt_channel_id INTEGER NOT NULL,
    prompt_message_id INTEGER NOT NULL UNIQUE,
    challenge_id INTEGER NOT NULL
        REFERENCES challenges(id) ON DELETE CASCADE,
    tournament_possible INTEGER NOT NULL DEFAULT 0
        CHECK(tournament_possible IN (0,1)),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','resolved','expired')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evidence_route_prompt_status
ON evidence_route_prompts(guild_id,status,created_at);
"""

_EVIDENCE_QUEUE_ALERT_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence_queue_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    subject_type TEXT NOT NULL
        CHECK(subject_type IN (
            'route_prompt','ladder_package','stat_batch',
            'archive_evidence'
        )),
    subject_id INTEGER NOT NULL,
    alert_type TEXT NOT NULL DEFAULT 'stalled',
    channel_id INTEGER,
    message_id INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(subject_type,subject_id,alert_type)
);

CREATE INDEX IF NOT EXISTS idx_evidence_queue_alert_open
ON evidence_queue_alerts(guild_id,resolved_at,created_at);
"""

_EVIDENCE_QUEUE_ALERT_TYPES_SCHEMA = """
CREATE TABLE evidence_queue_alerts_v39 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    subject_type TEXT NOT NULL
        CHECK(subject_type IN (
            'route_prompt','ladder_package','stat_batch',
            'archive_evidence'
        )),
    subject_id INTEGER NOT NULL,
    alert_type TEXT NOT NULL DEFAULT 'stalled',
    channel_id INTEGER,
    message_id INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE(subject_type,subject_id,alert_type)
);

INSERT OR IGNORE INTO evidence_queue_alerts_v39(
    id,guild_id,subject_type,subject_id,alert_type,
    channel_id,message_id,created_at,resolved_at)
SELECT id,guild_id,subject_type,subject_id,alert_type,
       channel_id,message_id,created_at,resolved_at
FROM evidence_queue_alerts;

DROP TABLE evidence_queue_alerts;
ALTER TABLE evidence_queue_alerts_v39 RENAME TO evidence_queue_alerts;

CREATE INDEX IF NOT EXISTS idx_evidence_queue_alert_open
ON evidence_queue_alerts(guild_id,resolved_at,created_at);
"""

_CLUB_EVENT_POLL_SCHEMA = """
CREATE TABLE IF NOT EXISTS club_event_polls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    poll_key TEXT NOT NULL,
    title TEXT NOT NULL,
    channel_id INTEGER,
    message_id INTEGER,
    opens_at TEXT NOT NULL,
    closes_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled'
        CHECK(status IN ('scheduled','open','closed','cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(guild_id,poll_key)
);

CREATE TABLE IF NOT EXISTS club_event_poll_votes (
    poll_id INTEGER NOT NULL REFERENCES club_event_polls(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    option_key TEXT NOT NULL
        CHECK(option_key IN ('one_v_one','three_v_three','draft_league','rush_cup')),
    voted_at TEXT NOT NULL,
    PRIMARY KEY(poll_id,user_id)
);

CREATE INDEX IF NOT EXISTS idx_club_event_poll_status
ON club_event_polls(guild_id,status,opens_at,closes_at);

CREATE INDEX IF NOT EXISTS idx_club_event_poll_votes
ON club_event_poll_votes(poll_id,option_key);
"""

_SERIES_RESULT_EXCEPTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_evidence_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL REFERENCES tournaments(id) ON DELETE CASCADE,
    match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    scope TEXT NOT NULL DEFAULT 'series_result_only'
        CHECK(scope='series_result_only'),
    missing_game_number INTEGER NOT NULL CHECK(missing_game_number BETWEEN 1 AND 3),
    known_winner_team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE RESTRICT,
    reason TEXT NOT NULL,
    evidence_basis TEXT NOT NULL,
    approved_by INTEGER NOT NULL,
    approved_at TEXT NOT NULL,
    revoked_by INTEGER,
    revoked_at TEXT,
    revocation_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_match_evidence_exception_active
ON match_evidence_exceptions(match_id,missing_game_number)
WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_match_evidence_exception_tournament
ON match_evidence_exceptions(tournament_id,match_id,revoked_at);
"""

_LADDER_STAFF_FEED_MIGRATION = """
ALTER TABLE ladder_settings ADD COLUMN staff_channel_id INTEGER;
"""

_LADDER_STATISTICS_SCHEMA = """
ALTER TABLE ladder_settings ADD COLUMN leaderboard_message_id INTEGER;

CREATE TABLE IF NOT EXISTS challenge_player_stats (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    matches INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    games_won INTEGER NOT NULL DEFAULT 0,
    games_lost INTEGER NOT NULL DEFAULT 0,
    challenges_issued INTEGER NOT NULL DEFAULT 0,
    defenses INTEGER NOT NULL DEFAULT 0,
    successful_challenges INTEGER NOT NULL DEFAULT 0,
    successful_defenses INTEGER NOT NULL DEFAULT 0,
    current_streak INTEGER NOT NULL DEFAULT 0,
    best_streak INTEGER NOT NULL DEFAULT 0,
    ranks_climbed INTEGER NOT NULL DEFAULT 0,
    goals INTEGER NOT NULL DEFAULT 0,
    assists INTEGER NOT NULL DEFAULT 0,
    interceptions INTEGER NOT NULL DEFAULT 0,
    saves INTEGER NOT NULL DEFAULT 0,
    mvps INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(guild_id,user_id)
);

CREATE TABLE IF NOT EXISTS challenge_stats_applied (
    challenge_id INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL,
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS challenge_player_performance (
    challenge_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    goals INTEGER NOT NULL DEFAULT 0,
    assists INTEGER NOT NULL DEFAULT 0,
    interceptions INTEGER NOT NULL DEFAULT 0,
    saves INTEGER NOT NULL DEFAULT 0,
    mvps INTEGER NOT NULL DEFAULT 0,
    approved_by INTEGER NOT NULL,
    approved_at TEXT NOT NULL,
    PRIMARY KEY(challenge_id,user_id),
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE CASCADE
);
"""

_DEDICATED_RANKINGS_CHANNEL_MIGRATION = """
ALTER TABLE ladder_settings ADD COLUMN leaderboard_channel_id INTEGER;
"""


_OPERATIONAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_wizard_drafts (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    step TEXT NOT NULL DEFAULT 'basics',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS replacement_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    preferred_positions TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'waiting',
    joined_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(tournament_id, user_id),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS replacement_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    queue_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    offered_by INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    expires_at TEXT NOT NULL,
    responded_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(queue_id) REFERENCES replacement_queue(id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS live_match_centers (
    tournament_id INTEGER PRIMARY KEY,
    channel_id INTEGER,
    message_id INTEGER,
    active_match_id INTEGER,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(active_match_id) REFERENCES matches(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS scoreboard_submissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL,
    submitted_by INTEGER NOT NULL,
    attachment_url TEXT NOT NULL,
    extracted_team1_score INTEGER,
    extracted_team2_score INTEGER,
    confidence REAL NOT NULL DEFAULT 0,
    raw_result TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_by INTEGER,
    review_note TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS match_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    actor_id INTEGER,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS career_match_stats (
    match_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    goals INTEGER NOT NULL DEFAULT 0,
    assists INTEGER NOT NULL DEFAULT 0,
    interceptions INTEGER NOT NULL DEFAULT 0,
    saves INTEGER NOT NULL DEFAULT 0,
    mvps INTEGER NOT NULL DEFAULT 0,
    win INTEGER NOT NULL DEFAULT 0,
    approved_at TEXT NOT NULL,
    PRIMARY KEY(match_id, user_id),
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS player_aliases (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    alias TEXT NOT NULL COLLATE NOCASE,
    created_at TEXT NOT NULL,
    PRIMARY KEY(guild_id, alias)
);

CREATE TABLE IF NOT EXISTS team_headquarters (
    team_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    category_id INTEGER,
    text_channel_id INTEGER,
    voice_channel_id INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS automation_state (
    tournament_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    executed_at TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(tournament_id, action),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);
"""

_INTEGRITY_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_tournaments_guild_status
ON tournaments(guild_id, status);
CREATE INDEX IF NOT EXISTS idx_roster_user
ON roster_members(tournament_id, user_id);
CREATE INDEX IF NOT EXISTS idx_matches_status
ON matches(tournament_id, status, round_number, schedule_order);
CREATE INDEX IF NOT EXISTS idx_replacement_public
ON replacement_queue(guild_id, tournament_id, status, joined_at);
CREATE INDEX IF NOT EXISTS idx_scoreboard_pending
ON scoreboard_submissions(status, created_at);
CREATE INDEX IF NOT EXISTS idx_career_user
ON career_match_stats(guild_id, user_id, approved_at);
CREATE INDEX IF NOT EXISTS idx_audit_guild_time
ON audit_log(guild_id, created_at DESC);
"""

_PRODUCTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS bracket_entries (
    tournament_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    seed INTEGER NOT NULL,
    losses INTEGER NOT NULL DEFAULT 0,
    eliminated INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(tournament_id, team_id),
    UNIQUE(tournament_id, seed),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bracket_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL,
    round_number INTEGER NOT NULL,
    phase TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(tournament_id, round_number),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bracket_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bracket_round_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    team1_id INTEGER,
    team2_id INTEGER,
    winner_id INTEGER,
    loser_id INTEGER,
    team1_score INTEGER,
    team2_score INTEGER,
    status TEXT NOT NULL DEFAULT 'scheduled',
    reported_by INTEGER,
    approved_by INTEGER,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(bracket_round_id, position),
    FOREIGN KEY(bracket_round_id) REFERENCES bracket_rounds(id) ON DELETE CASCADE,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(team1_id) REFERENCES teams(id) ON DELETE SET NULL,
    FOREIGN KEY(team2_id) REFERENCES teams(id) ON DELETE SET NULL,
    FOREIGN KEY(winner_id) REFERENCES teams(id) ON DELETE SET NULL,
    FOREIGN KEY(loser_id) REFERENCES teams(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS announcement_deliveries (
    tournament_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    channel_id INTEGER,
    message_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(tournament_id, action),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS dashboard_panels (
    guild_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    tournament_id INTEGER,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_bracket_active
ON bracket_matches(tournament_id, status, id);
CREATE INDEX IF NOT EXISTS idx_announcements_pending
ON announcement_deliveries(status, updated_at);
"""

_ROSTER_OPENINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS roster_openings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    roster_member_id INTEGER NOT NULL,
    absent_user_id INTEGER,
    absent_display_name TEXT NOT NULL,
    position TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    posted_by INTEGER NOT NULL,
    channel_id INTEGER,
    message_id INTEGER,
    claimed_by INTEGER,
    claimed_display_name TEXT,
    created_at TEXT NOT NULL,
    claimed_at TEXT,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE CASCADE,
    FOREIGN KEY(roster_member_id) REFERENCES roster_members(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_opening_per_roster_spot
ON roster_openings(roster_member_id) WHERE status='open';
CREATE INDEX IF NOT EXISTS idx_roster_openings_public
ON roster_openings(guild_id,tournament_id,status,created_at);
"""

_SCREENSHOT_STATS_SCHEMA = """
CREATE TABLE IF NOT EXISTS stat_scan_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    match_id INTEGER NOT NULL,
    submitted_by INTEGER NOT NULL,
    image_urls TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    raw_result TEXT NOT NULL DEFAULT '',
    extraction_confidence REAL NOT NULL DEFAULT 0,
    reviewed_by INTEGER,
    review_note TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS stat_scan_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    row_number INTEGER NOT NULL,
    detected_name TEXT NOT NULL,
    user_id INTEGER,
    team_id INTEGER,
    goals INTEGER NOT NULL DEFAULT 0,
    assists INTEGER NOT NULL DEFAULT 0,
    interceptions INTEGER NOT NULL DEFAULT 0,
    saves INTEGER NOT NULL DEFAULT 0,
    mvps INTEGER NOT NULL DEFAULT 0,
    confidence REAL NOT NULL DEFAULT 0,
    resolution TEXT NOT NULL DEFAULT 'unresolved',
    UNIQUE(batch_id,row_number),
    FOREIGN KEY(batch_id) REFERENCES stat_scan_batches(id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS stat_scoring_keys (
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    goals_weight INTEGER NOT NULL DEFAULT 3,
    assists_weight INTEGER NOT NULL DEFAULT 2,
    interceptions_weight INTEGER NOT NULL DEFAULT 1,
    saves_weight INTEGER NOT NULL DEFAULT 1,
    wins_weight INTEGER NOT NULL DEFAULT 2,
    mvps_weight INTEGER NOT NULL DEFAULT 2,
    updated_by INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(guild_id,tournament_id),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_stat_batches_match ON stat_scan_batches(match_id,status,created_at);
CREATE INDEX IF NOT EXISTS idx_stat_rows_resolution ON stat_scan_rows(batch_id,resolution,row_number);
"""

_EVENT_OPERATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_state_history (
 id INTEGER PRIMARY KEY AUTOINCREMENT,tournament_id INTEGER NOT NULL,old_state TEXT,new_state TEXT NOT NULL,
 changed_by INTEGER NOT NULL,reason TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL,
 FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS match_disputes (
 id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,tournament_id INTEGER NOT NULL,match_id INTEGER NOT NULL,
 opened_by INTEGER NOT NULL,category TEXT NOT NULL,details TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'open',
 resolved_by INTEGER,resolution TEXT,created_at TEXT NOT NULL,resolved_at TEXT,
 FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS match_corrections (
 id INTEGER PRIMARY KEY AUTOINCREMENT,match_id INTEGER NOT NULL,actor_id INTEGER NOT NULL,before_data TEXT NOT NULL,
 after_data TEXT NOT NULL,reason TEXT NOT NULL,created_at TEXT NOT NULL,
 FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS match_rooms (
 match_id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,category_id INTEGER,text_channel_id INTEGER,voice_channel_id INTEGER,
 status TEXT NOT NULL DEFAULT 'open',created_by INTEGER NOT NULL,created_at TEXT NOT NULL,closed_at TEXT,
 FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS idx_disputes_open ON match_disputes(guild_id,tournament_id,status,created_at);
CREATE INDEX IF NOT EXISTS idx_state_history ON event_state_history(tournament_id,created_at);
"""

_EVENT_OS_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_preset_instances (
    tournament_id INTEGER PRIMARY KEY,
    preset_key TEXT NOT NULL,
    lifecycle_state TEXT NOT NULL DEFAULT 'draft',
    configuration TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS event_lifecycle_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS event_phases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL,
    phase_key TEXT NOT NULL,
    phase_order INTEGER NOT NULL,
    format TEXT NOT NULL,
    best_of INTEGER NOT NULL DEFAULT 3,
    status TEXT NOT NULL DEFAULT 'pending',
    configuration TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(tournament_id, phase_key),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

ALTER TABLE matches ADD COLUMN phase_id INTEGER REFERENCES event_phases(id) ON DELETE SET NULL;
ALTER TABLE matches ADD COLUMN bracket_match_id INTEGER REFERENCES bracket_matches(id) ON DELETE SET NULL;
ALTER TABLE matches ADD COLUMN evidence_state TEXT NOT NULL DEFAULT 'missing';
ALTER TABLE matches ADD COLUMN lifecycle_state TEXT NOT NULL DEFAULT 'scheduled';

CREATE UNIQUE INDEX IF NOT EXISTS idx_matches_bracket_link
ON matches(bracket_match_id) WHERE bracket_match_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_event_phase_status
ON event_phases(tournament_id,status,phase_order);
CREATE INDEX IF NOT EXISTS idx_event_lifecycle
ON event_preset_instances(lifecycle_state,tournament_id);

INSERT OR IGNORE INTO event_phases(
    tournament_id,phase_key,phase_order,format,best_of,status,
    configuration,created_at,completed_at
)
SELECT
    r.tournament_id,
    r.phase || '_' || r.round_number,
    r.round_number,
    'single_elimination',
    t.best_of,
    r.status,
    '{}',
    r.created_at,
    r.completed_at
FROM bracket_rounds r
JOIN tournaments t ON t.id=r.tournament_id;

INSERT OR IGNORE INTO matches(
    tournament_id,round_number,team1_id,team2_id,best_of,
    team1_score,team2_score,status,reported_by,approved_by,
    schedule_order,phase_id,bracket_match_id,evidence_state,lifecycle_state
)
SELECT
    b.tournament_id,r.round_number,b.team1_id,b.team2_id,t.best_of,
    b.team1_score,b.team2_score,b.status,b.reported_by,b.approved_by,
    b.position,p.id,b.id,
    CASE WHEN b.status='completed' THEN 'legacy_unverified' ELSE 'missing' END,
    CASE WHEN b.status='completed' THEN 'official' ELSE 'scheduled' END
FROM bracket_matches b
JOIN bracket_rounds r ON r.id=b.bracket_round_id
JOIN tournaments t ON t.id=b.tournament_id
JOIN event_phases p
  ON p.tournament_id=b.tournament_id
 AND p.phase_key=(r.phase || '_' || r.round_number)
WHERE b.team1_id IS NOT NULL AND b.team2_id IS NOT NULL;
"""

_EVENT_TEAM_BUILDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS byot_team_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL,
    captain_id INTEGER NOT NULL,
    team_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    team_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(tournament_id,captain_id),
    UNIQUE(tournament_id,team_name),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(team_id) REFERENCES teams(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS byot_team_members (
    application_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    slot_type TEXT NOT NULL DEFAULT 'starter',
    accepted_at TEXT,
    status TEXT NOT NULL DEFAULT 'invited',
    PRIMARY KEY(application_id,user_id),
    FOREIGN KEY(application_id) REFERENCES byot_team_applications(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS event_date_options (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL,
    option_number INTEGER NOT NULL,
    starts_at TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    UNIQUE(tournament_id,option_number),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS event_date_availability (
    date_option_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    available INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(date_option_id,user_id),
    FOREIGN KEY(date_option_id) REFERENCES event_date_options(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS event_draft_pool (
    tournament_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0,
    drafted_team_id INTEGER,
    added_at TEXT NOT NULL,
    PRIMARY KEY(tournament_id,user_id),
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE CASCADE,
    FOREIGN KEY(drafted_team_id) REFERENCES teams(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_byot_status
ON byot_team_applications(tournament_id,status,id);
CREATE INDEX IF NOT EXISTS idx_event_date_responses
ON event_date_availability(date_option_id,available);
CREATE INDEX IF NOT EXISTS idx_event_draft_available
ON event_draft_pool(tournament_id,approved,drafted_team_id);
"""

_VOLUNTEER_STAFF_SCHEMA = """
CREATE TABLE IF NOT EXISTS volunteer_applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    department TEXT NOT NULL,
    motivation TEXT NOT NULL,
    timezone TEXT NOT NULL,
    availability TEXT NOT NULL,
    conflict_answer TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_by INTEGER,
    review_note TEXT,
    review_thread_id INTEGER,
    review_message_id INTEGER,
    trial_expires_at TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_volunteer_application
ON volunteer_applications(guild_id,user_id)
WHERE status IN ('pending','trial');

CREATE TABLE IF NOT EXISTS volunteer_staff_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(application_id)
        REFERENCES volunteer_applications(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_volunteer_review_queue
ON volunteer_applications(guild_id,status,created_at,id);
"""

_EVIDENCE_INTAKE_SAFETY_SCHEMA = """
CREATE TABLE IF NOT EXISTS competition_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    source_channel_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    source_attachment_id INTEGER,
    submitted_by INTEGER,
    competition_type TEXT NOT NULL DEFAULT 'tournament',
    tournament_id INTEGER,
    match_id INTEGER,
    challenge_id INTEGER,
    game_number INTEGER,
    original_filename TEXT NOT NULL DEFAULT '',
    attachment_url TEXT NOT NULL,
    content_hash TEXT,
    perceptual_hash TEXT,
    state TEXT NOT NULL DEFAULT 'RECEIVED'
        CHECK(state IN (
            'RECEIVED','ROUTED','EXTRACTED','NEEDS_REVIEW','APPROVED',
            'APPLIED','ARCHIVED','DUPLICATE','REJECTED','VOID'
        )),
    quarantine_reasons TEXT NOT NULL DEFAULT '[]',
    duplicate_of_id INTEGER,
    stat_batch_id INTEGER,
    result_submission_id INTEGER,
    archive_channel_id INTEGER,
    archive_message_id INTEGER,
    archived_at TEXT,
    approved_by INTEGER,
    approved_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE SET NULL,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE SET NULL,
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE SET NULL,
    FOREIGN KEY(duplicate_of_id) REFERENCES competition_evidence(id)
        ON DELETE SET NULL,
    FOREIGN KEY(stat_batch_id) REFERENCES stat_scan_batches(id)
        ON DELETE SET NULL,
    FOREIGN KEY(result_submission_id) REFERENCES scoreboard_submissions(id)
        ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_evidence_attachment
ON competition_evidence(guild_id,source_attachment_id)
WHERE source_attachment_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_evidence_source_attachment
ON competition_evidence(source_message_id,source_attachment_id)
WHERE source_attachment_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_evidence_exact_competition_hash
ON competition_evidence(
    guild_id,competition_type,COALESCE(tournament_id,0),content_hash
)
WHERE content_hash IS NOT NULL AND state != 'DUPLICATE';

CREATE INDEX IF NOT EXISTS idx_evidence_match_state
ON competition_evidence(match_id,state,id);

CREATE INDEX IF NOT EXISTS idx_evidence_review_queue
ON competition_evidence(guild_id,state,created_at,id)
WHERE state='NEEDS_REVIEW';

CREATE INDEX IF NOT EXISTS idx_evidence_perceptual
ON competition_evidence(guild_id,perceptual_hash)
WHERE perceptual_hash IS NOT NULL;

CREATE TABLE IF NOT EXISTS application_idempotency (
    operation_key TEXT PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    operation_type TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'STARTED'
        CHECK(status IN ('STARTED','APPLIED','REVERSED','FAILED')),
    result_payload TEXT NOT NULL DEFAULT '{}',
    actor_id INTEGER,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    reversed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_application_entity
ON application_idempotency(
    guild_id,operation_type,entity_type,entity_id,status
);

INSERT OR IGNORE INTO competition_evidence(
    guild_id,source_channel_id,source_message_id,source_attachment_id,
    submitted_by,competition_type,tournament_id,match_id,
    original_filename,attachment_url,content_hash,perceptual_hash,state,
    quarantine_reasons,stat_batch_id,archive_channel_id,archive_message_id,
    archived_at,created_at,updated_at
)
SELECT
    p.guild_id,p.channel_id,p.message_id,NULL,NULL,'tournament',
    m.tournament_id,p.match_id,'legacy-evidence',p.attachment_url,
    p.content_hash,p.perceptual_hash,
    CASE
        WHEN ea.archive_message_id IS NOT NULL THEN 'ARCHIVED'
        WHEN b.status='approved' THEN 'APPLIED'
        WHEN b.status='rejected' THEN 'REJECTED'
        ELSE 'EXTRACTED'
    END,
    '[]',p.batch_id,ea.archive_channel_id,ea.archive_message_id,
    ea.archived_at,p.processed_at,p.processed_at
FROM processed_match_images p
LEFT JOIN matches m ON m.id=p.match_id
LEFT JOIN stat_scan_batches b ON b.id=p.batch_id
LEFT JOIN evidence_archives ea ON ea.source_message_id=p.message_id;

INSERT OR IGNORE INTO application_idempotency(
    operation_key,guild_id,operation_type,entity_type,entity_id,status,
    result_payload,actor_id,created_at,completed_at
)
SELECT
    'legacy:stat_batch:' || b.id,b.guild_id,'PLAYER_STATS_APPROVAL',
    'stat_batch',b.id,'APPLIED','{"legacy":true}',b.reviewed_by,
    COALESCE(b.reviewed_at,b.created_at),COALESCE(b.reviewed_at,b.created_at)
FROM stat_scan_batches b
WHERE b.status='approved';

INSERT OR IGNORE INTO application_idempotency(
    operation_key,guild_id,operation_type,entity_type,entity_id,status,
    result_payload,actor_id,created_at,completed_at
)
SELECT
    'legacy:result_submission:' || s.id,t.guild_id,'RESULT_APPROVAL',
    'scoreboard_submission',s.id,'APPLIED','{"legacy":true}',s.reviewed_by,
    COALESCE(s.reviewed_at,s.created_at),COALESCE(s.reviewed_at,s.created_at)
FROM scoreboard_submissions s
JOIN matches m ON m.id=s.match_id
JOIN tournaments t ON t.id=m.tournament_id
WHERE s.status='approved';
"""

_MEMBER_BROADCAST_SCHEMA = """
CREATE TABLE IF NOT EXISTS member_broadcast_deliveries (
    campaign_key TEXT NOT NULL,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending','sent','failed','skipped')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(campaign_key,guild_id,user_id)
);

CREATE INDEX IF NOT EXISTS idx_member_broadcast_queue
ON member_broadcast_deliveries(campaign_key,guild_id,status,attempts,user_id);
"""

_PLAYER_CARD_DESIGN_SCHEMA = """
ALTER TABLE player_profiles
ADD COLUMN card_design_version INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS player_card_design_migrations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    target_version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN (
            'pending','new_posted','old_removed','completed',
            'rollback_required','failed'
        )),
    old_message_url TEXT,
    new_message_url TEXT,
    error_code TEXT,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE(guild_id,user_id,target_version)
);

CREATE INDEX IF NOT EXISTS idx_player_card_design_migration_status
ON player_card_design_migrations(guild_id,status,target_version,user_id);
"""

_MATCH_PASSPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_passports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    passport_key TEXT NOT NULL UNIQUE,
    competition_type TEXT NOT NULL DEFAULT 'tournament'
        CHECK(competition_type IN ('tournament','ladder')),
    tournament_id INTEGER,
    match_id INTEGER,
    challenge_id INTEGER,
    channel_id INTEGER,
    message_id INTEGER,
    public_state TEXT NOT NULL DEFAULT 'scheduled'
        CHECK(public_state IN (
            'scheduled','live','review','provisional','official','archived'
        )),
    content_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE SET NULL,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE SET NULL,
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_match_passport_match
ON match_passports(guild_id,match_id)
WHERE match_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_match_passport_challenge
ON match_passports(guild_id,challenge_id)
WHERE challenge_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_match_passport_message
ON match_passports(guild_id,channel_id,message_id);
"""

_MATCH_PASSPORT_FK_REPAIR_SCHEMA = """
CREATE TABLE IF NOT EXISTS match_passports_m32_backup AS
SELECT * FROM match_passports;

CREATE TABLE match_passports_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    passport_key TEXT NOT NULL UNIQUE,
    competition_type TEXT NOT NULL DEFAULT 'tournament'
        CHECK(competition_type IN ('tournament','ladder')),
    tournament_id INTEGER,
    match_id INTEGER,
    challenge_id INTEGER,
    channel_id INTEGER,
    message_id INTEGER,
    public_state TEXT NOT NULL DEFAULT 'scheduled'
        CHECK(public_state IN (
            'scheduled','live','review','provisional','official','archived'
        )),
    content_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(tournament_id) REFERENCES tournaments(id) ON DELETE SET NULL,
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE SET NULL,
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE SET NULL
);

INSERT OR IGNORE INTO match_passports_v2 SELECT * FROM match_passports;
DROP TABLE match_passports;
ALTER TABLE match_passports_v2 RENAME TO match_passports;

CREATE UNIQUE INDEX idx_match_passport_match
ON match_passports(guild_id,match_id) WHERE match_id IS NOT NULL;
CREATE UNIQUE INDEX idx_match_passport_challenge
ON match_passports(guild_id,challenge_id) WHERE challenge_id IS NOT NULL;
CREATE INDEX idx_match_passport_message
ON match_passports(guild_id,channel_id,message_id);
"""

_STAT_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS stat_ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    match_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    source_type TEXT NOT NULL
        CHECK(source_type IN ('stat_batch','manual_adjustment')),
    source_id INTEGER NOT NULL,
    source_row_id INTEGER,
    entry_type TEXT NOT NULL
        CHECK(entry_type IN ('APPLY','REVERSE','ADJUST')),
    reverses_entry_id INTEGER,
    participation_delta INTEGER NOT NULL DEFAULT 0,
    goals_delta INTEGER NOT NULL DEFAULT 0,
    assists_delta INTEGER NOT NULL DEFAULT 0,
    interceptions_delta INTEGER NOT NULL DEFAULT 0,
    saves_delta INTEGER NOT NULL DEFAULT 0,
    mvps_delta INTEGER NOT NULL DEFAULT 0,
    operation_key TEXT NOT NULL,
    actor_id INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(operation_key,source_row_id,user_id),
    FOREIGN KEY(match_id) REFERENCES matches(id) ON DELETE RESTRICT,
    FOREIGN KEY(reverses_entry_id)
        REFERENCES stat_ledger_entries(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_stat_ledger_match
ON stat_ledger_entries(guild_id,match_id,user_id,id);
CREATE INDEX IF NOT EXISTS idx_stat_ledger_event
ON stat_ledger_entries(tournament_id,user_id,id);
CREATE INDEX IF NOT EXISTS idx_stat_ledger_source
ON stat_ledger_entries(source_type,source_id,entry_type,id);

INSERT OR IGNORE INTO stat_ledger_entries(
    guild_id,tournament_id,match_id,user_id,team_id,source_type,source_id,
    source_row_id,entry_type,participation_delta,goals_delta,assists_delta,
    interceptions_delta,saves_delta,mvps_delta,operation_key,actor_id,reason,
    created_at
)
SELECT
    b.guild_id,b.tournament_id,b.match_id,r.user_id,r.team_id,
    'stat_batch',b.id,r.id,'APPLY',1,r.goals,r.assists,
    r.interceptions,r.saves,r.mvps,
    'legacy:stat_batch:' || b.id,
    COALESCE(b.reviewed_by,0),
    'Migration 34 baseline from approved screenshot row',
    COALESCE(b.reviewed_at,b.created_at)
FROM stat_scan_batches b
JOIN stat_scan_rows r ON r.batch_id=b.id
WHERE b.status='approved' AND r.user_id IS NOT NULL;

INSERT OR IGNORE INTO stat_ledger_entries(
    guild_id,tournament_id,match_id,user_id,team_id,source_type,source_id,
    source_row_id,entry_type,participation_delta,goals_delta,assists_delta,
    interceptions_delta,saves_delta,mvps_delta,operation_key,actor_id,reason,
    created_at
)
WITH approved_scan AS (
    SELECT
        b.match_id,r.user_id,r.team_id,
        SUM(r.goals) AS goals,SUM(r.assists) AS assists,
        SUM(r.interceptions) AS interceptions,SUM(r.saves) AS saves,
        SUM(r.mvps) AS mvps
    FROM stat_scan_batches b
    JOIN stat_scan_rows r ON r.batch_id=b.id
    WHERE b.status='approved' AND r.user_id IS NOT NULL
    GROUP BY b.match_id,r.user_id,r.team_id
)
SELECT
    c.guild_id,m.tournament_id,c.match_id,c.user_id,c.team_id,
    'manual_adjustment',c.match_id,NULL,'ADJUST',
    CASE WHEN s.user_id IS NULL THEN 1 ELSE 0 END,
    c.goals-COALESCE(s.goals,0),
    c.assists-COALESCE(s.assists,0),
    c.interceptions-COALESCE(s.interceptions,0),
    c.saves-COALESCE(s.saves,0),
    c.mvps-COALESCE(s.mvps,0),
    'legacy:career-adjustment:' || c.match_id || ':' || c.user_id,
    0,'Migration 34 reconciliation to verified career totals',c.approved_at
FROM career_match_stats c
JOIN matches m ON m.id=c.match_id
LEFT JOIN approved_scan s
  ON s.match_id=c.match_id AND s.user_id=c.user_id
 AND s.team_id=c.team_id
WHERE s.user_id IS NULL
   OR c.goals<>s.goals
   OR c.assists<>s.assists
   OR c.interceptions<>s.interceptions
   OR c.saves<>s.saves
   OR c.mvps<>s.mvps;
"""

_STAT_LEDGER_GUARDS_SCHEMA = """
CREATE TRIGGER IF NOT EXISTS stat_ledger_entries_no_update
BEFORE UPDATE ON stat_ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'stat_ledger_entries is append-only');
END;

CREATE TRIGGER IF NOT EXISTS stat_ledger_entries_no_delete
BEFORE DELETE ON stat_ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'stat_ledger_entries is append-only');
END;
"""

_SELF_SERVICE_CARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS player_card_details (
 guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,position TEXT NOT NULL,playstyle TEXT NOT NULL,
 ego TEXT NOT NULL,player_class TEXT NOT NULL,primary_strength TEXT NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(guild_id,user_id));
CREATE TABLE IF NOT EXISTS player_card_uids (
 id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,uid_code TEXT,
 UNIQUE(guild_id,user_id),UNIQUE(uid_code));
"""

_REVERSIBLE_LADDER_RESULTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ladder_result_snapshots (
    challenge_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    tournament_id INTEGER NOT NULL,
    ranks_json TEXT NOT NULL,
    stats_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    reversed_at TEXT,
    reversed_by INTEGER,
    reversal_reason TEXT,
    FOREIGN KEY(challenge_id) REFERENCES challenges(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_ladder_result_snapshots_active
ON ladder_result_snapshots(guild_id,reversed_at,challenge_id);
"""
