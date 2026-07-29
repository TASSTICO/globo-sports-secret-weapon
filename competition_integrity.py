from __future__ import annotations


async def match_has_official_history(db, match_id: int) -> bool:
    """Return whether deleting a match would erase official evidence/history."""
    row = await db.fetchone(
        """SELECT
             EXISTS(
               SELECT 1 FROM stat_ledger_entries WHERE match_id=?
             )
             OR EXISTS(
               SELECT 1 FROM competition_evidence
               WHERE match_id=?
                 AND state NOT IN ('DUPLICATE','REJECTED','VOID')
             )
             OR EXISTS(
               SELECT 1 FROM scoreboard_submissions
               WHERE match_id=? AND status IN ('approved','corrected')
             ) AS protected""",
        (match_id, match_id, match_id),
    )
    return bool(row and row["protected"])


async def protected_match_count(db, tournament_id: int) -> int:
    """Count event matches that must be archived or voided, never deleted."""
    row = await db.fetchone(
        """SELECT COUNT(*) AS total
           FROM matches m
           WHERE m.tournament_id=?
             AND (
               EXISTS(
                 SELECT 1 FROM stat_ledger_entries l WHERE l.match_id=m.id
               )
               OR EXISTS(
                 SELECT 1 FROM competition_evidence e
                 WHERE e.match_id=m.id
                   AND e.state NOT IN ('DUPLICATE','REJECTED','VOID')
               )
               OR EXISTS(
                 SELECT 1 FROM scoreboard_submissions s
                 WHERE s.match_id=m.id
                   AND s.status IN ('approved','corrected')
               )
             )""",
        (tournament_id,),
    )
    return int(row["total"] or 0) if row else 0


async def team_has_official_history(
    db,
    tournament_id: int,
    team_id: int,
) -> bool:
    row = await db.fetchone(
        """SELECT m.id
           FROM matches m
           WHERE m.tournament_id=?
             AND (m.team1_id=? OR m.team2_id=?)
             AND (
               EXISTS(
                 SELECT 1 FROM stat_ledger_entries l WHERE l.match_id=m.id
               )
               OR EXISTS(
                 SELECT 1 FROM competition_evidence e
                 WHERE e.match_id=m.id
                   AND e.state NOT IN ('DUPLICATE','REJECTED','VOID')
               )
               OR EXISTS(
                 SELECT 1 FROM scoreboard_submissions s
                 WHERE s.match_id=m.id
                   AND s.status IN ('approved','corrected')
               )
             )
           LIMIT 1""",
        (tournament_id, team_id, team_id),
    )
    return row is not None
