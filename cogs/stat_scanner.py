from __future__ import annotations

from difflib import SequenceMatcher
import csv
import io
import json
import re

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_match_participant, require_staff
from config import settings
from database import utc_now


def normalized(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def json_object(text: str) -> dict:
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]
    return json.loads(text)


class StatScannerCog(commands.Cog):
    scan = app_commands.Group(name="stat-scan", description="Extract and approve player stats from screenshots.")
    key = app_commands.Group(name="stat-key", description="Configure performance-point scoring weights.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _match(self, match_id: int):
        return await self.bot.db.fetchone(
            """SELECT m.*,t.guild_id,a.name team1_name,b.name team2_name FROM matches m
               JOIN tournaments t ON t.id=m.tournament_id JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id WHERE m.id=?""", (match_id,))

    async def _extract(self, match, urls: list[str]) -> tuple[list[dict], float, str]:
        if not settings.openai_api_key:
            raise RuntimeError("OPENAI_API_KEY is not configured")
        from openai import AsyncOpenAI
        content: list[dict] = [{
            "type": "input_text",
            "text": (
                f"Extract the complete player stat table for {match['team1_name']} vs {match['team2_name']} "
                "from all supplied screenshots. Consolidate duplicate player rows across images. Never invent a "
                "number: use 0 only when the image clearly shows zero or the stat column is absent for every player. "
                "Return only JSON with this shape: {\"players\":[{\"name\":string,\"team\":string,"
                "\"goals\":integer,\"assists\":integer,\"interceptions\":integer,\"saves\":integer,"
                "\"mvps\":integer,\"confidence\":0..1}],\"confidence\":0..1}."
            ),
        }]
        content.extend({"type": "input_image", "image_url": url} for url in urls)
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        response = await client.responses.create(
            model=settings.openai_vision_model,
            input=[{"role": "user", "content": content}],
        )
        raw = response.output_text
        data = json_object(raw)
        players = data.get("players", [])
        if not isinstance(players, list) or not players:
            raise ValueError("No player rows were detected")
        clean = []
        for item in players:
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            clean.append({
                "name": name[:100], "team": str(item.get("team", ""))[:100],
                "goals": max(0, int(item.get("goals", 0) or 0)),
                "assists": max(0, int(item.get("assists", 0) or 0)),
                "interceptions": max(0, int(item.get("interceptions", 0) or 0)),
                "saves": max(0, int(item.get("saves", 0) or 0)),
                "mvps": max(0, int(item.get("mvps", 0) or 0)),
                "confidence": min(1.0, max(0.0, float(item.get("confidence", 0) or 0))),
            })
        if not clean:
            raise ValueError("No usable player rows were detected")
        return clean, min(1.0, max(0.0, float(data.get("confidence", 0) or 0))), raw

    async def _candidates(self, match) -> list[dict]:
        roster = await self.bot.db.fetchall(
            """SELECT r.user_id,r.display_name,r.team_id FROM roster_members r
               WHERE r.tournament_id=? AND r.team_id IN (?,?) AND r.user_id IS NOT NULL""",
            (match["tournament_id"], match["team1_id"], match["team2_id"]),
        )
        aliases = await self.bot.db.fetchall(
            "SELECT user_id,alias FROM player_aliases WHERE guild_id=?", (match["guild_id"],))
        alias_map: dict[int, list[str]] = {}
        for row in aliases:
            alias_map.setdefault(row["user_id"], []).append(row["alias"])
        return [{**dict(row), "names": [row["display_name"], *alias_map.get(row["user_id"], [])]}
                for row in roster]

    def _resolve(self, detected: str, team_hint: str, match, candidates: list[dict]):
        target = normalized(detected)
        hint = normalized(team_hint)
        ranked = []
        for candidate in candidates:
            if hint:
                expected = normalized(match["team1_name"] if candidate["team_id"] == match["team1_id"]
                                      else match["team2_name"])
                if SequenceMatcher(None, hint, expected).ratio() < .55:
                    continue
            score = max(SequenceMatcher(None, target, normalized(name)).ratio() for name in candidate["names"])
            ranked.append((score, candidate))
        ranked.sort(key=lambda pair: pair[0], reverse=True)
        if not ranked or ranked[0][0] < .82:
            return None, 0.0
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < .08:
            return None, ranked[0][0]
        return ranked[0][1], ranked[0][0]

    @scan.command(name="submit", description="Extract a full player-stat batch from up to four screenshots.")
    async def submit(self, interaction: discord.Interaction, match_id: int, screenshot1: discord.Attachment,
                     screenshot2: discord.Attachment | None = None,
                     screenshot3: discord.Attachment | None = None,
                     screenshot4: discord.Attachment | None = None):
        if not await require_match_participant(interaction, match_id):
            return
        match = await self._match(match_id)
        images = [item for item in (screenshot1, screenshot2, screenshot3, screenshot4) if item]
        if not match or any(not (item.content_type or "").startswith("image/") for item in images):
            await interaction.response.send_message("Match or screenshot is invalid.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            players, confidence, raw = await self._extract(match, [item.url for item in images])
        except Exception as exc:
            await interaction.followup.send(f"Stat extraction failed: `{type(exc).__name__}: {exc}`", ephemeral=True)
            return
        batch_id = await self.bot.db.execute(
            """INSERT INTO stat_scan_batches(guild_id,tournament_id,match_id,submitted_by,image_urls,
               status,raw_result,extraction_confidence,created_at) VALUES(?,?,?,?,?,'pending',?,?,?)""",
            (interaction.guild_id, match["tournament_id"], match_id, interaction.user.id,
             json.dumps([item.url for item in images]), raw[:12000], confidence, utc_now()),
        )
        candidates = await self._candidates(match)
        resolved = 0
        for number, player in enumerate(players, 1):
            candidate, name_score = self._resolve(player["name"], player["team"], match, candidates)
            if candidate:
                resolved += 1
            await self.bot.db.execute(
                """INSERT INTO stat_scan_rows(batch_id,row_number,detected_name,user_id,team_id,goals,assists,
                   interceptions,saves,mvps,confidence,resolution) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (batch_id, number, player["name"], candidate["user_id"] if candidate else None,
                 candidate["team_id"] if candidate else None, player["goals"], player["assists"],
                 player["interceptions"], player["saves"], player["mvps"],
                 min(player["confidence"], name_score) if candidate else player["confidence"],
                 "auto" if candidate else "unresolved"),
            )
        await interaction.followup.send(
            f"Batch `{batch_id}` extracted **{len(players)}** players; **{resolved}** names auto-linked. "
            f"Run `/stat-scan review batch_id:{batch_id}`. Staff approval is required.", ephemeral=True)

    @scan.command(name="review", description="Review extracted rows and name resolution for a stat batch.")
    async def review(self, interaction: discord.Interaction, batch_id: int):
        batch = await self.bot.db.fetchone(
            "SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=?", (batch_id, interaction.guild_id))
        if not batch:
            await interaction.response.send_message("Batch not found.", ephemeral=True)
            return
        rows = await self.bot.db.fetchall(
            "SELECT * FROM stat_scan_rows WHERE batch_id=? ORDER BY row_number", (batch_id,))
        lines = []
        for row in rows:
            owner = f"<@{row['user_id']}>" if row["user_id"] else "⚠️ unresolved"
            lines.append(f"`{row['row_number']:02}` **{row['detected_name']}** → {owner} | "
                         f"G{row['goals']} A{row['assists']} I{row['interceptions']} "
                         f"S{row['saves']} M{row['mvps']} · {row['confidence']:.0%}")
        embed = discord.Embed(title=f"Screenshot Stat Batch {batch_id} · {batch['status'].upper()}",
                              description="\n".join(lines)[:4000], color=discord.Color.gold())
        embed.set_footer(text="Resolve warnings with /stat-scan assign, then approve once.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @scan.command(name="assign", description="Assign an unresolved extracted row to the correct Discord member.")
    async def assign(self, interaction: discord.Interaction, batch_id: int, row_number: int,
                     member: discord.Member):
        if not await require_staff(interaction):
            return
        batch = await self.bot.db.fetchone(
            "SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=? AND status='pending'",
            (batch_id, interaction.guild_id))
        roster = await self.bot.db.fetchone(
            "SELECT team_id FROM roster_members WHERE tournament_id=? AND user_id=?",
            (batch["tournament_id"], member.id)) if batch else None
        if not batch or not roster:
            await interaction.response.send_message("Pending batch or rostered player not found.", ephemeral=True)
            return
        await self.bot.db.execute(
            "UPDATE stat_scan_rows SET user_id=?,team_id=?,resolution='staff',confidence=1 WHERE batch_id=? AND row_number=?",
            (member.id, roster["team_id"], batch_id, row_number))
        await interaction.response.send_message("Extracted row assigned.", ephemeral=True)

    async def _weights(self, guild_id: int, tournament_id: int):
        row = await self.bot.db.fetchone(
            "SELECT * FROM stat_scoring_keys WHERE guild_id=? AND tournament_id=?", (guild_id, tournament_id))
        return dict(row) if row else {"goals_weight": 3, "assists_weight": 2, "interceptions_weight": 1,
                                     "saves_weight": 1, "wins_weight": 2, "mvps_weight": 2}

    async def _batch_warnings(self, batch, rows: list) -> list[str]:
        match = await self._match(batch["match_id"])
        if not match:
            return ["Match no longer exists"]
        roster = await self.bot.db.fetchall(
            """SELECT user_id,display_name FROM roster_members WHERE tournament_id=?
               AND team_id IN (?,?) AND is_sub=0 AND user_id IS NOT NULL""",
            (batch["tournament_id"], match["team1_id"], match["team2_id"]),
        )
        expected = {row["user_id"]: row["display_name"] for row in roster}
        seen = [row["user_id"] for row in rows if row["user_id"]]
        warnings = []
        unresolved = [str(row["row_number"]) for row in rows if not row["user_id"] or not row["team_id"]]
        if unresolved:
            warnings.append("Unresolved rows: " + ", ".join(unresolved))
        duplicates = sorted({user_id for user_id in seen if seen.count(user_id) > 1})
        if duplicates:
            warnings.append("Duplicate Discord players: " + ", ".join(f"<@{user_id}>" for user_id in duplicates))
        missing = [name for user_id, name in expected.items() if user_id not in seen]
        if missing:
            warnings.append("Missing starters: " + ", ".join(missing))
        outsiders = [row["detected_name"] for row in rows if row["user_id"] and row["user_id"] not in expected]
        if outsiders:
            warnings.append("Players outside the two starting rosters: " + ", ".join(outsiders))
        low = [str(row["row_number"]) for row in rows if row["confidence"] < .70]
        if low:
            warnings.append("Low-confidence rows requiring visual review: " + ", ".join(low))
        unusual = [str(row["row_number"]) for row in rows if max(row["goals"], row["assists"], row["interceptions"], row["saves"], row["mvps"]) > 99]
        if unusual:
            warnings.append("Unusually high values: " + ", ".join(unusual))
        return warnings

    @scan.command(name="queue", description="Show pending, approved, and rejected screenshot batches for an event.")
    async def queue(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            """SELECT b.id,b.match_id,b.status,b.extraction_confidence,COUNT(r.id) row_count,
               SUM(CASE WHEN r.user_id IS NULL THEN 1 ELSE 0 END) unresolved
               FROM stat_scan_batches b LEFT JOIN stat_scan_rows r ON r.batch_id=b.id
               WHERE b.guild_id=? AND b.tournament_id=? GROUP BY b.id ORDER BY b.match_id,b.id""",
            (interaction.guild_id, tournament_id),
        )
        icons = {"pending": "🟡", "approved": "🟢", "rejected": "🔴"}
        lines = [f"{icons.get(row['status'],'⚪')} Batch `{row['id']}` • Match `{row['match_id']}` • "
                 f"{row['row_count']} rows • {row['unresolved'] or 0} unresolved • {row['extraction_confidence']:.0%}"
                 for row in rows]
        await interaction.response.send_message(
            embed=discord.Embed(title="📸 Screenshot Processing Queue", description="\n".join(lines)[:4000] or "No batches.", color=discord.Color.gold()),
            ephemeral=True,
        )

    @scan.command(name="validate", description="Run safety checks on a screenshot batch before approval.")
    async def validate(self, interaction: discord.Interaction, batch_id: int):
        batch = await self.bot.db.fetchone("SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=?", (batch_id, interaction.guild_id))
        rows = await self.bot.db.fetchall("SELECT * FROM stat_scan_rows WHERE batch_id=? ORDER BY row_number", (batch_id,)) if batch else []
        if not batch:
            await interaction.response.send_message("Batch not found.", ephemeral=True); return
        warnings = await self._batch_warnings(batch, rows)
        text = "✅ **Ready for staff approval.**" if not warnings else "\n".join(f"⚠️ {warning}" for warning in warnings)
        await interaction.response.send_message(embed=discord.Embed(title=f"Batch {batch_id} Validation", description=text[:4000], color=discord.Color.green() if not warnings else discord.Color.orange()), ephemeral=True)

    @scan.command(name="event-audit", description="Confirm every completed match has one approved stat batch.")
    async def event_audit(self, interaction: discord.Interaction, tournament_id: int):
        matches = await self.bot.db.fetchall(
            """SELECT m.id,m.status,a.name a_name,b.name b_name FROM matches m JOIN teams a ON a.id=m.team1_id
               JOIN teams b ON b.id=m.team2_id WHERE m.tournament_id=? ORDER BY m.id""", (tournament_id,))
        lines=[]; ready=True
        for match in matches:
            approved=(await self.bot.db.fetchone("SELECT COUNT(*) n FROM stat_scan_batches WHERE match_id=? AND status='approved'",(match["id"],)))["n"]
            pending=(await self.bot.db.fetchone("SELECT COUNT(*) n FROM stat_scan_batches WHERE match_id=? AND status='pending'",(match["id"],)))["n"]
            ok=match["status"]=="completed" and approved>=1
            ready &= ok
            lines.append(f"{'✅' if ok else '❌'} Match `{match['id']}` • {match['a_name']} vs {match['b_name']} • score `{match['status']}` • stats `{approved} approved/{pending} pending`")
        title="Event Stats Complete" if ready else "Event Stats Need Attention"
        await interaction.response.send_message(embed=discord.Embed(title=f"{'✅' if ready else '⚠️'} {title}",description="\n".join(lines)[:4000],color=discord.Color.green() if ready else discord.Color.orange()),ephemeral=True)

    @scan.command(name="export", description="Export approved event totals as a CSV safety copy.")
    async def export(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction): return
        rows=await self.bot.db.fetchall("SELECT * FROM player_event_stats WHERE tournament_id=? ORDER BY performance_points DESC",(tournament_id,))
        output=io.StringIO(newline="")
        writer=csv.writer(output); writer.writerow(["discord_user_id","display_name","team_id","goals","assists","interceptions","saves","wins","mvps","performance_points"])
        for row in rows:
            writer.writerow([row["user_id"],row["display_name"],row["team_id"],row["goals"],row["assists"],row["interceptions"],row["saves"],row["wins"],row["mvps"],row["performance_points"]])
        data=io.BytesIO(output.getvalue().encode("utf-8-sig"))
        await interaction.response.send_message("Approved event-stat safety export:",file=discord.File(data,filename=f"globo-event-{tournament_id}-stats.csv"),ephemeral=True)

    async def _rebuild_event_totals(self, guild_id: int, tournament_id: int, actor_id: int) -> None:
        weights = await self._weights(guild_id, tournament_id)
        rows = await self.bot.db.fetchall(
            """SELECT c.user_id,c.team_id,r.display_name,SUM(c.goals) goals,SUM(c.assists) assists,
               SUM(c.interceptions) interceptions,SUM(c.saves) saves,SUM(c.win) wins,SUM(c.mvps) mvps
               FROM career_match_stats c JOIN matches m ON m.id=c.match_id
               JOIN roster_members r ON r.tournament_id=m.tournament_id AND r.user_id=c.user_id
               WHERE m.tournament_id=? GROUP BY c.user_id,c.team_id,r.display_name""", (tournament_id,))
        for row in rows:
            total = (row["goals"] * weights["goals_weight"] + row["assists"] * weights["assists_weight"] +
                     row["interceptions"] * weights["interceptions_weight"] + row["saves"] * weights["saves_weight"] +
                     row["wins"] * weights["wins_weight"] + row["mvps"] * weights["mvps_weight"])
            await self.bot.db.execute(
                """INSERT INTO player_event_stats(tournament_id,team_id,user_id,display_name,goals,assists,
                   interceptions,saves,wins,mvps,performance_points,updated_by,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(tournament_id,display_name) DO UPDATE SET team_id=excluded.team_id,user_id=excluded.user_id,
                   goals=excluded.goals,assists=excluded.assists,interceptions=excluded.interceptions,saves=excluded.saves,
                   wins=excluded.wins,mvps=excluded.mvps,performance_points=excluded.performance_points,
                   updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
                (tournament_id, row["team_id"], row["user_id"], row["display_name"], row["goals"], row["assists"],
                 row["interceptions"], row["saves"], row["wins"], row["mvps"], total, actor_id, utc_now()))

    @scan.command(name="approve", description="Approve one complete screenshot batch and update all player totals.")
    async def approve(self, interaction: discord.Interaction, batch_id: int, note: str = "", force: bool = False):
        if not await require_staff(interaction):
            return
        batch = await self.bot.db.fetchone(
            "SELECT * FROM stat_scan_batches WHERE id=? AND guild_id=? AND status='pending'",
            (batch_id, interaction.guild_id))
        match = await self._match(batch["match_id"]) if batch else None
        rows = await self.bot.db.fetchall("SELECT * FROM stat_scan_rows WHERE batch_id=?", (batch_id,)) if batch else []
        unresolved = [row for row in rows if not row["user_id"] or not row["team_id"]]
        duplicate_users = len({row["user_id"] for row in rows}) != len(rows)
        if not batch or not match or match["status"] != "completed":
            await interaction.response.send_message("The batch is missing or its match is not staff-approved/completed.", ephemeral=True)
            return
        if not rows or unresolved or duplicate_users:
            await interaction.response.send_message(
                "Every row must resolve to one unique rostered Discord player before approval.", ephemeral=True)
            return
        warnings = await self._batch_warnings(batch, rows)
        if warnings and not force:
            await interaction.response.send_message(
                "Validation found issues. Run `/stat-scan validate`, correct them, or approve with `force:True` and a staff note.", ephemeral=True)
            return
        if warnings and force and not note.strip():
            await interaction.response.send_message("A staff explanation is required when force-approving warnings.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.db._write_lock:
            db = self.bot.db.connection
            await db.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    won = int((row["team_id"] == match["team1_id"] and match["team1_score"] > match["team2_score"]) or
                              (row["team_id"] == match["team2_id"] and match["team2_score"] > match["team1_score"]))
                    await db.execute(
                        """INSERT INTO career_match_stats(match_id,guild_id,user_id,team_id,goals,assists,interceptions,
                           saves,mvps,win,approved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(match_id,user_id)
                           DO UPDATE SET team_id=excluded.team_id,goals=excluded.goals,assists=excluded.assists,
                           interceptions=excluded.interceptions,saves=excluded.saves,mvps=excluded.mvps,
                           win=excluded.win,approved_at=excluded.approved_at""",
                        (match["id"], interaction.guild_id, row["user_id"], row["team_id"], row["goals"],
                         row["assists"], row["interceptions"], row["saves"], row["mvps"], won, utc_now()))
                await db.execute(
                    "UPDATE stat_scan_batches SET status='approved',reviewed_by=?,review_note=?,reviewed_at=? WHERE id=?",
                    (interaction.user.id, note[:500], utc_now(), batch_id))
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        await self._rebuild_event_totals(interaction.guild_id, batch["tournament_id"], interaction.user.id)
        await self.bot.db.audit(interaction.guild_id, interaction.user.id, "stat_scan.approved",
                                f"batch={batch_id}; match={match['id']}; rows={len(rows)}")
        await interaction.followup.send(
            f"Approved `{len(rows)}` player rows. Career totals, event totals, and scoring points were rebuilt.", ephemeral=True)

    @scan.command(name="reject", description="Reject an extracted screenshot-stat batch without changing totals.")
    async def reject(self, interaction: discord.Interaction, batch_id: int, note: str = ""):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """UPDATE stat_scan_batches SET status='rejected',reviewed_by=?,review_note=?,reviewed_at=?
               WHERE id=? AND guild_id=? AND status='pending'""",
            (interaction.user.id, note[:500], utc_now(), batch_id, interaction.guild_id))
        await interaction.response.send_message("Stat batch rejected; no player totals were changed.", ephemeral=True)

    @key.command(name="show", description="Show the scoring weights used for screenshot-derived event totals.")
    async def show_key(self, interaction: discord.Interaction, tournament_id: int):
        weight = await self._weights(interaction.guild_id, tournament_id)
        await interaction.response.send_message(
            f"Goals `{weight['goals_weight']}` · Assists `{weight['assists_weight']}` · "
            f"Interceptions `{weight['interceptions_weight']}` · Saves `{weight['saves_weight']}` · "
            f"Wins `{weight['wins_weight']}` · MVPs `{weight['mvps_weight']}`")

    @key.command(name="set", description="Set event scoring weights and recalculate approved player totals.")
    async def set_key(self, interaction: discord.Interaction, tournament_id: int,
                      goals: app_commands.Range[int, 0, 100] = 3,
                      assists: app_commands.Range[int, 0, 100] = 2,
                      interceptions: app_commands.Range[int, 0, 100] = 1,
                      saves: app_commands.Range[int, 0, 100] = 1,
                      wins: app_commands.Range[int, 0, 100] = 2,
                      mvps: app_commands.Range[int, 0, 100] = 2):
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """INSERT INTO stat_scoring_keys(guild_id,tournament_id,goals_weight,assists_weight,
               interceptions_weight,saves_weight,wins_weight,mvps_weight,updated_by,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(guild_id,tournament_id) DO UPDATE SET
               goals_weight=excluded.goals_weight,assists_weight=excluded.assists_weight,
               interceptions_weight=excluded.interceptions_weight,saves_weight=excluded.saves_weight,
               wins_weight=excluded.wins_weight,mvps_weight=excluded.mvps_weight,
               updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
            (interaction.guild_id, tournament_id, goals, assists, interceptions, saves, wins, mvps,
             interaction.user.id, utc_now()))
        await self._rebuild_event_totals(interaction.guild_id, tournament_id, interaction.user.id)
        await interaction.response.send_message("Scoring key saved and approved event totals recalculated.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(StatScannerCog(bot))
