from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from database import utc_now


VALID_QUARANTINE_REASONS = frozenset(
    {
        "MATCH_UNRESOLVED",
        "GAME_UNRESOLVED",
        "PLAYER_UNRESOLVED",
        "SCORE_CONFLICT",
        "TOTALS_MISMATCH",
        "IMAGE_UNREADABLE",
        "EXACT_DUPLICATE",
        "POSSIBLE_NEAR_DUPLICATE",
        "INCOMPLETE_PACKAGE",
        "ARCHIVE_FAILED",
    }
)


@dataclass(frozen=True)
class EvidenceRegistration:
    evidence_id: int
    state: str
    duplicate_of_id: int | None = None


class EvidenceSafety:
    """Authoritative, restart-safe evidence and application ledger."""

    def __init__(self, database) -> None:
        self.db = database

    async def register(
        self,
        *,
        guild_id: int,
        channel_id: int,
        message_id: int,
        attachment_id: int | None,
        submitted_by: int | None,
        filename: str,
        attachment_url: str,
        content_hash: str | None,
        perceptual_hash: str | None,
        competition_type: str = "tournament",
        tournament_id: int | None = None,
        match_id: int | None = None,
        challenge_id: int | None = None,
        game_number: int | None = None,
        state: str = "RECEIVED",
        reasons: tuple[str, ...] = (),
    ) -> EvidenceRegistration:
        clean_reasons = sorted(set(reasons))
        invalid = set(clean_reasons) - VALID_QUARANTINE_REASONS
        if invalid:
            raise ValueError(f"Unknown evidence reason codes: {sorted(invalid)}")
        now = utc_now()
        async with self.db._write_lock:
            connection = self.db.connection
            await connection.execute("BEGIN IMMEDIATE")
            try:
                existing = None
                if attachment_id is not None:
                    existing = await (
                        await connection.execute(
                            """SELECT id,state,duplicate_of_id
                               FROM competition_evidence
                               WHERE guild_id=? AND source_attachment_id=?""",
                            (guild_id, attachment_id),
                        )
                    ).fetchone()
                if not existing and content_hash:
                    existing = await (
                        await connection.execute(
                            """SELECT id,state,duplicate_of_id
                               FROM competition_evidence
                               WHERE guild_id=? AND competition_type=?
                                 AND COALESCE(tournament_id,0)=COALESCE(?,0)
                                 AND content_hash=? AND state!='DUPLICATE'
                               ORDER BY id LIMIT 1""",
                            (
                                guild_id,
                                competition_type,
                                tournament_id,
                                content_hash,
                            ),
                        )
                    ).fetchone()
                if existing:
                    await connection.commit()
                    return EvidenceRegistration(
                        existing["id"],
                        "DUPLICATE",
                        existing["duplicate_of_id"] or existing["id"],
                    )
                cursor = await connection.execute(
                    """INSERT INTO competition_evidence(
                       guild_id,source_channel_id,source_message_id,
                       source_attachment_id,submitted_by,competition_type,
                       tournament_id,match_id,challenge_id,game_number,
                       original_filename,attachment_url,content_hash,
                       perceptual_hash,state,quarantine_reasons,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        guild_id,
                        channel_id,
                        message_id,
                        attachment_id,
                        submitted_by,
                        competition_type,
                        tournament_id,
                        match_id,
                        challenge_id,
                        game_number,
                        filename[:255],
                        attachment_url,
                        content_hash,
                        perceptual_hash,
                        state,
                        json.dumps(clean_reasons),
                        now,
                        now,
                    ),
                )
                await connection.commit()
                return EvidenceRegistration(cursor.lastrowid, state)
            except (sqlite3.IntegrityError, Exception):
                await connection.rollback()
                raise

    async def update(
        self,
        evidence_id: int,
        *,
        state: str,
        reasons: tuple[str, ...] = (),
        match_id: int | None = None,
        tournament_id: int | None = None,
        stat_batch_id: int | None = None,
        result_submission_id: int | None = None,
    ) -> None:
        invalid = set(reasons) - VALID_QUARANTINE_REASONS
        if invalid:
            raise ValueError(f"Unknown evidence reason codes: {sorted(invalid)}")
        await self.db.execute(
            """UPDATE competition_evidence
               SET state=?,quarantine_reasons=?,
                   match_id=COALESCE(?,match_id),
                   tournament_id=COALESCE(?,tournament_id),
                   stat_batch_id=COALESCE(?,stat_batch_id),
                   result_submission_id=COALESCE(?,result_submission_id),
                   updated_at=?
               WHERE id=?""",
            (
                state,
                json.dumps(sorted(set(reasons))),
                match_id,
                tournament_id,
                stat_batch_id,
                result_submission_id,
                utc_now(),
                evidence_id,
            ),
        )

    async def claim_operation(
        self,
        *,
        operation_key: str,
        guild_id: int,
        operation_type: str,
        entity_type: str,
        entity_id: int,
        actor_id: int | None,
    ) -> tuple[bool, dict]:
        """Return False with the saved result when an operation already succeeded."""
        async with self.db._write_lock:
            connection = self.db.connection
            await connection.execute("BEGIN IMMEDIATE")
            try:
                existing = await (
                    await connection.execute(
                        """SELECT status,result_payload
                           FROM application_idempotency WHERE operation_key=?""",
                        (operation_key,),
                    )
                ).fetchone()
                if existing:
                    await connection.commit()
                    payload = json.loads(existing["result_payload"] or "{}")
                    return existing["status"] != "APPLIED", payload
                await connection.execute(
                    """INSERT INTO application_idempotency(
                       operation_key,guild_id,operation_type,entity_type,
                       entity_id,status,actor_id,created_at)
                       VALUES(?,?,?,?,?,'STARTED',?,?)""",
                    (
                        operation_key,
                        guild_id,
                        operation_type,
                        entity_type,
                        entity_id,
                        actor_id,
                        utc_now(),
                    ),
                )
                await connection.commit()
                return True, {}
            except Exception:
                await connection.rollback()
                raise

    async def complete_operation(
        self, operation_key: str, result_payload: dict
    ) -> None:
        await self.db.execute(
            """UPDATE application_idempotency
               SET status='APPLIED',result_payload=?,completed_at=?
               WHERE operation_key=?""",
            (
                json.dumps(result_payload, separators=(",", ":"), sort_keys=True),
                utc_now(),
                operation_key,
            ),
        )

    async def fail_operation(self, operation_key: str, error: str) -> None:
        await self.db.execute(
            """UPDATE application_idempotency
               SET status='FAILED',result_payload=?,completed_at=?
               WHERE operation_key=?""",
            (
                json.dumps({"error": error[:1000]}),
                utc_now(),
                operation_key,
            ),
        )
