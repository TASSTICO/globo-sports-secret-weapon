from __future__ import annotations

import json
import re

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_match_participant, require_staff
from config import settings
from database import utc_now


class LiveCenterCog(commands.Cog):
    live = app_commands.Group(name="live", description="Live matches and scoreboard review.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def _match(self, match_id: int):
        return await self.bot.db.fetchone(
            """SELECT m.*,a.name team1_name,b.name team2_name FROM matches m
               JOIN teams a ON a.id=m.team1_id JOIN teams b ON b.id=m.team2_id WHERE m.id=?""", (match_id,))

    async def _embed(self, tournament_id: int) -> discord.Embed:
        matches = await self.bot.db.fetchall(
            """SELECT m.*,a.name team1_name,b.name team2_name FROM matches m
               JOIN teams a ON a.id=m.team1_id JOIN teams b ON b.id=m.team2_id
               WHERE m.tournament_id=? AND m.status IN ('live','reported')
               ORDER BY CASE m.status WHEN 'live' THEN 0 ELSE 1 END,m.round_number,m.schedule_order LIMIT 12""",
            (tournament_id,),
        )
        embed = discord.Embed(title="Globo Sports Live Match Center", color=discord.Color.red())
        if not matches:
            embed.description = "No matches are live or awaiting approval."
        for match in matches:
            score = "–" if match["team1_score"] is None else f"{match['team1_score']}–{match['team2_score']}"
            embed.add_field(name=f"Match {match['id']} · {match['status'].upper()}",
                            value=f"{match['team1_name']} **{score}** {match['team2_name']}", inline=False)
        embed.set_footer(text=f"Updated {utc_now()}")
        return embed

    async def _refresh(self, tournament_id: int) -> None:
        row = await self.bot.db.fetchone("SELECT * FROM live_match_centers WHERE tournament_id=?", (tournament_id,))
        if not row or not row["channel_id"] or not row["message_id"]:
            return
        channel = self.bot.get_channel(row["channel_id"])
        if channel:
            try:
                message = await channel.fetch_message(row["message_id"])
                await message.edit(embed=await self._embed(tournament_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

    @live.command(name="post", description="Post or replace an event's live match center.")
    async def post(self, interaction: discord.Interaction, tournament_id: int,
                   channel: discord.TextChannel | None = None):
        if not await require_staff(interaction):
            return
        target = channel or interaction.channel
        await interaction.response.defer(ephemeral=True)
        message = await target.send(embed=await self._embed(tournament_id))
        await self.bot.db.execute(
            """INSERT INTO live_match_centers(tournament_id,channel_id,message_id,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(tournament_id) DO UPDATE SET channel_id=excluded.channel_id,
               message_id=excluded.message_id,updated_at=excluded.updated_at""",
            (tournament_id, target.id, message.id, utc_now()),
        )
        await interaction.followup.send(f"Live center posted: {message.jump_url}", ephemeral=True)

    @live.command(name="start", description="Mark a scheduled match live.")
    async def start(self, interaction: discord.Interaction, match_id: int):
        if not await require_staff(interaction):
            return
        match = await self._match(match_id)
        if not match or match["status"] not in ("scheduled", "reported"):
            await interaction.response.send_message("Match is not startable.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE matches SET status='live' WHERE id=?", (match_id,))
        await self.bot.db.execute("INSERT INTO match_events(match_id,event_type,actor_id,created_at) VALUES(?,'started',?,?)",
                                  (match_id, interaction.user.id, utc_now()))
        await self._refresh(match["tournament_id"])
        await interaction.response.send_message(f"Match `{match_id}` is live.")

    @live.command(name="score", description="Update the provisional score of a live match.")
    async def score(self, interaction: discord.Interaction, match_id: int,
                    team1_score: app_commands.Range[int, 0, 99], team2_score: app_commands.Range[int, 0, 99]):
        if not await require_match_participant(interaction, match_id):
            return
        match = await self._match(match_id)
        if not match or match["status"] != "live":
            await interaction.response.send_message("That match is not live.", ephemeral=True)
            return
        await self.bot.db.execute("UPDATE matches SET team1_score=?,team2_score=? WHERE id=?",
                                  (team1_score, team2_score, match_id))
        await self.bot.db.execute(
            "INSERT INTO match_events(match_id,event_type,actor_id,payload,created_at) VALUES(?,'score_update',?,?,?)",
            (match_id, interaction.user.id, json.dumps([team1_score, team2_score]), utc_now()),
        )
        await self._refresh(match["tournament_id"])
        await interaction.response.send_message("Live score updated.", ephemeral=True)

    async def _extract_score(self, attachment_url: str, team1: str, team2: str) -> tuple[int | None, int | None, float, str]:
        if not settings.openai_api_key:
            return None, None, 0.0, "Vision API is not configured"
        from openai import AsyncOpenAI
        client = AsyncOpenAI(api_key=settings.openai_api_key)
        response = await client.responses.create(
            model=settings.openai_vision_model,
            input=[{"role": "user", "content": [
                {"type": "input_text", "text": f"Read this match scoreboard for {team1} vs {team2}. Return only JSON: {{\"team1_score\": integer, \"team2_score\": integer, \"confidence\": 0..1}}."},
                {"type": "input_image", "image_url": attachment_url},
            ]}],
        )
        raw = response.output_text
        match = re.search(r"\{.*\}", raw, re.S)
        data = json.loads(match.group(0) if match else raw)
        return int(data["team1_score"]), int(data["team2_score"]), float(data.get("confidence", 0)), raw

    @live.command(name="submit-scoreboard", description="Extract a result from a screenshot for staff approval.")
    async def submit_scoreboard(self, interaction: discord.Interaction, match_id: int,
                                screenshot: discord.Attachment):
        if not await require_match_participant(interaction, match_id):
            return
        match = await self._match(match_id)
        if not match or not (screenshot.content_type or "").startswith("image/"):
            await interaction.response.send_message("Match or image attachment is invalid.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            score1, score2, confidence, raw = await self._extract_score(
                screenshot.url, match["team1_name"], match["team2_name"])
        except Exception as exc:
            score1, score2, confidence, raw = None, None, 0.0, f"Extraction failed: {type(exc).__name__}"
        submission_id = await self.bot.db.execute(
            """INSERT INTO scoreboard_submissions(match_id,submitted_by,attachment_url,
               extracted_team1_score,extracted_team2_score,confidence,raw_result,status,created_at)
               VALUES(?,?,?,?,?,?,?,'pending',?)""",
            (match_id, interaction.user.id, screenshot.url, score1, score2, confidence, raw[:4000], utc_now()),
        )
        await self.bot.db.execute("UPDATE matches SET status='reported',reported_by=?,screenshot_url=? WHERE id=?",
                                  (interaction.user.id, screenshot.url, match_id))
        await self._refresh(match["tournament_id"])
        await interaction.followup.send(
            f"Submission `{submission_id}` queued. Extracted score: `{score1}–{score2}` (confidence {confidence:.0%}). Staff approval is required.", ephemeral=True)

    @live.command(name="review-scoreboard", description="Approve, correct, or reject a screenshot result.")
    async def review_scoreboard(self, interaction: discord.Interaction, submission_id: int,
                                decision: str, team1_score: int | None = None,
                                team2_score: int | None = None, note: str = ""):
        if not await require_staff(interaction):
            return
        row = await self.bot.db.fetchone(
            """SELECT s.*,m.best_of,m.tournament_id FROM scoreboard_submissions s
               JOIN matches m ON m.id=s.match_id WHERE s.id=? AND s.status='pending'""", (submission_id,))
        decision = decision.lower()
        if not row or decision not in {"approve", "reject"}:
            await interaction.response.send_message("Pending submission or decision not found.", ephemeral=True)
            return
        score1 = row["extracted_team1_score"] if team1_score is None else team1_score
        score2 = row["extracted_team2_score"] if team2_score is None else team2_score
        wins_needed = row["best_of"] // 2 + 1
        if decision == "approve" and (score1 is None or score2 is None or max(score1, score2) != wins_needed or score1 == score2):
            await interaction.response.send_message(
                f"Approved score must have one winner at `{wins_needed}` wins for best-of-{row['best_of']}.", ephemeral=True)
            return
        status = "approved" if decision == "approve" else "rejected"
        await self.bot.db.execute(
            """UPDATE scoreboard_submissions SET status=?,extracted_team1_score=?,extracted_team2_score=?,
               reviewed_by=?,review_note=?,reviewed_at=? WHERE id=?""",
            (status, score1, score2, interaction.user.id, note[:500], utc_now(), submission_id),
        )
        if decision == "approve":
            await self.bot.db.execute(
                "UPDATE matches SET team1_score=?,team2_score=?,status='completed',approved_by=? WHERE id=?",
                (score1, score2, interaction.user.id, row["match_id"]),
            )
        else:
            await self.bot.db.execute("UPDATE matches SET status='scheduled' WHERE id=?", (row["match_id"],))
        await self.bot.db.audit(interaction.guild_id, interaction.user.id,
                                f"scoreboard.{status}", f"submission={submission_id}; note={note[:200]}")
        await self._refresh(row["tournament_id"])
        await interaction.response.send_message(f"Submission `{submission_id}` {status}.", ephemeral=True)

    @live.command(name="status", description="Show live matches and pending scoreboard reviews.")
    async def status(self, interaction: discord.Interaction, tournament_id: int):
        pending = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM scoreboard_submissions s JOIN matches m ON m.id=s.match_id
               WHERE m.tournament_id=? AND s.status='pending'""", (tournament_id,))
        embed = await self._embed(tournament_id)
        embed.add_field(name="Pending screenshot reviews", value=str(pending["total"]), inline=False)
        await interaction.response.send_message(embed=embed)


async def setup(bot: commands.Bot):
    await bot.add_cog(LiveCenterCog(bot))
