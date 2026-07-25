from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from datetime import timedelta
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff, serialized
from database import utc_now
from server_architecture import channel_id


RULES_CHANNEL_ID = 0
STAFF_ALERT_CHANNEL_ID = channel_id("staff_feed")
WATCH_COOLDOWN_SECONDS = 600
HOSTILITY_PATTERNS = (
    r"\bshut\s*up\b",
    r"\byou(?:'re|re|\s+are)\s+(?:trash|garbage|awful|stupid)\b",
    r"\b(?:idiot|moron|loser)\b",
    r"\b(?:rage\s*quit|throw(?:ing)?\s+the\s+game)\b",
)


class ConflictAcknowledgementView(discord.ui.View):
    def __init__(self, cog: "ModerationCog", case_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.case_id = case_id
        button = discord.ui.Button(
            label="I Understand — End the Conflict",
            emoji="🤝",
            style=discord.ButtonStyle.success,
            custom_id=f"globo:toxicity:acknowledge:{case_id}",
        )
        button.callback = self.acknowledge
        self.add_item(button)

    async def acknowledge(self, interaction: discord.Interaction) -> None:
        await self.cog.acknowledge_case(interaction, self.case_id)


class ModerationCog(commands.Cog):
    moderation = app_commands.Group(
        name="moderation",
        description="Staff conflict de-escalation and rule enforcement.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._case_lock = asyncio.Lock()
        self._watched_channels: set[tuple[int, int]] = set()
        self._recent_messages: dict[int, deque] = defaultdict(
            lambda: deque(maxlen=20)
        )
        self._last_intervention: dict[int, float] = {}

    async def cog_load(self) -> None:
        watched = await self.bot.db.fetchall(
            "SELECT guild_id,channel_id FROM moderation_watch_channels "
            "WHERE enabled=1"
        )
        self._watched_channels = {
            (row["guild_id"], row["channel_id"]) for row in watched
        }
        cases = await self.bot.db.fetchall(
            "SELECT id,message_id FROM toxicity_cases "
            "WHERE status='open' AND message_id IS NOT NULL"
        )
        for case in cases:
            self.bot.add_view(
                ConflictAcknowledgementView(self, case["id"]),
                message_id=case["message_id"],
            )

    @staticmethod
    def escalation_score(message: discord.Message, recent: deque) -> tuple[int, list[str]]:
        content = message.content.strip()
        lowered = content.casefold()
        score = 0
        signals: list[str] = []
        if any(re.search(pattern, lowered) for pattern in HOSTILITY_PATTERNS):
            score += 3
            signals.append("hostile language")
        letters = [character for character in content if character.isalpha()]
        if (
            len(letters) >= 12
            and sum(character.isupper() for character in letters) / len(letters)
            >= 0.75
        ):
            score += 1
            signals.append("excessive capitalization")
        if re.search(r"[!?]{4,}", content):
            score += 1
            signals.append("aggressive punctuation")
        now = time.monotonic()
        author_burst = [
            item for item in recent
            if item[0] >= now - 15 and item[1] == message.author.id
        ]
        if len(author_burst) >= 4:
            score += 2
            signals.append("rapid message burst")
        if message.mentions and score:
            score += 1
            signals.append("directed at another member")
        return score, signals

    async def post_watch_intervention(
        self,
        message: discord.Message,
        signals: list[str],
    ) -> None:
        incident_id = await self.bot.db.execute(
            """INSERT INTO moderation_incidents(
               guild_id,channel_id,trigger_user_id,message_id,reason,created_at)
               VALUES(?,?,?,?,?,?)""",
            (
                message.guild.id,
                message.channel.id,
                message.author.id,
                message.id,
                ", ".join(signals),
                utc_now(),
            ),
        )
        public = discord.Embed(
            title="🕊️ Globo Sports — Pause and Reset",
            description=(
                "This conversation appears to be escalating.\n\n"
                "• Stop replying for a moment.\n"
                "• Keep public channels respectful and organized.\n"
                "• Handle personal disagreements privately.\n"
                "• Contact staff instead of continuing the argument.\n\n"
                "**No formal warning has been issued automatically.**"
            ),
            color=discord.Color.orange(),
        )
        public.add_field(
            name="📜 Rules Reminder",
            value=(
                "**Rule 1:** Respect the Community\n"
                "**Rule 2:** Handle Beef Privately\n"
                "**Rule 4:** Keep Channels Organized"
            ),
            inline=False,
        )
        public.set_footer(
            text=f"Globo Sports F.C. • Automated de-escalation #{incident_id}"
        )
        try:
            await message.channel.send(
                embed=public,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        staff_channel = self.bot.get_channel(STAFF_ALERT_CHANNEL_ID)
        if staff_channel:
            staff = discord.Embed(
                title="🛡️ Clubhouse Watch — Staff Review",
                description=(
                    f"**Channel:** {message.channel.mention}\n"
                    f"**Member:** {message.author.mention}\n"
                    f"**Signals:** {', '.join(signals)}\n"
                    f"**New triggering message:** [Open message]({message.jump_url})\n\n"
                    "Review the surrounding conversation. If a formal action is "
                    "needed, use `/moderation toxicity-warning`."
                ),
                color=discord.Color.orange(),
            )
            staff.set_footer(
                text=f"Incident #{incident_id} • The watcher never punishes automatically"
            )
            try:
                await staff_channel.send(
                    embed=staff,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        await self.bot.db.audit(
            message.guild.id,
            self.bot.user.id if self.bot.user else 0,
            "moderation.watch_intervention",
            (
                f"incident={incident_id}; channel={message.channel.id}; "
                f"user={message.author.id}; signals={','.join(signals)}"
            ),
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if (
            not message.guild
            or message.author.bot
            or not message.content
            or (message.guild.id, message.channel.id)
            not in self._watched_channels
        ):
            return
        recent = self._recent_messages[message.channel.id]
        score, signals = self.escalation_score(message, recent)
        recent.append((time.monotonic(), message.author.id, message.id))
        if score < 3:
            return
        now = time.monotonic()
        if (
            now - self._last_intervention.get(message.channel.id, 0)
            < WATCH_COOLDOWN_SECONDS
        ):
            return
        self._last_intervention[message.channel.id] = now
        await self.post_watch_intervention(message, signals)

    @moderation.command(
        name="watch-channel",
        description="Enable or disable safe conflict monitoring in one channel.",
    )
    async def watch_channel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel,
        enabled: bool = True,
    ) -> None:
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """INSERT INTO moderation_watch_channels(
               guild_id,channel_id,enabled,configured_by,updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(guild_id,channel_id) DO UPDATE SET
               enabled=excluded.enabled,configured_by=excluded.configured_by,
               updated_at=excluded.updated_at""",
            (
                interaction.guild_id,
                channel.id,
                int(enabled),
                interaction.user.id,
                utc_now(),
            ),
        )
        key = (interaction.guild_id, channel.id)
        if enabled:
            self._watched_channels.add(key)
        else:
            self._watched_channels.discard(key)
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "moderation.watch_channel",
            f"channel={channel.id}; enabled={enabled}",
        )
        await interaction.response.send_message(
            (
                f"🛡️ Conflict monitoring is now **{'ON' if enabled else 'OFF'}** "
                f"in {channel.mention}.\n"
                "Only new messages are evaluated. Message history is never scanned. "
                "The watcher may de-escalate and alert staff, but it cannot punish."
            ),
            ephemeral=True,
        )

    @moderation.command(
        name="watch-status",
        description="Show channels monitored for conflict and spam.",
    )
    async def watch_status(self, interaction: discord.Interaction) -> None:
        if not await require_staff(interaction):
            return
        rows = await self.bot.db.fetchall(
            """SELECT channel_id FROM moderation_watch_channels
               WHERE guild_id=? AND enabled=1 ORDER BY channel_id""",
            (interaction.guild_id,),
        )
        await interaction.response.send_message(
            embed=discord.Embed(
                title="🛡️ Globo Sports — Clubhouse Watch",
                description=(
                    "\n".join(f"✅ <#{row['channel_id']}>" for row in rows)
                    or "No channels are currently monitored."
                ),
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    async def strike_count(self, guild_id: int, user_id: int) -> int:
        row = await self.bot.db.fetchone(
            """SELECT COUNT(*) total FROM toxicity_cases
               WHERE guild_id=? AND status!='voided'
               AND (primary_user_id=? OR secondary_user_id=?)""",
            (guild_id, user_id, user_id),
        )
        return row["total"]

    async def acknowledge_case(
        self, interaction: discord.Interaction, case_id: int
    ) -> None:
        case = await self.bot.db.fetchone(
            "SELECT * FROM toxicity_cases WHERE id=? AND guild_id=?",
            (case_id, interaction.guild_id),
        )
        if not case or case["status"] != "open":
            await interaction.response.send_message(
                "This conflict case is already closed.", ephemeral=True
            )
            return
        if interaction.user.id == case["primary_user_id"]:
            column = "primary_acknowledged_at"
        elif interaction.user.id == case["secondary_user_id"]:
            column = "secondary_acknowledged_at"
        else:
            await interaction.response.send_message(
                "Only the warned player(s) can acknowledge this case.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            f"UPDATE toxicity_cases SET {column}=? WHERE id=?",
            (utc_now(), case_id),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "moderation.toxicity_acknowledged",
            f"case={case_id}",
        )
        await interaction.response.send_message(
            "🤝 Acknowledged. Stop the public argument, move on from the "
            "conflict, and contact staff privately if help is still needed.",
            ephemeral=True,
        )

    async def apply_rule_consequence(
        self,
        member: discord.Member,
        strike: int,
        case_id: int,
    ) -> tuple[str, bool]:
        if strike < 2:
            return "⚠️ Formal warning", True
        try:
            await member.timeout(
                timedelta(hours=12),
                reason=f"Globo Sports Rule 2 — toxicity case #{case_id}",
            )
            return "⏳ 12-hour timeout applied", True
        except discord.Forbidden:
            return "❌ 12-hour timeout failed — check role hierarchy", False
        except discord.HTTPException:
            return "❌ 12-hour timeout failed — Discord error", False

    @moderation.command(
        name="toxicity-warning",
        description="Publicly stop a conflict and apply the Rule 2 strike system.",
    )
    @app_commands.describe(
        member="Player receiving the warning",
        reason="Brief factual reason; do not include private information",
        other_member="Optional second player involved in the public conflict",
    )
    @serialized("_case_lock")
    async def toxicity_warning(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str,
        other_member: discord.Member | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        if not interaction.guild or not interaction.channel:
            await interaction.response.send_message(
                "Use this command inside the Globo server.", ephemeral=True
            )
            return
        if member.bot or (other_member and other_member.bot):
            await interaction.response.send_message(
                "This command is for player conflicts, not bots.", ephemeral=True
            )
            return
        if other_member and other_member.id == member.id:
            await interaction.response.send_message(
                "Choose two different players.", ephemeral=True
            )
            return
        reason = reason.strip()
        if len(reason) < 3 or len(reason) > 500:
            await interaction.response.send_message(
                "Reason must contain 3–500 characters.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        primary_strike = await self.strike_count(
            interaction.guild_id, member.id
        ) + 1
        secondary_strike = (
            await self.strike_count(interaction.guild_id, other_member.id) + 1
            if other_member
            else None
        )
        case_id = await self.bot.db.execute(
            """INSERT INTO toxicity_cases(
               guild_id,channel_id,issued_by,primary_user_id,secondary_user_id,
               reason,primary_strike,secondary_strike,status,created_at)
               VALUES(?,?,?,?,?,?,?,?,'open',?)""",
            (
                interaction.guild_id,
                interaction.channel.id,
                interaction.user.id,
                member.id,
                other_member.id if other_member else None,
                reason,
                primary_strike,
                secondary_strike,
                utc_now(),
            ),
        )

        primary_result, primary_ok = await self.apply_rule_consequence(
            member, primary_strike, case_id
        )
        secondary_result = None
        secondary_ok = True
        if other_member and secondary_strike is not None:
            secondary_result, secondary_ok = await self.apply_rule_consequence(
                other_member, secondary_strike, case_id
            )

        mentions = member.mention
        if other_member:
            mentions += f" and {other_member.mention}"
        embed = discord.Embed(
            title="🌎 Globo Sports — Conflict De-escalation",
            description=(
                f"{mentions}\n\n"
                "**Stop the public conflict now.** Do not continue the argument, "
                "trade insults, or involve other members. Step away from the "
                "conversation and contact staff privately if assistance is needed."
            ),
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="📜 Rules Being Enforced",
            value=(
                "**Rule 1 — Respect the Community**\n"
                "Competitive energy is welcome; disrespect is not.\n\n"
                "**Rule 2 — Handle Beef Privately**\n"
                "Personal arguments must not continue in public channels.\n\n"
                "**Rule 3 — No Toxic Gameplay**\n"
                "No rage quitting, throwing, or intentionally ruining matches.\n\n"
                "**Rule 4 — Keep Channels Organized**\n"
                "Avoid spam and unnecessary disruption."
            ),
            inline=False,
        )
        consequences = (
            f"{member.mention} — Strike **{primary_strike}** · {primary_result}"
        )
        if other_member and secondary_result:
            consequences += (
                f"\n{other_member.mention} — Strike **{secondary_strike}** · "
                f"{secondary_result}"
            )
        embed.add_field(
            name="⚖️ Action",
            value=consequences,
            inline=False,
        )
        embed.add_field(
            name="🤝 What Happens Next",
            value=(
                "1. Stop replying publicly.\n"
                "2. Press **I Understand** below.\n"
                "3. Cool down and return to soccer respectfully.\n"
                "4. Message staff privately if the issue is unresolved."
            ),
            inline=False,
        )
        embed.add_field(name="Staff Reason", value=reason, inline=False)
        embed.set_footer(
            text=f"Globo Sports F.C. • Case #{case_id} • Respect. Compete. Improve."
        )
        view = ConflictAcknowledgementView(self, case_id)
        message = await interaction.channel.send(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions(
                users=True, roles=False, everyone=False
            ),
        )
        self.bot.add_view(view, message_id=message.id)
        await self.bot.db.execute(
            "UPDATE toxicity_cases SET message_id=? WHERE id=?",
            (message.id, case_id),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "moderation.toxicity_warning",
            (
                f"case={case_id}; primary={member.id}; strike={primary_strike}; "
                f"secondary={other_member.id if other_member else 'none'}; "
                f"timeout_success={primary_ok and secondary_ok}"
            ),
        )
        await interaction.followup.send(
            f"✅ Conflict case **#{case_id}** posted: {message.jump_url}",
            ephemeral=True,
        )

    @moderation.command(
        name="toxicity-history",
        description="Review a player's recorded toxicity warnings.",
    )
    async def toxicity_history(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        if not await require_staff(interaction):
            return
        cases = await self.bot.db.fetchall(
            """SELECT * FROM toxicity_cases
               WHERE guild_id=? AND status!='voided'
               AND (primary_user_id=? OR secondary_user_id=?)
               ORDER BY id DESC LIMIT 10""",
            (interaction.guild_id, member.id, member.id),
        )
        lines = [
            (
                f"`#{case['id']}` • **{case['status'].upper()}** • "
                f"{case['created_at'][:16].replace('T', ' ')}\n"
                f"{case['reason'][:180]}"
            )
            for case in cases
        ]
        await interaction.response.send_message(
            embed=discord.Embed(
                title=f"🛡️ Moderation History — {member.display_name}",
                description="\n\n".join(lines) or "No recorded warnings.",
                color=discord.Color.blurple(),
            ),
            ephemeral=True,
        )

    @moderation.command(
        name="resolve",
        description="Close a conflict case after the situation has calmed down.",
    )
    async def resolve(
        self,
        interaction: discord.Interaction,
        case_id: int,
        note: app_commands.Range[str, 3, 500],
    ) -> None:
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            """UPDATE toxicity_cases SET status='resolved',resolution_note=?,
               resolved_by=?,resolved_at=?
               WHERE id=? AND guild_id=? AND status='open'""",
            (
                note,
                interaction.user.id,
                utc_now(),
                case_id,
                interaction.guild_id,
            ),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "moderation.toxicity_resolved",
            f"case={case_id}; note={note[:200]}",
        )
        await interaction.response.send_message(
            f"✅ Conflict case **#{case_id}** resolved.", ephemeral=True
        )

    @moderation.command(
        name="void",
        description="Void an incorrect warning and optionally remove its timeout.",
    )
    async def void_case(
        self,
        interaction: discord.Interaction,
        case_id: int,
        reason: app_commands.Range[str, 3, 500],
        remove_timeout: bool = True,
    ) -> None:
        if not await require_staff(interaction):
            return
        case = await self.bot.db.fetchone(
            "SELECT * FROM toxicity_cases WHERE id=? AND guild_id=?",
            (case_id, interaction.guild_id),
        )
        if not case or case["status"] == "voided":
            await interaction.response.send_message(
                "That case does not exist or is already voided.", ephemeral=True
            )
            return
        if remove_timeout and interaction.guild:
            for user_id in (
                case["primary_user_id"],
                case["secondary_user_id"],
            ):
                if not user_id:
                    continue
                target = interaction.guild.get_member(user_id)
                if target:
                    try:
                        await target.timeout(
                            None, reason=f"Voided toxicity case #{case_id}"
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        pass
        await self.bot.db.execute(
            """UPDATE toxicity_cases SET status='voided',resolution_note=?,
               resolved_by=?,resolved_at=? WHERE id=?""",
            (reason, interaction.user.id, utc_now(), case_id),
        )
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "moderation.toxicity_voided",
            f"case={case_id}; timeout_removed={remove_timeout}; {reason[:180]}",
        )
        await interaction.response.send_message(
            f"🗑️ Case **#{case_id}** voided. It no longer counts as a strike.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(ModerationCog(bot))
