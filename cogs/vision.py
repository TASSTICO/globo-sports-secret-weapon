from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
from checks import require_staff
from config import settings
from database import utc_now


VALID_VALUES = {
    "position": [
        "Goalkeeper",
        "Defender",
        "Midfielder",
        "Attacker",
    ],
    "playstyle": [
        "Sniper",
        "Predator",
        "Phantom",
        "Destroyer",
        "Architect",
        "Conductor",
        "Link",
        "Visionary",
        "Mirror",
        "Engine",
        "Tactician",
        "Anchor",
        "Titan",
        "Web",
        "Sovereign",
        "Ice Man",
        "Brick Wall",
    ],
    "ego": [
        "Free",
        "Restricted",
        "World",
        "Self",
    ],
    "primary_strength": [
        "Vision",
        "Finishing",
        "Pace",
        "Dribbling",
        "Passing",
        "Positioning",
        "Defending",
        "Ball Control",
        "Crossing",
        "Tackling",
        "Aerial Ability",
        "Shot Stopping",
        "Goalkeeping",
        "Communication",
        "Creating Space",
    ],
}


@dataclass
class ScanResult:
    stored: bool = False
    linked: bool = False
    pending: bool = False
    skipped: bool = False
    failed: bool = False
    detail: str = ""


def normalize(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(
        re.sub(
            r"[^a-z0-9 ]+",
            " ",
            value.lower(),
        ).split()
    )


def parse_json(text: str) -> dict[str, Any]:
    text = text.strip()

    fenced = re.search(
        r"```(?:json)?\s*(\{.*?\})\s*```",
        text,
        re.S,
    )
    if fenced:
        text = fenced.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            text = text[start:end + 1]

    return json.loads(text)


def canonical(
    category: str,
    value: str | None,
) -> str | None:
    if not value:
        return None

    target = normalize(value)
    options = {
        normalize(option): option
        for option in VALID_VALUES[category]
    }

    if target in options:
        return options[target]

    for normalized, option in options.items():
        if normalized in target or target in normalized:
            return option

    return value.strip()


class ReviewView(discord.ui.View):
    def __init__(
        self,
        cog: "VisionCog",
        scan_id: int,
    ) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.scan_id = scan_id

        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.custom_id = (
                    f"{item.custom_id}:{scan_id}"
                )

    async def interaction_check(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        return await require_staff(interaction)

    @discord.ui.button(
        label="Approve & Link",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:vision:approve",
    )
    async def approve_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.approve_scan(
            interaction,
            self.scan_id,
            use_discord_roles=False,
        )

    @discord.ui.button(
        label="Use Discord Roles",
        emoji="🎭",
        style=discord.ButtonStyle.primary,
        custom_id="globo:vision:roles",
    )
    async def roles_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.approve_scan(
            interaction,
            self.scan_id,
            use_discord_roles=True,
        )

    @discord.ui.button(
        label="Different Player",
        emoji="👤",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:vision:different",
    )
    async def different_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_message(
            (
                f"Use `/vision assign-owner scan_id:{self.scan_id}` "
                "and select the correct Discord member."
            ),
            ephemeral=True,
        )

    @discord.ui.button(
        label="Reject",
        emoji="❌",
        style=discord.ButtonStyle.danger,
        custom_id="globo:vision:reject",
    )
    async def reject_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.reject_scan(
            interaction,
            self.scan_id,
        )


class VisionCog(commands.Cog):
    vision = app_commands.Group(
        name="vision",
        description="Index and link custom player-card images.",
    )

    def __init__(
        self,
        bot: commands.Bot,
    ) -> None:
        self.bot = bot
        self.client = None
        if settings.openai_api_key:
            from openai import OpenAI
            self.client = OpenAI(api_key=settings.openai_api_key)
        self.processing: set[int] = set()
        self.reaction_cleanup_task: asyncio.Task | None = None

    async def cog_load(self) -> None:
        rows = await self.bot.db.fetchall(
            """
            SELECT id
            FROM player_card_scans
            WHERE status='pending'
            """
        )

        for row in rows:
            self.bot.add_view(
                ReviewView(self, row["id"])
            )
        self.reaction_cleanup_task = asyncio.create_task(
            self.cleanup_playercard_reactions()
        )

    def cog_unload(self) -> None:
        if self.reaction_cleanup_task:
            self.reaction_cleanup_task.cancel()

    async def cleanup_playercard_reactions(self) -> None:
        """Remove only reactions placed by this bot on player-card posts."""
        await self.bot.wait_until_ready()
        if not self.bot.user:
            return

        for guild in self.bot.guilds:
            channel_id = await self.bot.db.get_setting(
                guild.id,
                "playercards_channel_id",
            )
            if not channel_id:
                continue

            channel = guild.get_channel(int(channel_id))
            if not isinstance(channel, discord.TextChannel):
                continue

            try:
                async for message in channel.history(limit=None):
                    for reaction in message.reactions:
                        if reaction.me:
                            try:
                                await reaction.remove(self.bot.user)
                            except discord.HTTPException:
                                pass
            except (discord.Forbidden, discord.HTTPException):
                continue

    async def role_data(
        self,
        member: discord.Member,
    ) -> dict[str, list[str]]:
        player_cog = self.bot.get_cog("PlayerCog")

        if player_cog:
            return await player_cog.role_summary(member)

        return {
            "position": [],
            "playstyle": [],
            "ego": [],
            "primary_strength": [],
        }

    def image_candidates(
        self,
        message: discord.Message,
    ) -> list[str]:
        """
        Collect likely card-image sources.

        Priority:
        1. Direct Discord attachments.
        2. Discord preview/embed images.
        3. Embed thumbnails.
        4. Pasted URLs.
        """
        candidates: list[str] = []

        for attachment in message.attachments:
            is_image = (
                attachment.content_type
                and attachment.content_type.startswith(
                    "image/"
                )
            ) or attachment.filename.lower().endswith(
                (
                    ".png",
                    ".jpg",
                    ".jpeg",
                    ".webp",
                    ".gif",
                )
            )

            if is_image:
                candidates.append(attachment.url)

        for embed in message.embeds:
            if embed.image and embed.image.url:
                candidates.append(embed.image.url)

            if embed.thumbnail and embed.thumbnail.url:
                candidates.append(embed.thumbnail.url)

            if (
                embed.url
                and self.likely_image_url(embed.url)
            ):
                candidates.append(embed.url)

        for url in re.findall(
            r"https?://[^\s<>()]+",
            message.content or "",
        ):
            cleaned = url.rstrip(
                ".,!?)]}>'\""
            )
            candidates.append(cleaned)

        return list(dict.fromkeys(candidates))

    def likely_image_url(
        self,
        url: str,
    ) -> bool:
        parsed = urlparse(url)
        path = parsed.path.lower()
        host = parsed.netloc.lower()

        return (
            path.endswith(
                (
                    ".png",
                    ".jpg",
                    ".jpeg",
                    ".webp",
                    ".gif",
                )
            )
            or any(
                domain in host
                for domain in (
                    "cdn.discordapp.com",
                    "media.discordapp.net",
                    "googleusercontent.com",
                    "ggpht.com",
                    "google.com",
                    "gemini.google.com",
                )
            )
        )

    async def read_card(
        self,
        image_url: str,
    ) -> dict[str, Any]:
        if not self.client:
            raise RuntimeError(
                "OPENAI_API_KEY is missing from .env"
            )

        prompt = (
            "Read this fixed-layout Globo Sports player card. "
            "Return only one JSON object with these keys: "
            "rematch_name, position, playstyle, ego, "
            "primary_strength, rank_text, confidence. "
            "Use null when text is unreadable. "
            "confidence must be from 0 to 1. "
            "The cards use a consistent template. "
            "Archetype means playstyle. Ego Profile means ego. "
            "Ignore Player Class completely. "
            "Do not infer values that are not printed. "
            f"Valid normalized values: "
            f"{json.dumps(VALID_VALUES)}"
        )

        response = await asyncio.to_thread(
            self.client.responses.create,
            model=settings.openai_vision_model,
            input=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": prompt,
                        },
                        {
                            "type": "input_image",
                            "image_url": image_url,
                            "detail": "high",
                        },
                    ],
                }
            ],
        )

        data = parse_json(response.output_text)

        for category in (
            "position",
            "playstyle",
            "ego",
            "primary_strength",
        ):
            data[category] = canonical(
                category,
                data.get(category),
            )

        try:
            data["confidence"] = max(
                0.0,
                min(
                    1.0,
                    float(data.get("confidence", 0)),
                ),
            )
        except (TypeError, ValueError):
            data["confidence"] = 0.0

        return data

    async def resolve_owner(
        self,
        message: discord.Message,
        rematch_name: str | None,
    ) -> discord.Member | None:
        # Explicit mention is strongest.
        for mentioned in message.mentions:
            if (
                isinstance(mentioned, discord.Member)
                and not mentioned.bot
            ):
                return mentioned

        # In the current Globo workflow, each player posts
        # their own completed card.
        if (
            isinstance(message.author, discord.Member)
            and not message.author.bot
        ):
            return message.author

        if not rematch_name:
            return None

        profile = await self.bot.db.fetchone(
            """
            SELECT user_id
            FROM player_profiles
            WHERE guild_id=?
              AND lower(rematch_name)=lower(?)
            LIMIT 1
            """,
            (
                message.guild.id,
                rematch_name.strip(),
            ),
        )

        if profile:
            member = message.guild.get_member(
                profile["user_id"]
            )
            if member:
                return member

        target = normalize(rematch_name)

        exact_matches = [
            member
            for member in message.guild.members
            if (
                not member.bot
                and target
                and target
                in {
                    normalize(member.display_name),
                    normalize(member.name),
                    normalize(member.global_name),
                }
            )
        ]

        if len(exact_matches) == 1:
            return exact_matches[0]

        return None

    def roles_match(
        self,
        card: dict[str, Any],
        roles: dict[str, list[str]],
    ) -> bool:
        compared = 0

        for category in (
            "position",
            "playstyle",
            "ego",
            "primary_strength",
        ):
            card_value = normalize(
                card.get(category)
            )
            role_values = {
                normalize(value)
                for value in roles.get(category, [])
            }

            if card_value and role_values:
                compared += 1
                if card_value not in role_values:
                    return False

        return compared > 0

    async def link_profile(
        self,
        guild_id: int,
        member: discord.Member,
        card: dict[str, Any],
        image_url: str,
        message_url: str,
    ) -> None:
        await self.bot.db.execute(
            """
            INSERT INTO player_profiles(
                guild_id,
                user_id,
                rematch_name,
                player_card_url,
                card_message_url,
                created_at,
                updated_at
            )
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(guild_id,user_id)
            DO UPDATE SET
                rematch_name=COALESCE(
                    excluded.rematch_name,
                    player_profiles.rematch_name
                ),
                player_card_url=excluded.player_card_url,
                card_message_url=excluded.card_message_url,
                updated_at=excluded.updated_at
            """,
            (
                guild_id,
                member.id,
                card.get("rematch_name")
                or member.display_name,
                image_url,
                message_url,
                utc_now(),
                utc_now(),
            ),
        )

    async def create_scan(
        self,
        message: discord.Message,
        image_url: str,
        card: dict[str, Any],
        owner: discord.Member | None,
        role_match: bool,
        status: str,
        raw_result: dict[str, Any],
    ) -> int:
        return await self.bot.db.execute(
            """
            INSERT INTO player_card_scans(
                guild_id,
                channel_id,
                message_id,
                author_id,
                attachment_url,
                rematch_name,
                position,
                playstyle,
                ego,
                primary_strength,
                rank_text,
                confidence,
                role_match,
                status,
                raw_result,
                created_at
            )
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                message.guild.id,
                message.channel.id,
                message.id,
                owner.id if owner else message.author.id,
                image_url,
                card.get("rematch_name"),
                card.get("position"),
                card.get("playstyle"),
                card.get("ego"),
                card.get("primary_strength"),
                card.get("rank_text"),
                float(card.get("confidence", 0)),
                int(role_match),
                status,
                json.dumps(
                    raw_result,
                    ensure_ascii=False,
                ),
                utc_now(),
            ),
        )

    async def process_message(
        self,
        message: discord.Message,
        *,
        use_visual_read: bool = True,
    ) -> ScanResult:
        if (
            message.id in self.processing
            or not message.guild
        ):
            return ScanResult(
                skipped=True,
                detail="Already processing or not a guild message.",
            )

        existing = await self.bot.db.fetchone(
            """
            SELECT id,status
            FROM player_card_scans
            WHERE message_id=?
            """,
            (message.id,),
        )
        if existing:
            return ScanResult(
                skipped=True,
                detail=(
                    f"Previously indexed as scan "
                    f"{existing['id']} ({existing['status']})."
                ),
            )

        candidates = self.image_candidates(message)

        if not candidates:
            return ScanResult(
                skipped=True,
                detail="No image source found.",
            )

        self.processing.add(message.id)

        try:
            card: dict[str, Any] = {
                "rematch_name": None,
                "position": None,
                "playstyle": None,
                "ego": None,
                "primary_strength": None,
                "rank_text": None,
                "confidence": 0.0,
            }
            image_url = candidates[0]
            visual_error: str | None = None

            if use_visual_read and self.client:
                successful_read = False

                ordered = sorted(
                    candidates,
                    key=lambda value: (
                        0
                        if self.likely_image_url(value)
                        else 1
                    ),
                )

                for candidate in ordered:
                    try:
                        card = await self.read_card(
                            candidate
                        )
                        image_url = candidate
                        successful_read = True
                        break
                    except Exception as exc:
                        visual_error = (
                            f"{type(exc).__name__}: {exc}"
                        )

                if not successful_read:
                    logging.warning(
                        "Vision read failed for message %s: %s",
                        message.id,
                        visual_error,
                    )

            owner = await self.resolve_owner(
                message,
                card.get("rematch_name"),
            )

            roles = (
                await self.role_data(owner)
                if owner
                else {
                    "position": [],
                    "playstyle": [],
                    "ego": [],
                    "primary_strength": [],
                }
            )
            role_match = (
                self.roles_match(card, roles)
                if owner
                else False
            )

            # Owner-first migration:
            # Players normally post their own cards, so a human
            # author or explicit mention is sufficient to link the
            # artwork. Discord roles remain authoritative.
            trusted_owner = (
                owner is not None
                and (
                    not message.author.bot
                    or bool(message.mentions)
                )
            )

            if trusted_owner:
                if not card.get("rematch_name"):
                    existing_profile = await self.bot.db.fetchone(
                        """
                        SELECT rematch_name
                        FROM player_profiles
                        WHERE guild_id=? AND user_id=?
                        """,
                        (
                            message.guild.id,
                            owner.id,
                        ),
                    )
                    card["rematch_name"] = (
                        existing_profile["rematch_name"]
                        if existing_profile
                        and existing_profile["rematch_name"]
                        else owner.display_name
                    )

                scan_id = await self.create_scan(
                    message,
                    image_url,
                    card,
                    owner,
                    role_match,
                    "auto_approved",
                    {
                        **card,
                        "source_candidates": candidates,
                        "owner_resolution": (
                            "mention"
                            if message.mentions
                            else "human_author"
                        ),
                        "visual_error": visual_error,
                    },
                )

                await self.link_profile(
                    message.guild.id,
                    owner,
                    card,
                    image_url,
                    message.jump_url,
                )

                return ScanResult(
                    stored=True,
                    linked=True,
                    detail=(
                        f"Linked scan {scan_id} "
                        f"to {owner.display_name}."
                    ),
                )

            scan_id = await self.create_scan(
                message,
                image_url,
                card,
                owner,
                role_match,
                "pending",
                {
                    **card,
                    "source_candidates": candidates,
                    "owner_resolution": (
                        "name_match"
                        if owner
                        else "unresolved"
                    ),
                    "visual_error": visual_error,
                },
            )

            await self.post_review(
                message.guild,
                scan_id,
            )

            return ScanResult(
                stored=True,
                pending=True,
                detail=f"Scan {scan_id} needs review.",
            )

        except Exception as exc:
            await self.bot.db.audit(
                message.guild.id,
                self.bot.user.id
                if self.bot.user
                else 0,
                "vision.scan_error",
                (
                    f"message={message.id} "
                    f"{type(exc).__name__}: {exc}"
                ),
            )

            return ScanResult(
                failed=True,
                detail=f"{type(exc).__name__}: {exc}",
            )

        finally:
            self.processing.discard(message.id)

    def review_embed(
        self,
        scan: Any,
    ) -> discord.Embed:
        embed = discord.Embed(
            title="🧠 Globo Vision — Card Review",
            color=discord.Color.orange(),
        )
        embed.set_image(
            url=scan["attachment_url"]
        )
        embed.add_field(
            name="Suggested Owner",
            value=f"<@{scan['author_id']}>",
            inline=False,
        )
        embed.add_field(
            name="Detected Username",
            value=scan["rematch_name"] or "Unreadable",
            inline=True,
        )
        embed.add_field(
            name="Confidence",
            value=f"{scan['confidence']:.0%}",
            inline=True,
        )
        embed.add_field(
            name="Role Comparison",
            value=(
                "✅ Match"
                if scan["role_match"]
                else "⚠️ Review"
            ),
            inline=True,
        )
        embed.add_field(
            name="📍 Position",
            value=scan["position"] or "Unreadable",
            inline=True,
        )
        embed.add_field(
            name="🔥 Playstyle",
            value=scan["playstyle"] or "Unreadable",
            inline=True,
        )
        embed.add_field(
            name="🧠 Ego",
            value=scan["ego"] or "Unreadable",
            inline=True,
        )
        embed.add_field(
            name="⭐ Primary Strength",
            value=(
                scan["primary_strength"]
                or "Unreadable"
            ),
            inline=True,
        )
        embed.add_field(
            name="Rank",
            value=scan["rank_text"] or "Not printed",
            inline=True,
        )
        embed.set_footer(
            text=f"Scan ID {scan['id']}"
        )
        return embed

    async def post_review(
        self,
        guild: discord.Guild,
        scan_id: int,
    ) -> None:
        channel_id = await self.bot.db.get_setting(
            guild.id,
            "card_review_channel_id",
        )

        if not channel_id:
            return

        channel = guild.get_channel(
            int(channel_id)
        )
        if not isinstance(
            channel,
            discord.TextChannel,
        ):
            return

        scan = await self.bot.db.fetchone(
            """
            SELECT *
            FROM player_card_scans
            WHERE id=?
            """,
            (scan_id,),
        )
        if not scan:
            return

        view = ReviewView(
            self,
            scan_id,
        )
        await channel.send(
            embed=self.review_embed(scan),
            view=view,
        )
        self.bot.add_view(view)

    async def approve_scan(
        self,
        interaction: discord.Interaction,
        scan_id: int,
        *,
        use_discord_roles: bool,
    ) -> None:
        await interaction.response.defer(
            ephemeral=True,
        )

        scan = await self.bot.db.fetchone(
            """
            SELECT *
            FROM player_card_scans
            WHERE id=?
            """,
            (scan_id,),
        )

        if (
            not scan
            or scan["status"] != "pending"
        ):
            await interaction.followup.send(
                "❌ This scan is no longer pending.",
                ephemeral=True,
            )
            return

        member = interaction.guild.get_member(
            scan["author_id"]
        )

        if not member or member.bot:
            await interaction.followup.send(
                (
                    "❌ The owner is unresolved. "
                    f"Use `/vision assign-owner "
                    f"scan_id:{scan_id}`."
                ),
                ephemeral=True,
            )
            return

        card = {
            "rematch_name": scan["rematch_name"],
            "position": scan["position"],
            "playstyle": scan["playstyle"],
            "ego": scan["ego"],
            "primary_strength": (
                scan["primary_strength"]
            ),
            "rank_text": scan["rank_text"],
        }

        if use_discord_roles:
            roles = await self.role_data(member)

            for category in (
                "position",
                "playstyle",
                "ego",
                "primary_strength",
            ):
                if roles.get(category):
                    card[category] = (
                        roles[category][0]
                    )

        if not card.get("rematch_name"):
            card["rematch_name"] = (
                member.display_name
            )

        message_url = (
            f"https://discord.com/channels/"
            f"{interaction.guild.id}/"
            f"{scan['channel_id']}/"
            f"{scan['message_id']}"
        )

        await self.link_profile(
            interaction.guild.id,
            member,
            card,
            scan["attachment_url"],
            message_url,
        )

        await self.bot.db.execute(
            """
            UPDATE player_card_scans
            SET status='approved',
                reviewed_by=?,
                reviewed_at=?
            WHERE id=?
            """,
            (
                interaction.user.id,
                utc_now(),
                scan_id,
            ),
        )

        await self.bot.db.execute(
            """
            INSERT INTO card_scan_events(
                scan_id,
                event_type,
                actor_id,
                details,
                created_at
            )
            VALUES(?,?,?,?,?)
            """,
            (
                scan_id,
                (
                    "approved_with_discord_roles"
                    if use_discord_roles
                    else "approved"
                ),
                interaction.user.id,
                "",
                utc_now(),
            ),
        )

        await interaction.followup.send(
            (
                f"✅ Scan `{scan_id}` linked to "
                f"{member.mention}."
            ),
            ephemeral=True,
        )

        try:
            await interaction.message.edit(
                embed=discord.Embed(
                    title="✅ Player Card Linked",
                    description=(
                        f"{member.mention}\n"
                        f"Rematch: **"
                        f"{card['rematch_name']}**"
                    ),
                    color=discord.Color.green(),
                ),
                view=None,
            )
        except (
            discord.HTTPException,
            AttributeError,
        ):
            pass

    async def reject_scan(
        self,
        interaction: discord.Interaction,
        scan_id: int,
    ) -> None:
        await interaction.response.defer(
            ephemeral=True,
        )

        await self.bot.db.execute(
            """
            UPDATE player_card_scans
            SET status='rejected',
                reviewed_by=?,
                reviewed_at=?
            WHERE id=?
            """,
            (
                interaction.user.id,
                utc_now(),
                scan_id,
            ),
        )

        await interaction.followup.send(
            f"✅ Scan `{scan_id}` rejected.",
            ephemeral=True,
        )

        try:
            await interaction.message.edit(
                embed=discord.Embed(
                    title="❌ Player Card Scan Rejected",
                    color=discord.Color.red(),
                ),
                view=None,
            )
        except (
            discord.HTTPException,
            AttributeError,
        ):
            pass

    @commands.Cog.listener()
    async def on_message(
        self,
        message: discord.Message,
    ) -> None:
        if not message.guild:
            return

        channel_id = await self.bot.db.get_setting(
            message.guild.id,
            "playercards_channel_id",
        )

        if (
            channel_id
            and message.channel.id == int(channel_id)
        ):
            await self.process_message(message)

    @vision.command(
        name="configure",
        description="Set card and review channels.",
    )
    async def configure(
        self,
        interaction: discord.Interaction,
        playercards_channel: discord.TextChannel,
        review_channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        await self.bot.db.set_setting(
            interaction.guild_id,
            "playercards_channel_id",
            str(playercards_channel.id),
        )
        await self.bot.db.set_setting(
            interaction.guild_id,
            "card_review_channel_id",
            str(review_channel.id),
        )

        await interaction.followup.send(
            (
                f"✅ Watching "
                f"{playercards_channel.mention}\n"
                f"🔎 Review queue: "
                f"{review_channel.mention}\n"
                f"Vision API: "
                f"{'✅ Configured' if self.client else '⚠️ Not configured'}"
            ),
            ephemeral=True,
        )

    @vision.command(
        name="scan-history",
        description="Index existing cards from the configured channel.",
    )
    async def scan_history(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1, 1000] = 500,
        visual_read: bool = True,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        channel_id = await self.bot.db.get_setting(
            interaction.guild_id,
            "playercards_channel_id",
        )

        channel = (
            interaction.guild.get_channel(
                int(channel_id)
            )
            if channel_id
            else None
        )

        if not isinstance(
            channel,
            discord.TextChannel,
        ):
            await interaction.followup.send(
                "❌ Run `/vision configure` first.",
                ephemeral=True,
            )
            return

        inspected = 0
        detected = 0
        linked = 0
        pending = 0
        skipped = 0
        failed = 0
        failures: list[str] = []

        async for message in channel.history(
            limit=limit,
            oldest_first=True,
        ):
            inspected += 1

            if not self.image_candidates(message):
                continue

            detected += 1

            result = await self.process_message(
                message,
                use_visual_read=visual_read,
            )

            linked += int(result.linked)
            pending += int(result.pending)
            skipped += int(result.skipped)
            failed += int(result.failed)

            if result.failed:
                failures.append(
                    f"Message `{message.id}`: "
                    f"{result.detail}"
                )

        description = (
            f"Messages inspected: **{inspected}**\n"
            f"Card images/links detected: **{detected}**\n"
            f"Automatically linked: **{linked}**\n"
            f"Needs staff review: **{pending}**\n"
            f"Already indexed/skipped: **{skipped}**\n"
            f"Failed: **{failed}**"
        )

        if failures:
            description += (
                "\n\n**First failures:**\n"
                + "\n".join(
                    failures[:10]
                )
            )

        await interaction.followup.send(
            embed=discord.Embed(
                title="🧠 Player Card Migration Report",
                description=description[:4000],
                color=(
                    discord.Color.green()
                    if failed == 0
                    else discord.Color.orange()
                ),
            ),
            ephemeral=True,
        )

    @vision.command(
        name="assign-owner",
        description="Assign a pending card to a Discord member.",
    )
    async def assign_owner(
        self,
        interaction: discord.Interaction,
        scan_id: int,
        member: discord.Member,
        use_discord_roles: bool = True,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        scan = await self.bot.db.fetchone(
            """
            SELECT *
            FROM player_card_scans
            WHERE id=?
            """,
            (scan_id,),
        )

        if (
            not scan
            or scan["status"] != "pending"
        ):
            await interaction.followup.send(
                "❌ Scan is not pending.",
                ephemeral=True,
            )
            return

        card = {
            "rematch_name": scan["rematch_name"]
            or member.display_name,
            "position": scan["position"],
            "playstyle": scan["playstyle"],
            "ego": scan["ego"],
            "primary_strength": (
                scan["primary_strength"]
            ),
            "rank_text": scan["rank_text"],
        }

        if use_discord_roles:
            roles = await self.role_data(member)

            for category in (
                "position",
                "playstyle",
                "ego",
                "primary_strength",
            ):
                if roles.get(category):
                    card[category] = (
                        roles[category][0]
                    )

        message_url = (
            f"https://discord.com/channels/"
            f"{interaction.guild.id}/"
            f"{scan['channel_id']}/"
            f"{scan['message_id']}"
        )

        await self.link_profile(
            interaction.guild.id,
            member,
            card,
            scan["attachment_url"],
            message_url,
        )

        await self.bot.db.execute(
            """
            UPDATE player_card_scans
            SET author_id=?,
                status='approved',
                reviewed_by=?,
                reviewed_at=?
            WHERE id=?
            """,
            (
                member.id,
                interaction.user.id,
                utc_now(),
                scan_id,
            ),
        )

        await interaction.followup.send(
            (
                f"✅ Scan `{scan_id}` linked to "
                f"{member.mention}."
            ),
            ephemeral=True,
        )

    @vision.command(
        name="queue",
        description="Show pending card scans.",
    )
    async def queue(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1, 25] = 10,
    ) -> None:
        if not await require_staff(interaction):
            return

        await interaction.response.defer(
            ephemeral=True,
        )

        rows = await self.bot.db.fetchall(
            """
            SELECT *
            FROM player_card_scans
            WHERE guild_id=?
              AND status='pending'
            ORDER BY id
            LIMIT ?
            """,
            (
                interaction.guild_id,
                limit,
            ),
        )

        if not rows:
            await interaction.followup.send(
                "✅ No player cards are waiting for review.",
                ephemeral=True,
            )
            return

        lines = [
            (
                f"`{row['id']}` — "
                f"**{row['rematch_name'] or 'Unreadable'}** "
                f"— <@{row['author_id']}> "
                f"— {row['confidence']:.0%}"
            )
            for row in rows
        ]

        await interaction.followup.send(
            embed=discord.Embed(
                title="🔎 Pending Player Card Reviews",
                description="\n".join(lines),
                color=discord.Color.orange(),
            ),
            ephemeral=True,
        )

    @vision.command(
        name="status",
        description="Show card-migration status.",
    )
    async def status(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.defer(
            ephemeral=True,
        )

        player_channel = await self.bot.db.get_setting(
            interaction.guild_id,
            "playercards_channel_id",
        )
        review_channel = await self.bot.db.get_setting(
            interaction.guild_id,
            "card_review_channel_id",
        )

        counts: dict[str, int] = {}

        for status_name in (
            "pending",
            "approved",
            "auto_approved",
            "rejected",
        ):
            row = await self.bot.db.fetchone(
                """
                SELECT COUNT(*) AS total
                FROM player_card_scans
                WHERE guild_id=? AND status=?
                """,
                (
                    interaction.guild_id,
                    status_name,
                ),
            )
            counts[status_name] = row["total"]

        profiles = await self.bot.db.fetchone(
            """
            SELECT COUNT(*) AS total
            FROM player_profiles
            WHERE guild_id=?
              AND player_card_url IS NOT NULL
              AND player_card_url <> ''
            """,
            (interaction.guild_id,),
        )

        embed = discord.Embed(
            title="🧠 Globo Player Card System",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Vision API",
            value=(
                "✅ Configured"
                if self.client
                else (
                    "⚠️ Not configured — "
                    "human-authored cards can still be linked"
                )
            ),
            inline=False,
        )
        embed.add_field(
            name="Player Cards Channel",
            value=(
                f"<#{player_channel}>"
                if player_channel
                else "Not set"
            ),
            inline=True,
        )
        embed.add_field(
            name="Review Channel",
            value=(
                f"<#{review_channel}>"
                if review_channel
                else "Not set"
            ),
            inline=True,
        )
        embed.add_field(
            name="Migration",
            value=(
                f"Linked profiles: **{profiles['total']}**\n"
                f"Pending: **{counts['pending']}**\n"
                f"Approved: **{counts['approved']}**\n"
                f"Auto-approved: **{counts['auto_approved']}**\n"
                f"Rejected: **{counts['rejected']}**"
            ),
            inline=False,
        )

        await interaction.followup.send(
            embed=embed,
            ephemeral=True,
        )


async def setup(
    bot: commands.Bot,
) -> None:
    await bot.add_cog(VisionCog(bot))
