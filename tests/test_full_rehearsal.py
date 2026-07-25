from __future__ import annotations

from pathlib import Path
import os
import struct
import tempfile
import unittest
import zlib

os.environ.setdefault("DISCORD_TOKEN", "offline-test-token")

from cogs.matches import round_robin
from cogs.live_center import LiveCenterCog
from cogs.automation import AutomationCog
from cogs.stats import StatsCog, points
from cogs.top25 import Top25Cog
from database import Database, utc_now


GUILD_ID = 1513600555690234030
STAFF_ID = 900000000000000001


class FakeBot:
    def __init__(self, db: Database):
        self.db = db

    def get_guild(self, _guild_id: int):
        return None

    def get_cog(self, _name: str):
        return None


def scoreboard_image(path: Path, left: str, right: str, left_score: int, right_score: int):
    width, height = 960, 540

    def pixel(x: int, y: int):
        if x < 10 or y < 10 or x >= width - 10 or y >= height - 10:
            return (135, 85, 255)
        if 60 <= y <= 150:
            return (22, 35, 70)
        if 180 <= y <= 380 and 70 <= x <= 390:
            return (45 + left_score * 40, 120, 220)
        if 180 <= y <= 380 and 570 <= x <= 890:
            return (220, 65 + right_score * 40, 125)
        if 420 <= y <= 480:
            return (28, 42, 75)
        return (11, 18, 38)

    raw = b"".join(
        b"\x00" + bytes(channel for x in range(width) for channel in pixel(x, y))
        for y in range(height)
    )

    def chunk(kind: bytes, data: bytes):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    metadata = (
        f"Globo Sports offline Rematch rehearsal | {left} {left_score}-{right_score} {right}"
    ).encode("utf-8")
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"tEXt", b"Description\x00" + metadata)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)


class FullPrivateRehearsal(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = Database(str(self.root / "rehearsal.db"))
        await self.db.connect()
        await self.db.create_tables()

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_complete_5v5_podium_and_ladder_rehearsal(self):
        tournament_id = await self.db.execute(
            """INSERT INTO tournaments(
               guild_id,name,mode,format,max_teams,best_of,status,created_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                GUILD_ID, "Private 5v5 Rehearsal", "5v5", "round_robin",
                6, 3, "open", STAFF_ID, utc_now(),
            ),
        )
        team_ids = []
        user_id = 100000000000000000
        for team_number in range(1, 7):
            team_id = await self.db.execute(
                "INSERT INTO teams(tournament_id,name,emoji) VALUES(?,?,?)",
                (tournament_id, f"Team {team_number}", f"{team_number}️⃣"),
            )
            team_ids.append(team_id)
            for player_number in range(1, 6):
                user_id += 1
                await self.db.execute(
                    """INSERT INTO roster_members(
                       tournament_id,team_id,user_id,display_name,position,is_sub)
                       VALUES(?,?,?,?,?,0)""",
                    (
                        tournament_id, team_id, user_id,
                        f"Team{team_number} Player{player_number}",
                        ("Goalkeeper", "Defender", "Midfielder", "Attacker", "Defender")[player_number - 1],
                    ),
                )

        match_number = 0
        for round_number, pairings in enumerate(round_robin(team_ids), 1):
            for first_team, second_team in pairings:
                match_number += 1
                first_wins = first_team < second_team
                first_score, second_score = ((2, match_number % 2) if first_wins else (match_number % 2, 2))
                image_path = self.root / f"tournament_match_{match_number:02}.png"
                scoreboard_image(
                    image_path, f"Team {team_ids.index(first_team) + 1}",
                    f"Team {team_ids.index(second_team) + 1}", first_score, second_score,
                )
                match_id = await self.db.execute(
                    """INSERT INTO matches(
                       tournament_id,round_number,team1_id,team2_id,best_of,
                       team1_score,team2_score,status,reported_by,approved_by,screenshot_url)
                       VALUES(?,?,?,?,3,?,?,'completed',?,?,?)""",
                    (
                        tournament_id, round_number, first_team, second_team,
                        first_score, second_score, STAFF_ID, STAFF_ID, image_path.as_uri(),
                    ),
                )
                await self.db.execute(
                    """INSERT INTO scoreboard_submissions(
                       match_id,submitted_by,attachment_url,extracted_team1_score,
                       extracted_team2_score,confidence,raw_result,status,reviewed_by,
                       created_at,reviewed_at)
                       VALUES(?,?,?,?,?,0.99,?,'approved',?,?,?)""",
                    (
                        match_id, STAFF_ID, image_path.as_uri(), first_score, second_score,
                        '{"offline_rehearsal":true}', STAFF_ID, utc_now(), utc_now(),
                    ),
                )
                await self.db.execute(
                    """INSERT INTO stat_scan_batches(
                       guild_id,tournament_id,match_id,submitted_by,image_urls,
                       status,raw_result,extraction_confidence,reviewed_by,
                       reviewed_at,created_at)
                       VALUES(?,?,?,?,?,'approved',?,1.0,?,?,?)""",
                    (
                        GUILD_ID,
                        tournament_id,
                        match_id,
                        STAFF_ID,
                        str(
                            [
                                image_path.with_name(
                                    f"{image_path.stem}_game_{game}.png"
                                ).as_uri()
                                for game in range(
                                    1, first_score + second_score + 1
                                )
                            ]
                        ).replace("'", '"'),
                        '{"offline_rehearsal":true}',
                        STAFF_ID,
                        utc_now(),
                        utc_now(),
                    ),
                )

        self.assertEqual(match_number, 15, "Six-team round robin must contain 15 matches.")
        self.assertEqual(len(list(self.root.glob("tournament_match_*.png"))), 15)

        # Exercise the same correction and undo paths exposed by the ticket buttons.
        live = LiveCenterCog(FakeBot(self.db))
        first_submission = await self.db.fetchone(
            "SELECT id,match_id FROM scoreboard_submissions ORDER BY id LIMIT 1"
        )
        corrected, _ = await live.correct_submission(
            first_submission["id"], STAFF_ID, 2, 1, "Private rehearsal correction"
        )
        self.assertTrue(corrected)
        correction = await self.db.fetchone(
            "SELECT COUNT(*) total FROM match_corrections WHERE match_id=?",
            (first_submission["match_id"],),
        )
        self.assertEqual(correction["total"], 1)
        voided, _ = await live.void_submission(first_submission["id"], STAFF_ID)
        self.assertTrue(voided)
        reset_match = await self.db.fetchone(
            "SELECT status,team1_score,team2_score FROM matches WHERE id=?",
            (first_submission["match_id"],),
        )
        self.assertEqual(reset_match["status"], "scheduled")
        self.assertIsNone(reset_match["team1_score"])
        replacement_submission = await self.db.execute(
            """INSERT INTO scoreboard_submissions(
               match_id,submitted_by,attachment_url,extracted_team1_score,
               extracted_team2_score,confidence,raw_result,status,created_at)
               VALUES(?,?,?,?,?,0.99,?,'pending',?)""",
            (
                first_submission["match_id"], STAFF_ID,
                (self.root / "tournament_match_01.png").as_uri(),
                2, 0, '{"offline_rehearsal":true}', utc_now(),
            ),
        )
        approved, _, _ = await live.apply_review(
            replacement_submission, STAFF_ID, "approve"
        )
        self.assertTrue(approved)
        automation = AutomationCog.__new__(AutomationCog)
        automation.bot = FakeBot(self.db)
        ready, ready_message = await automation.tournament_ready(tournament_id)
        self.assertTrue(ready, ready_message)

        roster = await self.db.fetchall(
            "SELECT * FROM roster_members WHERE tournament_id=? ORDER BY team_id,id",
            (tournament_id,),
        )
        team_wins = {}
        for player_index, player in enumerate(roster, 1):
            wins = 6 - team_ids.index(player["team_id"]) - 1
            team_wins[player["team_id"]] = wins
            goals = (player_index * 3) % 9
            assists = (player_index * 2) % 7
            interceptions = (player_index * 5) % 13
            saves = (player_index * 7) % 11 if player["position"] == "Goalkeeper" else 0
            mvps = 1 if player_index % 6 == 0 else 0
            total = points(goals, assists, interceptions, saves, wins, mvps)
            await self.db.execute(
                """INSERT INTO player_event_stats(
                   tournament_id,team_id,user_id,display_name,goals,assists,
                   interceptions,saves,wins,mvps,performance_points,updated_by,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    tournament_id, player["team_id"], player["user_id"], player["display_name"],
                    goals, assists, interceptions, saves, wins, mvps, total, STAFF_ID, utc_now(),
                ),
            )

        standings = []
        for team_id in team_ids:
            matches = await self.db.fetchall(
                """SELECT * FROM matches WHERE tournament_id=? AND status='completed'
                   AND (team1_id=? OR team2_id=?)""",
                (tournament_id, team_id, team_id),
            )
            pts = gd = gf = 0
            for match in matches:
                own = match["team1_score"] if match["team1_id"] == team_id else match["team2_score"]
                other = match["team2_score"] if match["team1_id"] == team_id else match["team1_score"]
                gf += own
                gd += own - other
                pts += 3 if own > other else 0
            standings.append((team_id, pts, gd, gf))
        standings.sort(key=lambda item: (item[1], item[2], item[3]), reverse=True)
        self.assertEqual([row[0] for row in standings[:3]], team_ids[:3])

        generated, generation_message = await StatsCog(
            FakeBot(self.db)
        ).generate_placement_automatically(tournament_id)
        self.assertTrue(generated, generation_message)
        self.assertEqual(
            (await self.db.fetchone(
                "SELECT COUNT(*) total FROM placement_rankings WHERE tournament_id=? AND rank_number IS NOT NULL",
                (tournament_id,),
            ))["total"],
            25,
        )

        for place, (team_id, *_rest) in enumerate(standings[:3], 1):
            trophy = ("🥇 Champions", "🥈 Runner-Up", "🥉 Third Place")[place - 1]
            players = await self.db.fetchall(
                "SELECT user_id FROM roster_members WHERE tournament_id=? AND team_id=?",
                (tournament_id, team_id),
            )
            for player in players:
                await self.db.execute(
                    """INSERT INTO trophies(guild_id,user_id,trophy_name,tournament_id,awarded_at)
                       VALUES(?,?,?,?,?)""",
                    (GUILD_ID, player["user_id"], trophy, tournament_id, utc_now()),
                )
        self.assertEqual(
            (await self.db.fetchone(
                "SELECT COUNT(*) total FROM trophies WHERE tournament_id=?", (tournament_id,)
            ))["total"],
            15,
        )

        challenger = await self.db.fetchone(
            "SELECT * FROM placement_rankings WHERE tournament_id=? AND rank_number=15",
            (tournament_id,),
        )
        defender = await self.db.fetchone(
            "SELECT * FROM placement_rankings WHERE tournament_id=? AND rank_number=12",
            (tournament_id,),
        )
        challenge_id = await self.db.execute(
            """INSERT INTO challenges(
               guild_id,challenger_id,defender_id,challenger_rank,defender_rank,status,created_at)
               VALUES(?,?,?,?,?,'awaiting_review',?)""",
            (
                GUILD_ID, challenger["user_id"], defender["user_id"],
                challenger["rank_number"], defender["rank_number"], utc_now(),
            ),
        )
        evidence = []
        for image_number in range(1, 4):
            image_path = self.root / f"ladder_challenge_{image_number}.png"
            scoreboard_image(image_path, challenger["display_name"], defender["display_name"], 2, 1)
            evidence.append(image_path.as_uri())
        await self.db.execute(
            """INSERT INTO ladder_challenge_details(
               challenge_id,deadline_at,scheduled_at,challenger_checked_in_at,
               defender_checked_in_at,challenger_score,defender_score,
               result_reported_by,evidence_url)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                challenge_id, utc_now(), "Private rehearsal time", utc_now(), utc_now(),
                2, 1, challenger["user_id"], "\n".join(evidence),
            ),
        )
        cog = Top25Cog.__new__(Top25Cog)
        cog.bot = FakeBot(self.db)
        challenge = await self.db.fetchone("SELECT * FROM challenges WHERE id=?", (challenge_id,))
        _summary, climbed = await cog._apply_challenger_win(challenge)
        await cog.record_challenge_outcome(challenge, 2, 1, climbed)
        await self.db.execute(
            "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
            (utc_now(), challenge_id),
        )
        self.assertEqual(climbed, 3)
        new_rank = await self.db.fetchone(
            "SELECT rank_number FROM placement_rankings WHERE tournament_id=? AND user_id=?",
            (tournament_id, challenger["user_id"]),
        )
        self.assertEqual(new_rank["rank_number"], 12)
        challenge_stats = await self.db.fetchone(
            "SELECT * FROM challenge_player_stats WHERE guild_id=? AND user_id=?",
            (GUILD_ID, challenger["user_id"]),
        )
        self.assertEqual((challenge_stats["matches"], challenge_stats["wins"]), (1, 1))
        self.assertEqual(len(list(self.root.glob("ladder_challenge_*.png"))), 3)

        unranked = await self.db.fetchone(
            """SELECT * FROM placement_rankings WHERE tournament_id=?
               AND rank_number IS NULL ORDER BY display_name LIMIT 1""",
            (tournament_id,),
        )
        rank_23 = await self.db.fetchone(
            "SELECT * FROM placement_rankings WHERE tournament_id=? AND rank_number=23",
            (tournament_id,),
        )
        displaced_25 = await self.db.fetchone(
            "SELECT * FROM placement_rankings WHERE tournament_id=? AND rank_number=25",
            (tournament_id,),
        )
        second_challenge_id = await self.db.execute(
            """INSERT INTO challenges(
               guild_id,challenger_id,defender_id,challenger_rank,defender_rank,status,created_at)
               VALUES(?,?,?,?,?,'awaiting_review',?)""",
            (
                GUILD_ID, unranked["user_id"], rank_23["user_id"], 0, 23, utc_now(),
            ),
        )
        second_evidence = []
        for image_number in range(1, 4):
            image_path = self.root / f"unranked_challenge_{image_number}.png"
            scoreboard_image(
                image_path, unranked["display_name"], rank_23["display_name"], 2, 0
            )
            second_evidence.append(image_path.as_uri())
        await self.db.execute(
            """INSERT INTO ladder_challenge_details(
               challenge_id,deadline_at,scheduled_at,challenger_checked_in_at,
               defender_checked_in_at,challenger_score,defender_score,
               result_reported_by,evidence_url)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                second_challenge_id, utc_now(), "Second private rehearsal", utc_now(),
                utc_now(), 2, 0, unranked["user_id"], "\n".join(second_evidence),
            ),
        )
        second_challenge = await self.db.fetchone(
            "SELECT * FROM challenges WHERE id=?", (second_challenge_id,)
        )
        _summary, second_climbed = await cog._apply_challenger_win(second_challenge)
        await cog.record_challenge_outcome(second_challenge, 2, 0, second_climbed)
        await self.db.execute(
            "UPDATE challenges SET status='completed',completed_at=? WHERE id=?",
            (utc_now(), second_challenge_id),
        )
        promoted = await self.db.fetchone(
            "SELECT rank_number FROM placement_rankings WHERE tournament_id=? AND user_id=?",
            (tournament_id, unranked["user_id"]),
        )
        displaced = await self.db.fetchone(
            "SELECT rank_number FROM placement_rankings WHERE tournament_id=? AND user_id=?",
            (tournament_id, displaced_25["user_id"]),
        )
        self.assertEqual(promoted["rank_number"], 23)
        self.assertIsNone(displaced["rank_number"])
        self.assertEqual(second_climbed, 3)
        self.assertEqual(len(list(self.root.glob("unranked_challenge_*.png"))), 3)
        self.assertEqual(
            (await self.db.fetchone(
                "SELECT COUNT(*) total FROM player_event_stats WHERE tournament_id=?",
                (tournament_id,),
            ))["total"],
            30,
            "Challenge approval must not modify Placement Tournament statistics.",
        )
        self.assertEqual((await self.db.fetchone("PRAGMA integrity_check"))[0], "ok")
        backup = await self.db.backup(reason="full-rehearsal")
        self.assertTrue(backup.exists())
