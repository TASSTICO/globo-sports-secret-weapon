from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import asyncio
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
                position TEXT NOT NULL DEFAULT 'Flexible',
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
    position TEXT NOT NULL DEFAULT 'Flexible',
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

_SELF_SERVICE_CARDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS player_card_details (
 guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,position TEXT NOT NULL,playstyle TEXT NOT NULL,
 ego TEXT NOT NULL,player_class TEXT NOT NULL,primary_strength TEXT NOT NULL,updated_at TEXT NOT NULL,
 PRIMARY KEY(guild_id,user_id));
CREATE TABLE IF NOT EXISTS player_card_uids (
 id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,uid_code TEXT,
 UNIQUE(guild_id,user_id),UNIQUE(uid_code));
"""
