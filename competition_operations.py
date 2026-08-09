from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class OperationsIssue:
    code: str
    label: str
    count: int
    blocking_at_finalization: bool = True


class CompetitionOperations:
    """Read-only operational truth shared by Event OS and Commissioner views."""

    def __init__(self, database) -> None:
        self.db = database

    async def pending_work(
        self,
        *,
        guild_id: int,
        tournament_id: int,
    ) -> list[OperationsIssue]:
        queries = (
            (
                "RESULT_REVIEW",
                "series result submissions awaiting staff approval",
                """SELECT COUNT(*) total
                   FROM scoreboard_submissions s
                   JOIN matches m ON m.id=s.match_id
                   JOIN tournaments t ON t.id=m.tournament_id
                   WHERE t.guild_id=? AND m.tournament_id=?
                     AND s.status='pending'""",
            ),
            (
                "STAT_REVIEW",
                "player-stat packages awaiting staff approval",
                """SELECT COUNT(*) total FROM stat_scan_batches
                   WHERE guild_id=? AND tournament_id=?
                     AND status IN ('pending','review','needs_review')""",
            ),
            (
                "UNKNOWN_PLAYER",
                "extracted player identities requiring pairing",
                """SELECT COUNT(*) total
                   FROM stat_scan_rows r
                   JOIN stat_scan_batches b ON b.id=r.batch_id
                   WHERE b.guild_id=? AND b.tournament_id=?
                     AND r.user_id IS NULL
                     AND b.status NOT IN ('rejected','void')""",
            ),
            (
                "EVIDENCE_REVIEW",
                "quarantined evidence items requiring review",
                """SELECT COUNT(*) total FROM competition_evidence
                   WHERE guild_id=? AND tournament_id=?
                     AND state='NEEDS_REVIEW'""",
            ),
            (
                "ARCHIVE_FAILURE",
                "approved evidence items not safely archived",
                """SELECT COUNT(*) total FROM competition_evidence
                   WHERE guild_id=? AND tournament_id=?
                     AND state IN ('APPROVED','APPLIED')
                     AND archive_message_id IS NULL""",
            ),
        )
        issues: list[OperationsIssue] = []
        for code, label, sql in queries:
            row = await self.db.fetchone(sql, (guild_id, tournament_id))
            count = int(row["total"] if row else 0)
            if count:
                issues.append(OperationsIssue(code, label, count))

        application_failure = await self.db.fetchone(
            """SELECT COUNT(*) total FROM application_idempotency
               WHERE guild_id=? AND status='FAILED'
                 AND (
                   (entity_type='tournament' AND entity_id=?)
                   OR entity_id IN (
                     SELECT id FROM matches WHERE tournament_id=?
                   )
                 )""",
            (guild_id, tournament_id, tournament_id),
        )
        if application_failure and application_failure["total"]:
            issues.append(
                OperationsIssue(
                    "APPLICATION_FAILURE",
                    "failed transactional applications requiring review",
                    int(application_failure["total"]),
                )
            )

        failed_delivery = await self.db.fetchone(
            """SELECT COUNT(*) total FROM announcement_deliveries
               WHERE tournament_id=? AND status='failed'""",
            (tournament_id,),
        )
        if failed_delivery and failed_delivery["total"]:
            issues.append(
                OperationsIssue(
                    "DELIVERY_FAILURE",
                    "failed public-panel or announcement deliveries",
                    int(failed_delivery["total"]),
                    False,
                )
            )
        return issues

    async def finalization_blockers(
        self,
        *,
        guild_id: int,
        tournament_id: int,
    ) -> list[str]:
        return [
            f"{issue.count} {issue.label}."
            for issue in await self.pending_work(
                guild_id=guild_id,
                tournament_id=tournament_id,
            )
            if issue.blocking_at_finalization
        ]
