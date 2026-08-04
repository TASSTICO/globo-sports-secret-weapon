from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from server_architecture import channel_url


PLAYER_CARD_STUDIO = "player_card_studio"
PLAYER_CARD_GALLERY = "player_cards"
EVENT_CALENDAR = "event_calendar"
LIVE_CENTER = "live_match_center"
MATCH_RESULTS = "submit_results"
OFFICIAL_TOP25 = "rankings"
CHALLENGE_CENTER = "challenge_center"
COMPETITION_RULES = "competition_rules"
ANNOUNCEMENTS = "announcements"
GROUP_UP = "group_up"
CLUBHOUSE = "clubhouse"
PLAYSTYLE_GUIDE = "playstyle_guide"
STRENGTH_GUIDE = "strength_guide"
TOURNAMENT_PERFORMANCE = "tournament_performance"
RANKINGS_LIBRARY = "rankings_library"


class ClubHubView(discord.ui.View):
    """Persistent front door for player-facing Globo Sports workflows."""

    def __init__(self, cog: "ClubHubCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="My Player",
        emoji="🪪",
        style=discord.ButtonStyle.primary,
        custom_id="globo:club-hub:player",
        row=0,
    )
    async def my_player(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        profile = await self.cog.bot.db.fetchone(
            "SELECT * FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, interaction.user.id),
        )
        latest = await self.cog.bot.db.fetchone(
            """SELECT rank_number FROM placement_rankings
               WHERE user_id=? AND rank_number IS NOT NULL
               ORDER BY generated_at DESC,tournament_id DESC LIMIT 1""",
            (interaction.user.id,),
        )
        onboarding = self.cog.bot.get_cog("PlayerCardOnboardingCog")
        eligibility = (
            await onboarding.competition_eligibility(interaction.user)
            if onboarding and isinstance(interaction.user, discord.Member)
            else None
        )
        card = "✅ Published" if profile and profile["card_message_url"] else "⚠️ Not published"
        identity = (
            "✅ Competition ready"
            if eligibility and eligibility["eligible"]
            else "⚠️ Action required"
        )
        rank = f"🏆 Rank #{latest['rank_number']}" if latest else "⚪ Unranked"
        embed = discord.Embed(
            title="🪪 MY GLOBO PLAYER",
            description=(
                f"**Player Card:** {card}\n"
                f"**Eligibility:** {identity}\n"
                f"**Current standing:** {rank}\n\n"
                "Use the buttons below to open your career, trophy cabinet, "
                "Player Card Studio, or published card gallery."
            ),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=PlayerActionView(self.cog),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Events",
        emoji="🏟️",
        style=discord.ButtonStyle.success,
        custom_id="globo:club-hub:events",
        row=0,
    )
    async def events(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        event = await self.cog.bot.db.fetchone(
            """SELECT * FROM tournaments WHERE guild_id=?
               AND status NOT IN ('completed','archived','cancelled')
               ORDER BY CASE status
                   WHEN 'live' THEN 0
                   WHEN 'checkin' THEN 1
                   WHEN 'registration' THEN 2
                   WHEN 'scheduled' THEN 3
                   ELSE 4 END, id DESC LIMIT 1""",
            (interaction.guild_id,),
        )
        if event:
            roster = await self.cog.bot.db.fetchone(
                """SELECT r.*,t.name team_name,t.emoji team_emoji
                   FROM roster_members r JOIN teams t ON t.id=r.team_id
                   WHERE r.tournament_id=? AND r.user_id=? LIMIT 1""",
                (event["id"], interaction.user.id),
            )
            assignment = (
                f"{roster['team_emoji']} {roster['team_name']}"
                if roster
                else "Not assigned"
            )
            summary = (
                f"**Active event:** {event['name']}\n"
                f"**Status:** {event['status'].upper()}\n"
                f"**Your team:** {assignment}\n\n"
            )
        else:
            summary = "**Active event:** No tournament is currently configured.\n\n"
        embed = discord.Embed(
            title="🏟️ EVENTS & MATCHES",
            description=(
                summary
                + "Use the buttons below to see your roster, open the schedule, "
                + "follow live matches, or submit screenshot evidence.\n\n"
                + "📸 Tournament screenshots are uploaded directly in Match Results."
            ),
            color=discord.Color.green(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=EventActionView(
                self.cog,
                can_submit=bool(
                    event
                    and roster
                    and event["status"] in {
                        "live", "reported", "review", "evidence_review",
                    }
                ),
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Top 25",
        emoji="🏆",
        style=discord.ButtonStyle.primary,
        custom_id="globo:club-hub:top25",
        row=0,
    )
    async def top25(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        rank = await self.cog.bot.db.fetchone(
            """SELECT rank_number FROM placement_rankings
               WHERE user_id=? AND rank_number IS NOT NULL
               ORDER BY generated_at DESC,tournament_id DESC LIMIT 1""",
            (interaction.user.id,),
        )
        rank_text = f"**Your rank:** 🏆 #{rank['rank_number']}" if rank else "**Your rank:** ⚪ Unranked"
        embed = discord.Embed(
            title="🏆 OFFICIAL TOP 25",
            description=(
                f"{rank_text}\n\n"
                "Use the buttons below to view your Challenge Ladder statistics, "
                "check the current challenge window, open the official rankings, "
                "or enter the Challenge Center."
            ),
            color=discord.Color.gold(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=Top25ActionView(self.cog),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Match Center",
        emoji="📚",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:club-hub:matches",
        row=0,
    )
    async def matches(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        embed = discord.Embed(
            title="📚 MATCH CENTER",
            description=(
                "**Live Match Center** shows current matches and approved updates.\n\n"
                "**Match Results** is where captains upload screenshot evidence. "
                "No slash command is required.\n\n"
                "Official evidence is processed once, reviewed by staff, and stored "
                "without duplicating player statistics."
            ),
            color=discord.Color.dark_blue(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=MatchLinksView(),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Start Here",
        emoji="🌎",
        style=discord.ButtonStyle.success,
        custom_id="globo:club-hub:start",
        row=1,
    )
    async def start_here(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        embed = discord.Embed(
            title="🌎 START HERE — GLOBO SPORTS",
            description=(
                "New or returning player? This is the fastest route to becoming "
                "competition-ready. Read the rules, choose your player identity, "
                "then create or view your Player Card."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="✅ Player-ready checklist",
            value=(
                "1. Read the official rules\n"
                "2. Pick exactly one Position and Ego Profile\n"
                "3. Pick exactly one Playstyle\n"
                "4. Pick exactly one Primary Strength\n"
                "5. Create your Player Card"
            ),
            inline=False,
        )
        await interaction.response.send_message(
            embed=embed,
            view=StartHereActionView(),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Community",
        emoji="⚽",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:club-hub:community",
        row=1,
    )
    async def community(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        embed = discord.Embed(
            title="⚽ COMMUNITY ROUTES",
            description=(
                "Jump into the social side of Globo Sports: find players, talk in "
                "the clubhouse, follow announcements, or check the event calendar."
            ),
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(
            embed=embed,
            view=CommunityActionView(),
            ephemeral=True,
        )

    @discord.ui.button(
        label="What Do I Do Next?",
        emoji="❓",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:club-hub:next",
        row=1,
    )
    async def next_step(
        self,
        interaction: discord.Interaction,
        _: discord.ui.Button,
    ) -> None:
        onboarding = self.cog.bot.get_cog("PlayerCardOnboardingCog")
        eligibility = (
            await onboarding.competition_eligibility(interaction.user)
            if onboarding and isinstance(interaction.user, discord.Member)
            else None
        )
        if not eligibility or not eligibility["eligible"]:
            title = "🪪 Build your Player Card"
            description = (
                "Your next step is to complete every required part of your "
                "official player identity. Open the Player Card Studio for the "
                "one missing action."
            )
            view: discord.ui.View = PlayerActionView(self.cog)
        else:
            event = await self.cog.bot.db.fetchone(
                """SELECT * FROM tournaments WHERE guild_id=?
                   AND status NOT IN ('completed','archived')
                   ORDER BY id DESC LIMIT 1""",
                (interaction.guild_id,),
            )
            if event:
                roster = await self.cog.bot.db.fetchone(
                    "SELECT id FROM roster_members WHERE tournament_id=? AND user_id=?",
                    (event["id"], interaction.user.id),
                )
                title = "🏟️ Follow the active event"
                description = (
                    f"**{event['name']}** is currently **{event['status']}**.\n"
                    + (
                        "You are rostered. Open Events to check your team, schedule, "
                        "check-in and live match information."
                        if roster
                        else "Open the Event Calendar for registration and event updates."
                    )
                )
                view = EventActionView(self.cog)
            else:
                title = "✅ You are ready"
                description = (
                    "Your Player Card is complete and no event action is currently "
                    "required. Follow the Event Calendar or explore the Top 25."
                )
                view = Top25ActionView(self.cog)
        await interaction.response.send_message(
            embed=discord.Embed(
                title=title,
                description=description,
                color=discord.Color.gold(),
            ),
            view=view,
            ephemeral=True,
        )


class StartHereActionView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=120)
        self.add_item(discord.ui.Button(
            label="Official Rules",
            emoji="📘",
            url=channel_url(COMPETITION_RULES),
        ))
        self.add_item(discord.ui.Button(
            label="Player Card Studio",
            emoji="✨",
            url=channel_url(PLAYER_CARD_STUDIO),
        ))
        self.add_item(discord.ui.Button(
            label="Playstyle Guide",
            emoji="⚽",
            url=channel_url(PLAYSTYLE_GUIDE),
        ))
        self.add_item(discord.ui.Button(
            label="Primary Strength",
            emoji="💪",
            url=channel_url(STRENGTH_GUIDE),
        ))
        self.add_item(discord.ui.Button(
            label="Announcements",
            emoji="📢",
            url=channel_url(ANNOUNCEMENTS),
        ))


class CommunityActionView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=120)
        self.add_item(discord.ui.Button(
            label="Group Up",
            emoji="📣",
            url=channel_url(GROUP_UP),
        ))
        self.add_item(discord.ui.Button(
            label="Clubhouse",
            emoji="💬",
            url=channel_url(CLUBHOUSE),
        ))
        self.add_item(discord.ui.Button(
            label="Event Calendar",
            emoji="📅",
            url=channel_url(EVENT_CALENDAR),
        ))
        self.add_item(discord.ui.Button(
            label="Announcements",
            emoji="📢",
            url=channel_url(ANNOUNCEMENTS),
        ))
        self.add_item(discord.ui.Button(
            label="Official Rules",
            emoji="📘",
            url=channel_url(COMPETITION_RULES),
        ))


class PlayerActionView(discord.ui.View):
    def __init__(self, cog: "ClubHubCog") -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.add_item(discord.ui.Button(
            label="Player Card Studio",
            emoji="✨",
            url=channel_url(PLAYER_CARD_STUDIO),
        ))
        self.add_item(discord.ui.Button(
            label="Player Card Gallery",
            emoji="🪪",
            url=channel_url(PLAYER_CARD_GALLERY),
        ))
        self.add_item(discord.ui.Button(
            label="Playstyle Guide",
            emoji="⚽",
            url=channel_url(PLAYSTYLE_GUIDE),
        ))
        self.add_item(discord.ui.Button(
            label="Primary Strength",
            emoji="💪",
            url=channel_url(STRENGTH_GUIDE),
        ))

    @discord.ui.button(label="My Career", emoji="📊", style=discord.ButtonStyle.primary)
    async def career(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        totals = await self.cog.bot.db.fetchone(
            """SELECT COUNT(DISTINCT match_id) matches,
                      COALESCE(SUM(goals),0) goals,
                      COALESCE(SUM(assists),0) assists,
                      COALESCE(SUM(interceptions),0) interceptions,
                      COALESCE(SUM(saves),0) saves,
                      COALESCE(SUM(mvps),0) mvps,
                      COALESCE(SUM(win),0) wins
               FROM career_match_stats WHERE guild_id=? AND user_id=?""",
            (interaction.guild_id, interaction.user.id),
        )
        embed = discord.Embed(
            title=f"📊 {interaction.user.display_name} — Career",
            description="Lifetime totals from staff-approved Globo Sports matches.",
            color=discord.Color.gold(),
        )
        embed.add_field(
            name="🏟️ Record",
            value=f"{totals['matches']} matches · {totals['wins']} wins",
            inline=False,
        )
        embed.add_field(
            name="⚽ Performance",
            value=(
                f"⚽ {totals['goals']} goals · 🎯 {totals['assists']} assists\n"
                f"🛡️ {totals['interceptions']} interceptions · "
                f"🧤 {totals['saves']} saves · ⭐ {totals['mvps']} MVPs"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="My Trophies", emoji="🏅", style=discord.ButtonStyle.secondary)
    async def trophies(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        rows = await self.cog.bot.db.fetchall(
            """SELECT trophy_name FROM trophies
               WHERE guild_id=? AND user_id=? ORDER BY id DESC""",
            (interaction.guild_id, interaction.user.id),
        )
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🏅 {interaction.user.display_name} — Trophy Cabinet",
                description=(
                    "\n".join(f"• **{row['trophy_name']}**" for row in rows)
                    or "No official trophies yet."
                ),
                color=discord.Color.gold(),
            ),
            ephemeral=True,
        )


class EventActionView(discord.ui.View):
    def __init__(self, cog: "ClubHubCog", *, can_submit: bool = False) -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.add_item(discord.ui.Button(
            label="Event Calendar",
            emoji="📅",
            url=channel_url(EVENT_CALENDAR),
        ))
        self.add_item(discord.ui.Button(
            label="Live Center",
            emoji="📡",
            url=channel_url(LIVE_CENTER),
        ))
        self.add_item(discord.ui.Button(
            label="Submit Results",
            emoji="📸",
            url=channel_url(MATCH_RESULTS),
        ))
        self.add_item(discord.ui.Button(
            label="Performance Library",
            emoji="📊",
            url=channel_url(TOURNAMENT_PERFORMANCE),
        ))
        self.add_item(discord.ui.Button(
            label="Rankings Archive",
            emoji="🏆",
            url=channel_url(RANKINGS_LIBRARY),
        ))

    async def latest_event(self, guild_id: int):
        return await self.cog.bot.db.fetchone(
            """SELECT * FROM tournaments WHERE guild_id=?
               AND status NOT IN ('completed','archived','cancelled')
               ORDER BY CASE status
                   WHEN 'live' THEN 0 WHEN 'checkin' THEN 1
                   WHEN 'registration' THEN 2 WHEN 'scheduled' THEN 3
                   ELSE 4 END, id DESC LIMIT 1""",
            (guild_id,),
        )

    @discord.ui.button(label="My Team", emoji="👥", style=discord.ButtonStyle.primary)
    async def my_team(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        event = await self.latest_event(interaction.guild_id)
        if not event:
            await interaction.response.send_message(
                "No tournament is currently configured.", ephemeral=True
            )
            return
        team = await self.cog.bot.db.fetchone(
            """SELECT t.* FROM teams t JOIN roster_members r ON r.team_id=t.id
               WHERE r.tournament_id=? AND r.user_id=? LIMIT 1""",
            (event["id"], interaction.user.id),
        )
        if not team:
            await interaction.response.send_message(
                f"You are not assigned to a team in **{event['name']}**.",
                ephemeral=True,
            )
            return
        roster = await self.cog.bot.db.fetchall(
            """SELECT user_id,display_name,position,is_sub FROM roster_members
               WHERE team_id=? ORDER BY is_sub,id""",
            (team["id"],),
        )
        lines = [
            (
                f"{'🔄' if row['is_sub'] else '⚽'} "
                f"{f'<@{row['user_id']}>' if row['user_id'] else row['display_name']}"
                f" · {row['position'] or 'Position pending'}"
            )
            for row in roster
        ]
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"{team['emoji']} {team['name']} — Official Roster",
                description=(
                    f"**Captain:** "
                    f"{f'<@{team['captain_id']}>' if team['captain_id'] else 'Pending'}\n\n"
                    + "\n".join(lines)
                ),
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    @discord.ui.button(label="Schedule", emoji="🗓️", style=discord.ButtonStyle.secondary)
    async def schedule(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        event = await self.latest_event(interaction.guild_id)
        if not event:
            await interaction.response.send_message(
                "No tournament is currently configured.", ephemeral=True
            )
            return
        matches = await self.cog.bot.db.fetchall(
            """SELECT m.*,a.name team1_name,a.emoji team1_emoji,
                      b.name team2_name,b.emoji team2_emoji
               FROM matches m
               JOIN teams a ON a.id=m.team1_id JOIN teams b ON b.id=m.team2_id
               WHERE m.tournament_id=?
               ORDER BY m.round_number,m.schedule_order,m.id""",
            (event["id"],),
        )
        lines = [
            (
                f"**Round {row['round_number']}** · "
                f"{row['team1_emoji']} {row['team1_name']} "
                f"vs {row['team2_emoji']} {row['team2_name']} · "
                f"`{row['status'].upper()}`"
            )
            for row in matches
        ]
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🗓️ {event['name']} — Schedule",
                description="\n".join(lines)[:4000] or "No matches scheduled.",
                color=discord.Color.green(),
            ),
            ephemeral=True,
        )


class Top25ActionView(discord.ui.View):
    def __init__(self, cog: "ClubHubCog") -> None:
        super().__init__(timeout=120)
        self.cog = cog
        self.add_item(discord.ui.Button(
            label="Official Top 25",
            emoji="🏆",
            url=channel_url(OFFICIAL_TOP25),
        ))
        self.add_item(discord.ui.Button(
            label="Challenge Center",
            emoji="⚔️",
            url=channel_url(CHALLENGE_CENTER),
        ))
        self.add_item(discord.ui.Button(
            label="Official Rules",
            emoji="📘",
            url=channel_url(COMPETITION_RULES),
        ))
        self.add_item(discord.ui.Button(
            label="Rankings Archive",
            emoji="🏆",
            url=channel_url(RANKINGS_LIBRARY),
        ))

    @discord.ui.button(label="My Ladder Stats", emoji="📊", style=discord.ButtonStyle.primary)
    async def player_stats(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        top25 = self.cog.bot.get_cog("Top25Cog")
        if top25:
            await top25.show_player_stats(
                interaction, interaction.user, ephemeral=True
            )
            return
        await interaction.response.send_message(
            "The Top 25 system is temporarily unavailable.", ephemeral=True
        )

    @discord.ui.button(label="Challenge Window", emoji="📅", style=discord.ButtonStyle.secondary)
    async def window(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        now = datetime.now(ZoneInfo("America/New_York"))
        if 1 <= now.day <= 7:
            status = "🔥 **OPEN — Week 1 window**"
        elif 15 <= now.day <= 21:
            status = "⚔️ **OPEN — Week 3 window**"
        else:
            status = "🔒 **CLOSED**"
        await interaction.response.send_message(
            embed=discord.Embed(
                title="📅 LADDER CHALLENGE WINDOW",
                description=(
                    f"{status}\n\n"
                    "Challenges open on the **1st–7th** and **15th–21st** "
                    "of each month in Eastern Time."
                ),
                color=(
                    discord.Color.green()
                    if "OPEN" in status else discord.Color.red()
                ),
            ),
            ephemeral=True,
        )

class MatchLinksView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=120)
        self.add_item(discord.ui.Button(
            label="Live Match Center",
            emoji="📡",
            url=channel_url(LIVE_CENTER),
        ))
        self.add_item(discord.ui.Button(
            label="Match Results",
            emoji="📸",
            url=channel_url(MATCH_RESULTS),
        ))


        self.add_item(discord.ui.Button(
            label="Performance Library",
            emoji="📊",
            url=channel_url(TOURNAMENT_PERFORMANCE),
        ))
class ClubHubCog(commands.Cog):
    guide = app_commands.Group(
        name="guide",
        description="Publish and maintain the official Globo Sports Club Hub.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.bot.add_view(ClubHubView(self))

    @staticmethod
    def hub_embed() -> discord.Embed:
        embed = discord.Embed(
            title="🌎 GLOBO SPORTS — CLUB HUB",
            description=(
                "Your one-screen front desk for Globo Sports. Pick where you are "
                "trying to go and the bot will privately route you there.\n\n"
                "🌎 **START HERE** — rules, player identity, Playstyle, Strength, Player Card\n"
                "🪪 **MY PLAYER** — card, career, trophies, rank, personal record\n"
                "🏟️ **EVENTS** — calendar, check-in, teams, schedule, live match center\n"
                "🏆 **TOP 25** — rankings, ladder challenges, rules, archives\n"
                "📚 **MATCH CENTER** — live board, screenshot drop-off, performance library\n"
                "⚽ **COMMUNITY** — Group Up, Clubhouse, announcements\n\n"
                "Select a section below. Your navigation response is private."
            ),
            color=discord.Color.from_rgb(80, 45, 145),
        )
        embed.set_footer(
            text="Globo Sports • Compete • Improve • Build Your Legacy"
        )
        return embed

    async def resolve_saved_message(
        self,
        guild: discord.Guild,
    ) -> discord.Message | None:
        channel_value = await self.bot.db.get_setting(
            guild.id, "club_hub_channel_id"
        )
        message_value = await self.bot.db.get_setting(
            guild.id, "club_hub_message_id"
        )
        if not channel_value or not message_value:
            return None
        channel = guild.get_channel(int(channel_value))
        if not isinstance(channel, discord.TextChannel):
            return None
        try:
            return await channel.fetch_message(int(message_value))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    @guide.command(
        name="setup",
        description="Post or move the permanent Globo Sports Club Hub.",
    )
    async def setup_guide(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message(
                "Use this command inside the Globo Sports server.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        old_message = await self.resolve_saved_message(interaction.guild)
        view = ClubHubView(self)
        if old_message and old_message.channel.id == channel.id:
            message = old_message
            await message.edit(embed=self.hub_embed(), view=view)
        else:
            message = await channel.send(embed=self.hub_embed(), view=view)
            if old_message and old_message.author.id == self.bot.user.id:
                try:
                    await old_message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        try:
            await message.pin(reason="Official Globo Sports Club Hub")
        except (discord.Forbidden, discord.HTTPException):
            pass
        await self.bot.db.set_setting(
            interaction.guild.id, "club_hub_channel_id", str(channel.id)
        )
        await self.bot.db.set_setting(
            interaction.guild.id, "club_hub_message_id", str(message.id)
        )
        await self.bot.db.audit(
            interaction.guild.id,
            interaction.user.id,
            "guide.setup",
            f"channel={channel.id};message={message.id}",
        )
        await interaction.followup.send(
            f"✅ Club Hub is active in {channel.mention}. It is pinned and "
            "will be refreshed in place instead of duplicated.",
            ephemeral=True,
        )

    @guide.command(
        name="refresh",
        description="Refresh the saved Club Hub without creating another post.",
    )
    async def refresh_guide(
        self,
        interaction: discord.Interaction,
    ) -> None:
        if not await require_staff(interaction):
            return
        if not interaction.guild:
            return
        message = await self.resolve_saved_message(interaction.guild)
        if not message:
            await interaction.response.send_message(
                "No saved Club Hub was found. Run `/guide setup` first.",
                ephemeral=True,
            )
            return
        await message.edit(embed=self.hub_embed(), view=ClubHubView(self))
        await interaction.response.send_message(
            f"✅ Club Hub refreshed in {message.channel.mention}.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ClubHubCog(bot))
