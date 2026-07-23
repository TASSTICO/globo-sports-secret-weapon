from __future__ import annotations

import json
import discord
from discord import app_commands
from discord.ext import commands

from checks import require_match_participant, require_staff, require_commissioner
from database import utc_now

GOLD = discord.Color.from_rgb(245, 183, 39)
STATES = ("draft", "registration", "scheduled", "checkin", "live", "review", "completed", "cancelled")


def card(title: str, description: str = "") -> discord.Embed:
    embed = discord.Embed(title=f"🏆 {title}", description=description, color=GOLD)
    embed.set_footer(text="Globo Sports • Secret Weapon 4.0")
    return embed


class OperationsCog(commands.Cog):
    operations = app_commands.Group(name="operations", description="Branded event operations and recovery.")
    event_state = app_commands.Group(name="event-state", description="Controlled tournament lifecycle.")
    dispute = app_commands.Group(name="dispute", description="Audited match disputes.")
    room = app_commands.Group(name="match-room", description="Private match-room automation.")
    correction = app_commands.Group(name="match-correction", description="Audited result corrections.")

    def __init__(self, bot: commands.Bot): self.bot = bot

    @operations.command(name="dashboard", description="Show the polished live operations overview.")
    async def dashboard(self, interaction: discord.Interaction, tournament_id: int):
        event = await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=? AND guild_id=?", (tournament_id, interaction.guild_id))
        if not event:
            await interaction.response.send_message("Event not found.", ephemeral=True); return
        counts = {}
        queries = {
            "Teams":"SELECT COUNT(*) n FROM teams WHERE tournament_id=?",
            "Players":"SELECT COUNT(*) n FROM roster_members WHERE tournament_id=? AND is_sub=0",
            "Live":"SELECT COUNT(*) n FROM matches WHERE tournament_id=? AND status='live'",
            "Reviews":"SELECT COUNT(*) n FROM scoreboard_submissions s JOIN matches m ON m.id=s.match_id WHERE m.tournament_id=? AND s.status='pending'",
            "Disputes":"SELECT COUNT(*) n FROM match_disputes WHERE tournament_id=? AND status='open'",
            "Open Spots":"SELECT COUNT(*) n FROM roster_openings WHERE tournament_id=? AND status='open'",
        }
        for label, sql in queries.items(): counts[label]=(await self.bot.db.fetchone(sql,(tournament_id,)))["n"]
        embed=card(event["name"],f"### {event['status'].upper()}\nA single view of event readiness and active work.")
        embed.add_field(name="👥 Field",value=f"**{counts['Teams']}** teams • **{counts['Players']}** starters")
        embed.add_field(name="⚡ Live",value=f"**{counts['Live']}** matches")
        embed.add_field(name="🧾 Action Queue",value=f"**{counts['Reviews']}** reviews • **{counts['Disputes']}** disputes • **{counts['Open Spots']}** openings",inline=False)
        await interaction.response.send_message(embed=embed)

    @event_state.command(name="set", description="Safely correct or advance an event lifecycle state.")
    async def set_state(self, interaction: discord.Interaction, tournament_id: int, state: str, reason: str):
        if not await require_commissioner(interaction): return
        state=state.casefold().strip()
        if state not in STATES:
            await interaction.response.send_message("Allowed: "+", ".join(STATES),ephemeral=True); return
        event=await self.bot.db.fetchone("SELECT status FROM tournaments WHERE id=? AND guild_id=?",(tournament_id,interaction.guild_id))
        if not event:
            await interaction.response.send_message("Event not found.",ephemeral=True); return
        await self.bot.db.execute("UPDATE tournaments SET status=? WHERE id=?",(state,tournament_id))
        await self.bot.db.execute("INSERT INTO event_state_history(tournament_id,old_state,new_state,changed_by,reason,created_at) VALUES(?,?,?,?,?,?)",
                                  (tournament_id,event["status"],state,interaction.user.id,reason[:500],utc_now()))
        await self.bot.db.audit(interaction.guild_id,interaction.user.id,"event.state",f"event={tournament_id}; {event['status']}->{state}; {reason[:200]}")
        await interaction.response.send_message(embed=card("Event State Updated",f"`{event['status']}` → **{state.upper()}**\n{reason}"),ephemeral=True)

    @event_state.command(name="history", description="Show the audited event-state timeline.")
    async def state_history(self, interaction: discord.Interaction, tournament_id: int):
        rows=await self.bot.db.fetchall("SELECT * FROM event_state_history WHERE tournament_id=? ORDER BY id DESC LIMIT 20",(tournament_id,))
        text="\n".join(f"`{r['old_state'] or 'none'} → {r['new_state']}` • <@{r['changed_by']}> • {r['reason']}" for r in rows) or "No manual transitions."
        await interaction.response.send_message(embed=card("Lifecycle History",text[:4000]),ephemeral=True)

    @dispute.command(name="open", description="Open a formal dispute for a match.")
    async def open_dispute(self, interaction: discord.Interaction, match_id: int, category: str, details: str):
        if not await require_match_participant(interaction,match_id): return
        match=await self.bot.db.fetchone("SELECT m.tournament_id,t.guild_id FROM matches m JOIN tournaments t ON t.id=m.tournament_id WHERE m.id=?",(match_id,))
        dispute_id=await self.bot.db.execute("INSERT INTO match_disputes(guild_id,tournament_id,match_id,opened_by,category,details,created_at) VALUES(?,?,?,?,?,?,?)",
                                             (interaction.guild_id,match["tournament_id"],match_id,interaction.user.id,category[:50],details[:1000],utc_now()))
        await interaction.response.send_message(embed=card("Dispute Opened",f"Case **#{dispute_id}** • Match **{match_id}**\nStaff will review the evidence."),ephemeral=True)

    @dispute.command(name="list", description="List unresolved disputes for an event.")
    async def list_disputes(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction): return
        rows=await self.bot.db.fetchall("SELECT * FROM match_disputes WHERE tournament_id=? AND status='open' ORDER BY id",(tournament_id,))
        text="\n".join(f"**#{r['id']}** Match {r['match_id']} • {r['category']} • <@{r['opened_by']}>\n{r['details']}" for r in rows) or "No open disputes."
        await interaction.response.send_message(embed=card("Dispute Queue",text[:4000]),ephemeral=True)

    @dispute.command(name="resolve", description="Resolve a dispute with a permanent audit record.")
    async def resolve_dispute(self, interaction: discord.Interaction, dispute_id: int, resolution: str):
        if not await require_staff(interaction): return
        await self.bot.db.execute("UPDATE match_disputes SET status='resolved',resolved_by=?,resolution=?,resolved_at=? WHERE id=? AND guild_id=? AND status='open'",
                                  (interaction.user.id,resolution[:1000],utc_now(),dispute_id,interaction.guild_id))
        await self.bot.db.audit(interaction.guild_id,interaction.user.id,"dispute.resolve",f"case={dispute_id}; {resolution[:200]}")
        await interaction.response.send_message(embed=card("Dispute Resolved",f"Case **#{dispute_id}**\n{resolution}"),ephemeral=True)

    @room.command(name="create", description="Create private text and voice rooms for both match teams.")
    async def create_room(self, interaction: discord.Interaction, match_id: int):
        if not await require_staff(interaction): return
        match=await self.bot.db.fetchone("""SELECT m.*,a.name a_name,b.name b_name FROM matches m JOIN teams a ON a.id=m.team1_id JOIN teams b ON b.id=m.team2_id WHERE m.id=?""",(match_id,))
        existing=await self.bot.db.fetchone("SELECT 1 FROM match_rooms WHERE match_id=? AND status='open'",(match_id,))
        if not match or existing:
            await interaction.response.send_message("Match missing or room already open.",ephemeral=True); return
        members=await self.bot.db.fetchall("SELECT user_id FROM roster_members WHERE team_id IN (?,?) AND user_id IS NOT NULL",(match["team1_id"],match["team2_id"]))
        overwrites={interaction.guild.default_role:discord.PermissionOverwrite(view_channel=False)}
        if interaction.guild.me: overwrites[interaction.guild.me]=discord.PermissionOverwrite(view_channel=True,manage_channels=True)
        for row in members:
            member=interaction.guild.get_member(row["user_id"])
            if member: overwrites[member]=discord.PermissionOverwrite(view_channel=True,send_messages=True,connect=True)
        category=await interaction.guild.create_category(f"Match {match_id} • {match['a_name']} vs {match['b_name']}",overwrites=overwrites,reason="Globo match room")
        text=await category.create_text_channel("match-center"); voice=await category.create_voice_channel("match-voice")
        await text.send(embed=card(f"Match {match_id}",f"**{match['a_name']}** vs **{match['b_name']}**\nBest of **{match['best_of']}** • Submit evidence with `/live submit-scoreboard`."))
        await self.bot.db.execute("INSERT INTO match_rooms(match_id,guild_id,category_id,text_channel_id,voice_channel_id,created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                                  (match_id,interaction.guild_id,category.id,text.id,voice.id,interaction.user.id,utc_now()))
        await interaction.response.send_message(f"Created {text.mention}.",ephemeral=True)

    @room.command(name="close", description="Archive a completed match room.")
    async def close_room(self, interaction: discord.Interaction, match_id: int):
        if not await require_staff(interaction): return
        row=await self.bot.db.fetchone("SELECT * FROM match_rooms WHERE match_id=? AND status='open'",(match_id,))
        if not row:
            await interaction.response.send_message("Open room not found.",ephemeral=True); return
        for key in ("text_channel_id","voice_channel_id","category_id"):
            channel=interaction.guild.get_channel(row[key]) if row[key] else None
            if channel:
                try: await channel.delete(reason="Globo match room closed")
                except discord.HTTPException: pass
        await self.bot.db.execute("UPDATE match_rooms SET status='closed',closed_at=? WHERE match_id=?",(utc_now(),match_id))
        await interaction.response.send_message("Match room closed and recorded.",ephemeral=True)

    @correction.command(name="apply", description="Correct an approved match score without erasing history.")
    async def apply_correction(self, interaction: discord.Interaction, match_id: int, team1_score: int, team2_score: int, reason: str):
        if not await require_commissioner(interaction): return
        match=await self.bot.db.fetchone("SELECT * FROM matches WHERE id=?",(match_id,))
        if not match:
            await interaction.response.send_message("Match not found.",ephemeral=True); return
        before=json.dumps({"team1_score":match["team1_score"],"team2_score":match["team2_score"],"status":match["status"]})
        after=json.dumps({"team1_score":team1_score,"team2_score":team2_score,"status":"completed"})
        await self.bot.db.execute("INSERT INTO match_corrections(match_id,actor_id,before_data,after_data,reason,created_at) VALUES(?,?,?,?,?,?)",
                                  (match_id,interaction.user.id,before,after,reason[:1000],utc_now()))
        await self.bot.db.execute("UPDATE matches SET team1_score=?,team2_score=?,status='completed',approved_by=? WHERE id=?",(team1_score,team2_score,interaction.user.id,match_id))
        await interaction.response.send_message(embed=card("Correction Recorded",f"Match **{match_id}** → **{team1_score}–{team2_score}**\n{reason}"),ephemeral=True)

    @correction.command(name="history", description="Show permanent score-correction history.")
    async def correction_history(self, interaction: discord.Interaction, match_id: int):
        rows=await self.bot.db.fetchall("SELECT * FROM match_corrections WHERE match_id=? ORDER BY id DESC",(match_id,))
        text="\n".join(f"<@{r['actor_id']}> • {r['before_data']} → {r['after_data']}\n{r['reason']}" for r in rows) or "No corrections."
        await interaction.response.send_message(embed=card("Correction History",text[:4000]),ephemeral=True)

    @operations.command(name="recover", description="Refresh persistent panels after a restart or deleted message.")
    async def recover(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction): return
        await interaction.response.defer(ephemeral=True,thinking=True)
        results=[]
        checkin=self.bot.get_cog("CheckinCog")
        if checkin:
            try: await checkin.refresh_panel(interaction.guild,tournament_id); results.append("✅ check-in")
            except Exception: results.append("⚠️ check-in")
        live=self.bot.get_cog("LiveCenterCog")
        if live:
            try: await live._refresh(tournament_id); results.append("✅ live center")
            except Exception: results.append("⚠️ live center")
        await interaction.followup.send(embed=card("Recovery Complete"," • ".join(results) or "No panels found."),ephemeral=True)

    @operations.command(name="preflight", description="Run an aesthetic event-readiness inspection.")
    async def preflight(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_staff(interaction): return
        checks=[]
        event=await self.bot.db.fetchone("SELECT * FROM tournaments WHERE id=?",(tournament_id,))
        checks.append((bool(event),"Event exists"))
        teams=(await self.bot.db.fetchone("SELECT COUNT(*) n FROM teams WHERE tournament_id=?",(tournament_id,)))["n"]
        checks.append((teams>=2,f"Teams: {teams}"))
        roster=(await self.bot.db.fetchone("SELECT COUNT(*) n FROM roster_members WHERE tournament_id=? AND user_id IS NOT NULL",(tournament_id,)))["n"]
        checks.append((roster>0,f"Linked players: {roster}"))
        checks.append((bool(await self.bot.db.get_setting(interaction.guild_id,"player_role_id")) or any(r.name=="🟢 Verified Player" for r in interaction.guild.roles),"Verified Player role"))
        checks.append((bool(__import__('config').settings.openai_api_key),"Screenshot-stat API"))
        text="\n".join(("✅" if ok else "❌")+" "+label for ok,label in checks)
        await interaction.response.send_message(embed=card("Production Preflight",text),ephemeral=True)

    @operations.command(name="rehearse", description="Run a non-destructive workflow rehearsal report.")
    async def rehearse(self, interaction: discord.Interaction, tournament_id: int):
        if not await require_commissioner(interaction): return
        steps=["Registration and withdrawal","Persistent check-in","Public verified replacement","Schedule and live center","Screenshot score approval","Screenshot player-stat batch","Dispute and correction ledger","Standings and Top 25","Restart recovery and backup"]
        await interaction.response.send_message(embed=card("Private Rehearsal Checklist","\n".join(f"☐ {x}" for x in steps)),ephemeral=True)


async def setup(bot: commands.Bot): await bot.add_cog(OperationsCog(bot))
