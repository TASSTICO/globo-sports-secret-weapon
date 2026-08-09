from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now
from server_architecture import channel_id, channel_url


PLAYER_CARD_CHANNEL_ID = channel_id("player_cards")
PLAYER_CARD_PANEL_CHANNEL_ID = channel_id("player_card_studio")
PLAYSTYLE_GUIDE_CHANNEL_ID = channel_id("playstyle_guide")
STRENGTH_GUIDE_CHANNEL_ID = channel_id("strength_guide")

PLAYSTYLES = {
    "Sniper": "Clinical long-range scorer focused on precision.",
    "Predator": "Aggressive finisher who attacks scoring chances.",
    "Phantom": "Uses stealthy movement and unexpected positioning.",
    "Destroyer": "Physical disruptor who breaks up opposing attacks.",
    "Architect": "Builds attacks through intelligent passing choices.",
    "Visionary": "Sees creative opportunities early and unlocks play with imagination.",
    "Conductor": "Controls tempo and coordinates the entire team.",
    "Link": "Connects defense, midfield, and attack efficiently.",
    "Mirror": "Adapts to and counters an opponent's playing style.",
    "Engine": "High-energy player providing constant movement.",
    "Tactician": "Wins through planning, reading, and positioning.",
    "Anchor": "Provides stability and protection behind teammates.",
    "Titan": "Dominates through strength, reach, and presence.",
    "Web": "Traps opponents by controlling passing lanes.",
    "Sovereign": "Commands play confidently and takes responsibility.",
    "Ice Man": "Remains calm and dependable under pressure.",
    "Brick Wall": "Defensive specialist focused on denying chances.",
}

STRENGTHS = {
    "Vision": "Reads the field and identifies opportunities early.",
    "Finishing": "Converts scoring opportunities consistently.",
    "Pace": "Creates advantages through speed and acceleration.",
    "Dribbling": "Beats opponents through close control and movement.",
    "Passing": "Delivers accurate and useful passes consistently.",
    "Positioning": "Occupies effective spaces at the correct time.",
    "Defending": "Stops attacks and protects dangerous areas.",
    "Ball Control": "Receives and retains possession under pressure.",
    "Crossing": "Creates chances with delivery from wide areas.",
    "Tackling": "Wins possession through clean defensive challenges.",
    "Aerial Ability": "Excels when contesting balls in the air.",
    "Shot Stopping (GK)": "Prevents goals through reactions and technique.",
    "Communication": "Improves team organization through clear calls.",
    "Creating Space": "Opens useful areas for teammates and attacks.",
}

PLAYSTYLE_EMOJIS = {
    "Sniper": "🎯", "Predator": "🦈", "Phantom": "👻",
    "Destroyer": "💥", "Architect": "🏗️", "Visionary": "👁️",
    "Conductor": "🎼",
    "Link": "🔗", "Mirror": "🪞",
    "Engine": "⚙️", "Tactician": "♟️", "Anchor": "⚓",
    "Titan": "🗿", "Web": "🕸️", "Sovereign": "👑",
    "Ice Man": "❄️", "Brick Wall": "🧱",
}

STRENGTH_EMOJIS = {
    "Vision": "👁️", "Finishing": "🏁", "Pace": "⚡",
    "Dribbling": "🎩", "Passing": "🎯", "Positioning": "🧠",
    "Defending": "🛡️", "Ball Control": "🎮", "Crossing": "📐",
    "Tackling": "🧱", "Aerial Ability": "🛫",
    "Shot Stopping (GK)": "🧤",
    "Communication": "📣", "Creating Space": "🌀",
}


def tidy(value: str) -> str:
    return " ".join(value.strip().split())


def class_from_ego(ego: str) -> str | None:
    value = tidy(ego).casefold()
    if value in {"free", "world", "free ego", "world ego"}:
        return "Prodigy"
    if value in {"self", "restrictive", "restricted", "self ego", "restrictive ego", "restricted ego"}:
        return "Genius"
    return None


def render_card(values: dict[str, str] | None = None) -> BytesIO:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    ego_key = tidy(str((values or {}).get("ego", "world"))).casefold()
    if "restrict" in ego_key:
        design_key = "restrictive"
    elif "self" in ego_key:
        design_key = "self"
    elif "free" in ego_key:
        design_key = "free"
    else:
        design_key = "world"
    template_names = {
        "world": "playercard_template_gold.png",
        "free": "playercard_template_free.png",
        "self": "playercard_template_self.png",
        "restrictive": "playercard_template_restrictive.png",
    }
    template = (
        Path(__file__).resolve().parent.parent
        / "assets"
        / template_names[design_key]
    )
    image = Image.open(template).convert("RGB")
    if values:
        bold_path = Path("C:/Windows/Fonts/impact.ttf")
        fallback_path = Path("C:/Windows/Fonts/arialbd.ttf")

        def font(path: Path, size: int):
            selected_path = path if path.exists() else fallback_path
            return (
                ImageFont.truetype(str(selected_path), size)
                if selected_path.exists()
                else ImageFont.load_default()
            )

        measure = ImageDraw.Draw(image)

        def fitted_font(text: str, max_width: int, start: int = 55):
            size = start
            selected = font(bold_path, size)
            while (
                size > 30
                and measure.textbbox(
                    (0, 0),
                    text,
                    font=selected,
                    stroke_width=2,
                )[2] > max_width
            ):
                size -= 1
                selected = font(bold_path, size)
            return selected

        text_layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
        text_draw = ImageDraw.Draw(text_layer)
        text_colors = {
            "world": ((255, 190, 34, 255), (83, 38, 0, 255)),
            "free": ((89, 255, 225, 255), (0, 68, 58, 255)),
            "self": ((255, 188, 48, 255), (92, 0, 0, 255)),
            "restrictive": ((225, 240, 255, 255), (16, 43, 91, 255)),
        }
        text_fill, text_stroke = text_colors[design_key]
        rows = [
            ("USERNAME:", values["username"], 273),
            ("PRIMARY POSITION:", values["position"], 390),
            ("ARCHETYPE:", values["playstyle"], 507),
            ("EGO PROFILE:", values["ego"], 624),
            ("PLAYER CLASS:", values["player_class"], 741),
            ("PRIMARY STRENGTH:", values["strength"], 858),
        ]
        for label, raw_value, y in rows:
            clean_value = tidy(str(raw_value)).upper()[:40]
            complete_text = f"{label}  {clean_value}"
            row_font = fitted_font(complete_text, 1210)
            text_draw.text(
                (205, y),
                complete_text,
                fill=text_fill,
                font=row_font,
                stroke_width=3,
                stroke_fill=text_stroke,
            )

        uid_text = f"UID: {tidy(values['uid'])}".upper()
        uid_font = fitted_font(uid_text, 315, start=39)
        uid_box = text_draw.textbbox((0, 0), uid_text, font=uid_font)
        text_draw.text(
            (1435 - uid_box[2], 187),
            uid_text,
            fill=text_fill,
            font=uid_font,
            stroke_width=2,
            stroke_fill=text_stroke,
        )
        glow = text_layer.filter(ImageFilter.GaussianBlur(radius=6))
        glow.putalpha(
            glow.getchannel("A").point(lambda alpha: int(alpha * 0.68))
        )
        image = Image.alpha_composite(image.convert("RGBA"), glow)
        image = Image.alpha_composite(image, text_layer).convert("RGB")
    output = BytesIO()
    image.save(output, "PNG", optimize=True)
    output.seek(0)
    return output


class UsernameModal(discord.ui.Modal, title="Begin Your Globo Player Card"):
    username = discord.ui.TextInput(label="Rematch / in-game username", placeholder="Your exact game name", max_length=28)

    def __init__(self, cog: "PlayerCardOnboardingCog", tournament_id: int | None,
                 position: str, playstyle: str, ego: str, strength: str,
                 allow_update: bool = False):
        suffix = tournament_id if tournament_id is not None else "profile"
        super().__init__(timeout=600, custom_id=f"globo:guided-card:{suffix}")
        self.cog, self.tournament_id = cog, tournament_id
        self.position, self.playstyle = position, playstyle
        self.ego, self.strength = ego, strength
        self.allow_update = allow_update

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.save_card(
            interaction,
            self.tournament_id,
            tidy(str(self.username)),
            self.position,
            self.playstyle,
            self.ego,
            self.strength,
            self.allow_update,
        )


class PlayerCardPanel(discord.ui.View):
    def __init__(self, cog: "PlayerCardOnboardingCog"):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(discord.ui.Button(
            label="Playstyle Guide",
            emoji="🔥",
            style=discord.ButtonStyle.link,
            url=channel_url("playstyle_guide"),
            row=1,
        ))
        self.add_item(discord.ui.Button(
            label="Strength Guide",
            emoji="🎯",
            style=discord.ButtonStyle.link,
            url=channel_url("strength_guide"),
            row=1,
        ))

    @discord.ui.button(
        label="Create My Card",
        emoji="✨",
        style=discord.ButtonStyle.success,
        custom_id="globo:playercard:create",
    )
    async def create(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await self.cog.has_completed_card(interaction.guild_id, interaction.user.id):
            await interaction.response.send_message(
                "You already have a player card. Use **Update My Card** to change it.",
                ephemeral=True,
            )
            return
        await self.cog.open_form(interaction)

    @discord.ui.button(
        label="View My Card",
        emoji="🪪",
        style=discord.ButtonStyle.primary,
        custom_id="globo:playercard:view",
    )
    async def view(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.show_card(interaction)

    @discord.ui.button(
        label="Replace My Card",
        emoji="🔄",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:playercard:update",
    )
    async def update(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.cog.has_completed_card(interaction.guild_id, interaction.user.id):
            await interaction.response.send_message(
                "You do not have a card yet. Press **Create My Card** first.",
                ephemeral=True,
            )
            return
        await self.cog.open_form(interaction, allow_update=True)

    @discord.ui.button(
        label="Recreate in New Design",
        emoji="✨",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:playercard:migrate:v2",
    )
    async def migrate_design(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await self.cog.migrate_card_design(interaction)

    @discord.ui.button(
        label="Role Setup Help",
        emoji="🧭",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:playercard:options",
    )
    async def options(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.send_role_help(interaction)


class IdentityRoleSelect(discord.ui.Select):
    def __init__(
        self,
        cog: "PlayerCardOnboardingCog",
        category: str,
    ):
        self.cog = cog
        self.category = category
        definitions = PLAYSTYLES if category == "playstyle" else STRENGTHS
        emojis = (
            PLAYSTYLE_EMOJIS if category == "playstyle" else STRENGTH_EMOJIS
        )
        label = "Playstyle" if category == "playstyle" else "Primary Strength"
        options = [
            discord.SelectOption(
                label=name,
                value=name,
                description=description[:100],
                emoji=emojis.get(name),
            )
            for name, description in definitions.items()
        ]
        super().__init__(
            placeholder=f"Choose exactly one {label}",
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"globo:playercard:identity:{category}",
        )

    async def callback(self, interaction: discord.Interaction):
        await self.cog.apply_identity_role(
            interaction, self.category, self.values[0]
        )


class IdentityRolePanel(discord.ui.View):
    def __init__(self, cog: "PlayerCardOnboardingCog", category: str):
        super().__init__(timeout=None)
        self.add_item(IdentityRoleSelect(cog, category))


class PlayerCardOnboardingCog(commands.Cog):
    form = app_commands.Group(name="playercard-form", description="Self-service Globo player cards.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._identity_panels_checked: set[int] = set()
        self._identity_selection_locks: dict[
            tuple[int, int], asyncio.Lock
        ] = {}
        self._card_migration_locks: dict[tuple[int, int], asyncio.Lock] = {}

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Remove a departed member's public card without erasing their history."""
        profile = await self.bot.db.fetchone(
            """SELECT card_message_url
               FROM player_profiles
               WHERE guild_id=? AND user_id=?""",
            (member.guild.id, member.id),
        )
        if not profile:
            return

        removed = 0
        message_url = profile["card_message_url"]
        if message_url:
            try:
                parts = message_url.rstrip("/").split("/")
                channel = member.guild.get_channel(int(parts[-2]))
                if isinstance(channel, discord.TextChannel):
                    message = await channel.fetch_message(int(parts[-1]))
                    if self.bot.user and message.author.id == self.bot.user.id:
                        await message.delete()
                        removed += 1
            except discord.NotFound:
                pass
            except (IndexError, TypeError, ValueError, discord.Forbidden, discord.HTTPException):
                logging.exception(
                    "Could not remove departing member's recorded Player Card: guild=%s user=%s",
                    member.guild.id,
                    member.id,
                )

        # Clean up an older unlinked bot post as a fallback. The bounded history
        # scan avoids expensive full-channel reads on large servers.
        gallery = member.guild.get_channel(PLAYER_CARD_CHANNEL_ID)
        if isinstance(gallery, discord.TextChannel):
            mention_tokens = {f"<@{member.id}>", f"<@!{member.id}>"}
            try:
                async for candidate in gallery.history(limit=300):
                    if (
                        self.bot.user
                        and candidate.author.id == self.bot.user.id
                        and any(token in candidate.content for token in mention_tokens)
                    ):
                        await candidate.delete()
                        removed += 1
            except (discord.Forbidden, discord.HTTPException):
                logging.exception(
                    "Could not scan gallery for departed member: guild=%s user=%s",
                    member.guild.id,
                    member.id,
                )

        await self.bot.db.execute(
            """UPDATE player_profiles
               SET player_card_url=NULL,card_message_url=NULL,updated_at=?
               WHERE guild_id=? AND user_id=?""",
            (utc_now(), member.guild.id, member.id),
        )
        await self.bot.db.audit(
            member.guild.id,
            member.id,
            "player_card.removed_member_left",
            f"gallery_posts_removed={removed};profile_history_preserved=true",
        )

    async def cog_load(self) -> None:
        self.bot.add_view(PlayerCardPanel(self))
        self.bot.add_view(IdentityRolePanel(self, "playstyle"))
        self.bot.add_view(IdentityRolePanel(self, "primary_strength"))

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            if guild.id in self._identity_panels_checked:
                continue
            reports, blockers = await self.ensure_identity_panels(guild)
            if reports and not blockers:
                self._identity_panels_checked.add(guild.id)
            for blocker in blockers:
                logging.error("Identity selector preflight: %s", blocker)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Deterministically place new members behind the identity gate."""
        if member.bot:
            return
        if await self.has_completed_card(member.guild.id, member.id):
            await self._apply_cardholder_access(member)
            return
        from cogs.setup import normalize

        unverified = next(
            (
                role for role in member.guild.roles
                if normalize(role.name) in {"unverified", "unverified player"}
            ),
            None,
        )
        if not unverified or unverified in member.roles:
            return
        bot_member = member.guild.me
        if (
            not bot_member
            or not bot_member.guild_permissions.manage_roles
            or unverified >= bot_member.top_role
        ):
            await self.bot.db.audit(
                member.guild.id,
                0,
                "onboarding.unverified_assignment_blocked",
                f"user={member.id};role={unverified.id}",
            )
            return
        try:
            await member.add_roles(
                unverified,
                reason="Globo Sports five-step onboarding gate",
            )
        except discord.HTTPException:
            await self.bot.db.audit(
                member.guild.id,
                0,
                "onboarding.unverified_assignment_failed",
                f"user={member.id};role={unverified.id}",
            )

    async def competition_eligibility(
        self,
        member: discord.Member,
    ) -> dict[str, object]:
        """Return the canonical five-step competition eligibility state."""
        player_cog = self.bot.get_cog("PlayerCog")
        roles = (
            await player_cog.role_summary(member)
            if player_cog
            else {
                "position": [], "ego": [], "playstyle": [],
                "primary_strength": [],
            }
        )
        profile = await self.bot.db.fetchone(
            """SELECT p.player_card_url,p.card_message_url,
                      d.position,d.ego,d.playstyle,d.primary_strength
               FROM player_profiles p
               LEFT JOIN player_card_details d
                 ON d.guild_id=p.guild_id AND d.user_id=p.user_id
               WHERE p.guild_id=? AND p.user_id=?""",
            (member.guild.id, member.id),
        )
        from cogs.setup import normalize

        role_names = {normalize(role.name) for role in member.roles}
        has_cardholder = bool(
            {"cardholder", "player cardholder"} & role_names
        )
        has_verified = "verified player" in role_names
        published = bool(
            profile
            and (
                profile["card_message_url"]
                or profile["player_card_url"]
            )
        )
        structured = bool(
            profile
            and profile["position"]
            and profile["ego"]
            and profile["playstyle"]
            and profile["primary_strength"]
        )
        steps = {
            "position": len(roles.get("position", [])) == 1,
            "ego": len(roles.get("ego", [])) == 1,
            "playstyle": len(roles.get("playstyle", [])) == 1,
            "primary_strength": (
                len(roles.get("primary_strength", [])) == 1
            ),
            # Publishing and metadata backfill are separate concerns. Existing
            # imported cards remain valid while structured details are repaired.
            "player_card": published,
        }
        # Preserve legitimate legacy cardholders while their structured
        # metadata is safely backfilled. They never lose prior access.
        legacy_verified = published and has_cardholder and has_verified
        eligible = (
            (all(steps.values()) and has_cardholder and has_verified)
            or legacy_verified
        )
        return {
            "eligible": eligible,
            "legacy_verified": legacy_verified and not all(steps.values()),
            "steps": steps,
            "has_cardholder": has_cardholder,
            "has_verified": has_verified,
        }

    async def require_competition_eligibility(
        self,
        interaction: discord.Interaction,
    ) -> bool:
        if not isinstance(interaction.user, discord.Member):
            return False
        result = await self.competition_eligibility(interaction.user)
        if result["eligible"]:
            return True
        steps = result["steps"]
        labels = {
            "position": "📍 Position — reopen Server Onboarding",
            "ego": "🔥 Ego Profile — reopen Server Onboarding",
            "playstyle": f"🧬 Playstyle — <#{PLAYSTYLE_GUIDE_CHANNEL_ID}>",
            "primary_strength": (
                f"🎯 Primary Strength — <#{STRENGTH_GUIDE_CHANNEL_ID}>"
            ),
            "player_card": (
                f"🪪 Published Player Card — <#{PLAYER_CARD_PANEL_CHANNEL_ID}>"
            ),
        }
        missing = [
            labels[key] for key, complete in steps.items() if not complete
        ]
        if not result["has_cardholder"] or not result["has_verified"]:
            missing.append(
                "🔐 Complete Player Card access transition "
                f"— <#{PLAYER_CARD_PANEL_CHANNEL_ID}>"
            )
        embed = discord.Embed(
            title="🔒 COMPLETE YOUR GLOBO PLAYER IDENTITY",
            description=(
                "Competition access unlocks after all five steps are complete."
            ),
            color=discord.Color.orange(),
        )
        embed.add_field(
            name="Next steps",
            value="\n".join(f"• {item}" for item in missing),
            inline=False,
        )
        embed.set_footer(
            text="Your existing roles, stats and profile history are preserved"
        )
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
        return False

    async def _configured_category_roles(
        self,
        guild: discord.Guild,
        category: str,
    ) -> list[discord.Role]:
        from cogs.setup import category_for

        rows = await self.bot.db.fetchall(
            """SELECT role_id FROM role_config
               WHERE guild_id=? AND category=?""",
            (guild.id, category),
        )
        configured_ids = {int(row["role_id"]) for row in rows}
        roles = [
            role for role in guild.roles
            if not role.managed
            and (
                role.id in configured_ids
                or category_for(role.name) == category
            )
        ]
        return list({role.id: role for role in roles}.values())

    async def apply_identity_role(
        self,
        interaction: discord.Interaction,
        category: str,
        selected_name: str,
    ) -> None:
        if not interaction.guild or not isinstance(
            interaction.user, discord.Member
        ):
            await interaction.response.send_message(
                "This selector only works inside Globo Sports.", ephemeral=True
            )
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        key = (interaction.guild.id, interaction.user.id)
        lock = self._identity_selection_locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._apply_identity_role_locked(
                interaction, category, selected_name
            )

    async def _apply_identity_role_locked(
        self,
        interaction: discord.Interaction,
        category: str,
        selected_name: str,
    ) -> None:
        from cogs.setup import normalize, split_role_name

        roles = await self._configured_category_roles(
            interaction.guild, category
        )
        selected_normalized = normalize(selected_name).replace(" ", "")

        def role_value(role: discord.Role) -> str:
            return split_role_name(role.name)[1] or normalize(role.name)

        target = next(
            (
                role for role in roles
                if normalize(role_value(role)).replace(" ", "")
                == selected_normalized
            ),
            None,
        )
        if not target:
            await interaction.followup.send(
                f"❌ The Discord role for **{selected_name}** is missing. "
                "Staff should run `/setup scan-roles` after checking the role name.",
                ephemeral=True,
            )
            return
        bot_member = interaction.guild.me
        category_label = (
            "Playstyle" if category == "playstyle" else "Primary Strength"
        )
        if (
            not bot_member
            or not bot_member.guild_permissions.manage_roles
            or target >= bot_member.top_role
        ):
            await interaction.followup.send(
                f"❌ I cannot manage **{target.name}**. Move the Globo Sports Bot "
                "role above every player-card role.",
                ephemeral=True,
            )
            return
        old_roles = [
            role for role in interaction.user.roles
            if role in roles and role.id != target.id
        ]
        unmanageable = [
            role for role in old_roles if role.managed or role >= bot_member.top_role
        ]
        if unmanageable:
            await interaction.followup.send(
                "❌ I cannot safely replace these conflicting roles: "
                + ", ".join(role.name for role in unmanageable),
                ephemeral=True,
            )
            return
        target_was_added = target not in interaction.user.roles
        try:
            if target_was_added:
                await interaction.user.add_roles(
                    target,
                    reason=f"Globo Player Card {category_label} selection",
                )
            if old_roles:
                await interaction.user.remove_roles(
                    *old_roles,
                    reason=f"Globo replaced previous {category_label}",
                )
        except discord.HTTPException:
            # Avoid leaving a new duplicate if the removal step failed.
            if target_was_added:
                try:
                    await interaction.user.remove_roles(
                        target, reason="Rollback incomplete Globo role selection"
                    )
                except discord.HTTPException:
                    pass
            await interaction.followup.send(
                "❌ Discord could not complete the role change. Nothing was "
                "intentionally changed; staff should check role hierarchy.",
                ephemeral=True,
            )
            return
        await self.bot.db.audit(
            interaction.guild.id,
            interaction.user.id,
            "playercard.identity_role_selected",
            f"category={category};role_id={target.id};"
            f"removed={','.join(str(role.id) for role in old_roles)}",
        )
        await interaction.followup.send(
            f"✅ **{category_label} updated**\n"
            f"{target.mention} is now your only {category_label} selection.\n\n"
            f"Continue to <#{PLAYER_CARD_PANEL_CHANNEL_ID}> when all four "
            "player-card categories are complete.",
            ephemeral=True,
        )

    @staticmethod
    def _identity_panel_embed(category: str) -> discord.Embed:
        is_playstyle = category == "playstyle"
        label = "PLAYSTYLE" if is_playstyle else "PRIMARY STRENGTH"
        emoji = "🔥" if is_playstyle else "🎯"
        description = (
            "Choose the style that best represents how you approach the game."
            if is_playstyle
            else "Choose the quality teammates recognize first when they play with you."
        )
        embed = discord.Embed(
            title=f"{emoji} GLOBO SPORTS — CHOOSE YOUR {label}",
            description=(
                f"{description}\n\n"
                f"Use the menu below to select **exactly one** "
                f"{'Playstyle' if is_playstyle else 'Primary Strength'}."
            ),
            color=(
                discord.Color.from_rgb(205, 74, 56)
                if is_playstyle
                else discord.Color.from_rgb(53, 150, 190)
            ),
        )
        embed.add_field(
            name="🔒 One-Choice Protection",
            value=(
                "Selecting a new option automatically removes your previous "
                "selection from this category. Other Discord roles are untouched."
            ),
            inline=False,
        )
        embed.add_field(
            name="🪪 Player Card Connection",
            value=(
                "Your final selection is read directly by the Player Card Studio. "
                f"Continue in <#{PLAYER_CARD_PANEL_CHANNEL_ID}> after completing "
                "all four identity categories."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports · Permanent player identity · One selection per category"
        )
        return embed

    async def ensure_identity_panels(
        self,
        guild: discord.Guild,
    ) -> tuple[list[str], list[str]]:
        reports: list[str] = []
        blockers: list[str] = []
        definitions = (
            ("playstyle", PLAYSTYLE_GUIDE_CHANNEL_ID, PLAYSTYLES),
            ("primary_strength", STRENGTH_GUIDE_CHANNEL_ID, STRENGTHS),
        )
        bot_member = guild.me
        if not bot_member:
            return reports, ["Globo bot member is unavailable."]
        for category, channel_id_value, catalog in definitions:
            label = "Playstyle" if category == "playstyle" else "Primary Strength"
            channel = guild.get_channel(channel_id_value)
            if not isinstance(channel, discord.TextChannel):
                blockers.append(f"{label}: channel `{channel_id_value}` is missing.")
                continue
            permissions = channel.permissions_for(bot_member)
            missing_permissions = [
                name for name, allowed in {
                    "View Channel": permissions.view_channel,
                    "Send Messages": permissions.send_messages,
                    "Embed Links": permissions.embed_links,
                    "Read Message History": permissions.read_message_history,
                }.items() if not allowed
            ]
            if missing_permissions:
                blockers.append(
                    f"{label}: missing " + ", ".join(missing_permissions)
                )
                continue
            roles = await self._configured_category_roles(guild, category)
            from cogs.setup import category_for, normalize, split_role_name

            role_map: dict[str, list[discord.Role]] = {}
            for role in roles:
                if (
                    category == "playstyle"
                    and normalize(role.name) == "visionary"
                    and category_for(role.name) != "playstyle"
                    and bot_member.guild_permissions.manage_roles
                    and role < bot_member.top_role
                ):
                    try:
                        role = await role.edit(
                            name="👁️ PLAYSTYLE • Visionary",
                            reason="Disambiguate Globo Player Card Playstyle",
                        )
                        await self.bot.db.execute(
                            """UPDATE role_config SET role_name=?
                               WHERE guild_id=? AND role_id=?""",
                            (role.name, guild.id, role.id),
                        )
                        reports.append(
                            f"{label}: clarified {role.mention} role mapping."
                        )
                    except (discord.Forbidden, discord.HTTPException):
                        blockers.append(
                            f"{label}: could not clarify the Visionary role name."
                        )
                value = split_role_name(role.name)[1] or normalize(role.name)
                role_map.setdefault(
                    normalize(value).replace(" ", ""), []
                ).append(role)
            if (
                category == "playstyle"
                and not role_map.get("visionary")
                and bot_member.guild_permissions.manage_roles
            ):
                try:
                    visionary_role = await guild.create_role(
                        name="👁️ PLAYSTYLE • Visionary",
                        colour=discord.Color.from_rgb(126, 87, 194),
                        reason="Globo Player Card Playstyle catalog update",
                    )
                    await self.bot.db.execute(
                        """INSERT OR REPLACE INTO role_config(
                               guild_id,category,role_id,role_name
                           ) VALUES(?,?,?,?)""",
                        (
                            guild.id,
                            "playstyle",
                            visionary_role.id,
                            visionary_role.name,
                        ),
                    )
                    roles.append(visionary_role)
                    role_map["visionary"] = [visionary_role]
                    reports.append(
                        f"{label}: created and mapped {visionary_role.mention}."
                    )
                except (discord.Forbidden, discord.HTTPException):
                    blockers.append(
                        f"{label}: could not create the missing Visionary role."
                    )
            unresolved = [
                option for option in catalog
                if len(
                    role_map.get(normalize(option).replace(" ", ""), [])
                ) != 1
            ]
            hierarchy_blocked = [
                role.name for role in roles
                if role.managed or role >= bot_member.top_role
            ]
            if unresolved:
                blockers.append(
                    f"{label}: missing/duplicate role mappings for "
                    + ", ".join(unresolved)
                )
                continue
            if hierarchy_blocked:
                blockers.append(
                    f"{label}: move Globo above "
                    + ", ".join(hierarchy_blocked)
                )
                continue

            setting_key = f"{category}_selector_message_id"
            stored = await self.bot.db.get_setting(guild.id, setting_key)
            message = None
            if stored and stored.isdigit():
                try:
                    message = await channel.fetch_message(int(stored))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    message = None
            title = self._identity_panel_embed(category).title
            if message is None:
                try:
                    async for candidate in channel.history(limit=100):
                        if (
                            candidate.author.id == self.bot.user.id
                            and candidate.embeds
                            and candidate.embeds[0].title == title
                        ):
                            message = candidate
                            break
                except (discord.Forbidden, discord.HTTPException):
                    pass
            view = IdentityRolePanel(self, category)
            embed = self._identity_panel_embed(category)
            try:
                if message is None:
                    message = await channel.send(embed=embed, view=view)
                    action = "posted"
                else:
                    await message.edit(embed=embed, view=view)
                    action = "updated"
                await self.bot.db.set_setting(
                    guild.id, setting_key, str(message.id)
                )
                try:
                    await message.pin(
                        reason=f"Canonical Globo {label} selector"
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass
                reports.append(
                    f"✅ {label}: {action} {len(catalog)}/{len(catalog)} "
                    f"options — {message.jump_url}"
                )
            except (discord.Forbidden, discord.HTTPException) as exc:
                blockers.append(f"{label}: Discord rejected panel update ({exc}).")
        return reports, blockers

    async def has_completed_card(self, guild_id: int, user_id: int) -> bool:
        row = await self.bot.db.fetchone(
            """SELECT 1
               FROM player_profiles AS profile
               LEFT JOIN player_card_details AS details
                 ON details.guild_id=profile.guild_id AND details.user_id=profile.user_id
               WHERE profile.guild_id=? AND profile.user_id=?
                 AND (
                     (profile.player_card_url IS NOT NULL AND profile.player_card_url <> '')
                     OR (
                         profile.rematch_name IS NOT NULL
                         AND details.position IS NOT NULL
                         AND details.playstyle IS NOT NULL
                         AND details.ego IS NOT NULL
                         AND details.primary_strength IS NOT NULL
                     )
                 )""",
            (guild_id, user_id),
        )
        return row is not None

    async def show_card(self, interaction: discord.Interaction) -> None:
        row = await self.bot.db.fetchone(
            """SELECT profile.rematch_name,profile.player_card_url,profile.card_message_url,
                      details.position,details.playstyle,details.ego,
                      details.player_class,details.primary_strength,uids.uid_code
               FROM player_profiles AS profile
               LEFT JOIN player_card_details AS details
                 ON details.guild_id=profile.guild_id AND details.user_id=profile.user_id
               LEFT JOIN player_card_uids AS uids
                 ON uids.guild_id=profile.guild_id AND uids.user_id=profile.user_id
               WHERE profile.guild_id=? AND profile.user_id=?""",
            (interaction.guild_id, interaction.user.id),
        )
        if not row:
            await interaction.response.send_message(
                "You do not have a player card yet. Press **Create My Card**.",
                ephemeral=True,
            )
            return
        access_changes, access_errors = await self._apply_cardholder_access(
            interaction.user,
        )
        structured = all((
            row["position"],
            row["playstyle"],
            row["ego"],
            row["player_class"],
            row["primary_strength"],
        ))
        live_values: dict[str, str] = {}
        if not structured and isinstance(interaction.user, discord.Member):
            player_cog = self.bot.get_cog("PlayerCog")
            roles = await player_cog.role_summary(interaction.user) if player_cog else {}
            from cogs.setup import split_role_name
            for category in ("position", "playstyle", "ego", "primary_strength"):
                values = roles.get(category, [])
                if len(values) == 1:
                    live_values[category] = (
                        split_role_name(values[0])[1] or values[0]
                    ).title()
            if "ego" in live_values:
                calculated_class = class_from_ego(live_values["ego"])
                if calculated_class:
                    live_values["player_class"] = calculated_class
        embed = discord.Embed(
            title=f"🪪 👤 {row['rematch_name']} — Player Card",
            color=discord.Color.from_rgb(96, 67, 180),
        )
        if structured:
            embed.add_field(name="⚽ Position", value=row["position"], inline=True)
            embed.add_field(name="🧬 Playstyle", value=row["playstyle"], inline=True)
            embed.add_field(name="🔥 Ego Profile", value=row["ego"], inline=True)
            embed.add_field(name="⭐ Player Class", value=row["player_class"], inline=True)
            embed.add_field(name="🎯 Primary Strength", value=row["primary_strength"], inline=True)
            available = await self.replacement_available_at(
                interaction.guild_id,
                interaction.user.id,
            )
            replacement = (
                f"Available <t:{int(available.timestamp())}:R>"
                if available else "Available now"
            )
            embed.add_field(name="🗓️ Card Replacement", value=replacement, inline=False)
        elif len(live_values) == 5:
            embed.description = (
                "✅ **Existing card carried over successfully**\n"
                "The categories below are synchronized from your current Discord roles."
            )
            embed.add_field(name="⚽ Position", value=live_values["position"], inline=True)
            embed.add_field(name="🧬 Playstyle", value=live_values["playstyle"], inline=True)
            embed.add_field(name="🔥 Ego Profile", value=live_values["ego"], inline=True)
            embed.add_field(name="⭐ Player Class", value=live_values["player_class"], inline=True)
            embed.add_field(
                name="🎯 Primary Strength",
                value=live_values["primary_strength"],
                inline=True,
            )
            embed.add_field(
                name="♻️ Modernize This Card",
                value=(
                    "Use **Replace My Card** when ready. The old gallery post will be removed, "
                    "the replacement will become your only active card, and another "
                    "replacement will be locked for 30 days."
                ),
                inline=False,
            )
        else:
            embed.description = (
                "✅ **Existing card carried over successfully**\n"
                "Some category roles are missing or duplicated, so the bot cannot safely "
                "synchronize the category display yet."
            )
            embed.add_field(
                name="🧭 Complete Role Setup",
                value=(
                    "Choose exactly one Position and Ego Profile in server onboarding, "
                    f"one Playstyle in <#{PLAYSTYLE_GUIDE_CHANNEL_ID}>, and one "
                    f"Primary Strength in <#{STRENGTH_GUIDE_CHANNEL_ID}>."
                ),
                inline=False,
            )
        if row["player_card_url"]:
            embed.set_image(url=row["player_card_url"])
        if row["card_message_url"]:
            embed.add_field(
                name="🔗 Published Card",
                value=f"[Open the gallery post]({row['card_message_url']})",
                inline=False,
            )
        embed.set_footer(text="Private preview • Globo Sports")
        if access_changes:
            embed.add_field(
                name="✅ Access Updated",
                value=", ".join(access_changes),
                inline=False,
            )
        if access_errors:
            embed.add_field(
                name="⚠️ Staff Attention Required",
                value=", ".join(access_errors),
                inline=False,
            )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def send_role_help(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="🧭 Complete Your Player Roles",
            description=(
                "Your player card reads the roles already assigned to your Discord profile. "
                "It does not ask you to choose them again."
            ),
            color=discord.Color.from_rgb(96, 67, 180),
        )
        embed.add_field(
            name="1 • Position and Ego Profile",
            value="Complete both questions in **server onboarding**.",
            inline=False,
        )
        embed.add_field(
            name="2 • Playstyle",
            value=f"Read the explanations and select one role in <#{PLAYSTYLE_GUIDE_CHANNEL_ID}>.",
            inline=False,
        )
        embed.add_field(
            name="3 • Primary Strength",
            value=f"Read the explanations and select one role in <#{STRENGTH_GUIDE_CHANNEL_ID}>.",
            inline=False,
        )
        embed.add_field(
            name="4 • Return here",
            value="Press **Create My Card** again after all four roles appear on your profile.",
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def replacement_available_at(self, guild_id: int, user_id: int) -> datetime | None:
        row = await self.bot.db.fetchone(
            "SELECT updated_at FROM player_card_details WHERE guild_id=? AND user_id=?",
            (guild_id, user_id),
        )
        if not row or not row["updated_at"]:
            return None
        try:
            updated = datetime.fromisoformat(row["updated_at"])
        except ValueError:
            return None
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        available = updated.astimezone(timezone.utc) + timedelta(days=30)
        return available if available > datetime.now(timezone.utc) else None

    async def _cleanup_superseded_card_posts(
        self,
        guild: discord.Guild,
        member: discord.Member,
        canonical_url: str,
        known_old_urls: tuple[str, ...] = (),
    ) -> int:
        """Remove exact recorded predecessors and unlinked bot gallery copies."""
        try:
            canonical_id = int(canonical_url.rstrip("/").split("/")[-1])
        except (AttributeError, TypeError, ValueError):
            return 0
        removed_ids: set[int] = set()

        for old_url in known_old_urls:
            if not old_url or old_url == canonical_url:
                continue
            try:
                parts = old_url.rstrip("/").split("/")
                channel = guild.get_channel(int(parts[-2]))
                message_id = int(parts[-1])
                if message_id == canonical_id or not isinstance(
                    channel,
                    discord.TextChannel,
                ):
                    continue
                old_message = await channel.fetch_message(message_id)
                await old_message.delete()
                removed_ids.add(message_id)
            except discord.NotFound:
                continue
            except (ValueError, discord.Forbidden, discord.HTTPException):
                logging.warning(
                    "Could not remove recorded superseded Player Card %s",
                    old_url,
                )

        gallery = guild.get_channel(PLAYER_CARD_CHANNEL_ID)
        if isinstance(gallery, discord.TextChannel):
            try:
                async for candidate in gallery.history(limit=500):
                    if (
                        candidate.id != canonical_id
                        and candidate.id not in removed_ids
                        and candidate.author.id == self.bot.user.id
                        and candidate.attachments
                        and (
                            member in candidate.mentions
                            or member.mention in candidate.content
                        )
                    ):
                        await candidate.delete()
                        removed_ids.add(candidate.id)
            except (discord.Forbidden, discord.HTTPException):
                logging.warning(
                    "Could not scan Player Card gallery for duplicates: user=%s",
                    member.id,
                )
        return len(removed_ids)

    async def migrate_card_design(
        self,
        interaction: discord.Interaction,
    ) -> None:
        """Upgrade one legacy card to the current ego-based visual set."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        key = (interaction.guild_id, interaction.user.id)
        lock = self._card_migration_locks.setdefault(key, asyncio.Lock())
        async with lock:
            profile = await self.bot.db.fetchone(
                """SELECT rematch_name,card_message_url,updated_at,
                          COALESCE(card_design_version,1) AS card_design_version
                   FROM player_profiles
                   WHERE guild_id=? AND user_id=?""",
                key,
            )
            if not profile or not profile["card_message_url"]:
                await interaction.followup.send(
                    "❌ You do not have a published Player Card to recreate. "
                    "Press **Create My Card** first.",
                    ephemeral=True,
                )
                return
            if int(profile["card_design_version"] or 1) >= 2:
                completed = await self.bot.db.fetchone(
                    """SELECT old_message_url,new_message_url
                       FROM player_card_design_migrations
                       WHERE guild_id=? AND user_id=? AND target_version=2""",
                    key,
                )
                old_urls = (
                    (completed["old_message_url"],)
                    if completed and completed["old_message_url"]
                    else ()
                )
                removed = await self._cleanup_superseded_card_posts(
                    interaction.guild,
                    interaction.user,
                    profile["card_message_url"],
                    old_urls,
                )
                if removed:
                    await self.bot.db.audit(
                        interaction.guild_id,
                        interaction.user.id,
                        "playercard.superseded_posts_cleaned",
                        f"count={removed}",
                    )
                await interaction.followup.send(
                    "✅ Your Player Card uses the current ego design."
                    + (
                        f" Removed **{removed}** superseded gallery "
                        f"{'post' if removed == 1 else 'posts'}."
                        if removed
                        else " No duplicate gallery posts were found."
                    )
                    + "\n"
                    f"{profile['card_message_url']}",
                    ephemeral=True,
                )
                return

            details = await self.bot.db.fetchone(
                """SELECT position,playstyle,ego,player_class,
                          primary_strength,updated_at
                   FROM player_card_details
                   WHERE guild_id=? AND user_id=?""",
                key,
            )
            if not details:
                player_cog = self.bot.get_cog("PlayerCog")
                roles = (
                    await player_cog.role_summary(interaction.user)
                    if player_cog
                    else {}
                )
                required = (
                    "position",
                    "ego",
                    "playstyle",
                    "primary_strength",
                )
                invalid = [
                    category
                    for category in required
                    if len(roles.get(category, [])) != 1
                ]
                if invalid:
                    labels = {
                        "position": "Position",
                        "ego": "Ego Profile",
                        "playstyle": "Playstyle",
                        "primary_strength": "Primary Strength",
                    }
                    await interaction.followup.send(
                        "⚠️ Your legacy card needs one valid role in every "
                        "identity category before it can be upgraded.\n"
                        + "\n".join(
                            f"• **{labels[category]}:** "
                            f"{', '.join(roles.get(category, [])) or 'Missing'}"
                            for category in invalid
                        )
                        + "\n\nCorrect those roles and press "
                        "**Recreate in New Design** again. Staff can also use "
                        "`/playercard-form force-create`.",
                        ephemeral=True,
                    )
                    return

                from cogs.setup import split_role_name

                recovered = {
                    category: tidy(
                        split_role_name(roles[category][0])[1]
                        or roles[category][0]
                    ).title()
                    for category in required
                }
                recovered_class = class_from_ego(recovered["ego"])
                if recovered_class is None:
                    await interaction.followup.send(
                        "⚠️ Your Ego role could not be translated into a "
                        "Player Class. Staff can correct it with "
                        "`/playercard-form force-create`.",
                        ephemeral=True,
                    )
                    return
                recovered_at = profile["updated_at"] or utc_now()
                await self.bot.db.execute(
                    """INSERT INTO player_card_details(
                           guild_id,user_id,position,playstyle,ego,
                           player_class,primary_strength,updated_at
                       ) VALUES(?,?,?,?,?,?,?,?)
                       ON CONFLICT(guild_id,user_id) DO NOTHING""",
                    (
                        interaction.guild_id,
                        interaction.user.id,
                        recovered["position"],
                        recovered["playstyle"],
                        recovered["ego"],
                        recovered_class,
                        recovered["primary_strength"],
                        recovered_at,
                    ),
                )
                details = await self.bot.db.fetchone(
                    """SELECT position,playstyle,ego,player_class,
                              primary_strength,updated_at
                       FROM player_card_details
                       WHERE guild_id=? AND user_id=?""",
                    key,
                )
                await self.bot.db.audit(
                    interaction.guild_id,
                    interaction.user.id,
                    "playercard.legacy_details_recovered",
                    "Recovered from one current role in each identity category",
                )

            migration = await self.bot.db.fetchone(
                """SELECT status,new_message_url
                   FROM player_card_design_migrations
                   WHERE guild_id=? AND user_id=? AND target_version=2""",
                key,
            )
            if migration and migration["status"] == "completed":
                await interaction.followup.send(
                    "✅ Your design upgrade is already complete.\n"
                    + (
                        migration["new_message_url"]
                        or profile["card_message_url"]
                    ),
                    ephemeral=True,
                )
                return

            now = utc_now()
            await self.bot.db.execute(
                """INSERT INTO player_card_design_migrations(
                       guild_id,user_id,target_version,status,
                       old_message_url,started_at,updated_at
                   ) VALUES(?,?,2,'pending',?,?,?)
                   ON CONFLICT(guild_id,user_id,target_version) DO UPDATE SET
                       status='pending',error_code=NULL,updated_at=excluded.updated_at""",
                (
                    interaction.guild_id,
                    interaction.user.id,
                    profile["card_message_url"],
                    now,
                    now,
                ),
            )

            # A prior interrupted migration may have posted an unattached card
            # before the canonical profile link was changed. Remove only
            # bot-authored, non-canonical card posts for this same member.
            canonical_message_id = None
            try:
                canonical_message_id = int(
                    profile["card_message_url"].rstrip("/").split("/")[-1]
                )
            except (AttributeError, TypeError, ValueError):
                pass
            orphaned_removed = 0
            gallery = interaction.guild.get_channel(PLAYER_CARD_CHANNEL_ID)
            if isinstance(gallery, discord.TextChannel):
                try:
                    async for candidate in gallery.history(limit=200):
                        if (
                            candidate.id != canonical_message_id
                            and candidate.author.id == interaction.client.user.id
                            and candidate.attachments
                            and (
                                interaction.user in candidate.mentions
                                or interaction.user.mention in candidate.content
                            )
                        ):
                            await candidate.delete()
                            orphaned_removed += 1
                except (discord.Forbidden, discord.HTTPException):
                    logging.warning(
                        "Could not clean orphaned Player Card posts for %s",
                        interaction.user.id,
                    )
            if orphaned_removed:
                await self.bot.db.audit(
                    interaction.guild_id,
                    interaction.user.id,
                    "playercard.orphaned_design_posts_removed",
                    f"count={orphaned_removed}",
                )

            original_details_timestamp = details["updated_at"]
            try:
                new_url = await self.save_card(
                    interaction,
                    None,
                    profile["rematch_name"] or interaction.user.display_name,
                    details["position"],
                    details["playstyle"],
                    details["ego"],
                    details["primary_strength"],
                    allow_update=True,
                    member=interaction.user,
                    bypass_cooldown=True,
                )
                if not new_url:
                    raise RuntimeError("card publication did not complete")

                # A visual migration must not consume the normal 30-day edit.
                await self.bot.db.execute(
                    """UPDATE player_card_details SET updated_at=?
                       WHERE guild_id=? AND user_id=?""",
                    (
                        original_details_timestamp,
                        interaction.guild_id,
                        interaction.user.id,
                    ),
                )
                await self.bot.db.execute(
                    """UPDATE player_card_design_migrations
                       SET status='completed',new_message_url=?,
                           updated_at=?,completed_at=?
                       WHERE guild_id=? AND user_id=? AND target_version=2""",
                    (
                        new_url,
                        utc_now(),
                        utc_now(),
                        interaction.guild_id,
                        interaction.user.id,
                    ),
                )
                await self.bot.db.audit(
                    interaction.guild_id,
                    interaction.user.id,
                    "playercard.design_migrated",
                    f"v1_to_v2; old={profile['card_message_url']}; new={new_url}",
                )
            except Exception as exc:
                logging.exception("Player Card design migration failed")
                await self.bot.db.execute(
                    """UPDATE player_card_design_migrations
                       SET status='failed',error_code=?,updated_at=?
                       WHERE guild_id=? AND user_id=? AND target_version=2""",
                    (
                        type(exc).__name__,
                        utc_now(),
                        interaction.guild_id,
                        interaction.user.id,
                    ),
                )
                await interaction.followup.send(
                    "❌ The design upgrade could not be completed safely. "
                    "Your existing card remains the official card. Staff can retry it.",
                    ephemeral=True,
                )

    async def import_existing_cards(self, guild: discord.Guild, limit: int = 1000) -> tuple[int, int]:
        channel = guild.get_channel(PLAYER_CARD_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            return 0, 0
        imported = 0
        ambiguous = 0
        async for message in channel.history(limit=limit, oldest_first=False):
            images = [
                attachment for attachment in message.attachments
                if (attachment.content_type or "").startswith("image/")
                or attachment.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
            ]
            if not images:
                continue
            owner = None
            member_mentions = [
                guild.get_member(user.id) for user in message.mentions
                if guild.get_member(user.id) is not None
            ]
            if len(member_mentions) == 1:
                owner = member_mentions[0]
            elif isinstance(message.author, discord.Member) and not message.author.bot:
                owner = message.author
            if owner is None:
                ambiguous += 1
                continue
            existing = await self.bot.db.fetchone(
                """SELECT 1 FROM player_profiles
                   WHERE guild_id=? AND user_id=?
                     AND player_card_url IS NOT NULL AND player_card_url<>''""",
                (guild.id, owner.id),
            )
            if existing:
                continue
            await self.bot.db.execute(
                """INSERT INTO player_profiles(
                       guild_id,user_id,rematch_name,player_card_url,
                       card_message_url,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(guild_id,user_id) DO UPDATE SET
                       rematch_name=excluded.rematch_name,
                       player_card_url=excluded.player_card_url,
                       card_message_url=excluded.card_message_url,
                       updated_at=excluded.updated_at""",
                (
                    guild.id,
                    owner.id,
                    owner.display_name,
                    images[0].url,
                    message.jump_url,
                    utc_now(),
                    utc_now(),
                ),
            )
            imported += 1
        return imported, ambiguous

    async def open_form(self, interaction: discord.Interaction,
                        tournament_id: int | None = None,
                        allow_update: bool = False) -> None:
        if (not allow_update and
                await self.has_completed_card(interaction.guild_id, interaction.user.id)):
            await interaction.response.send_message(
                "Your permanent player card has already been created. "
                "Use **View My Card** to open it. Contact staff if a correction is required.",
                ephemeral=True,
            )
            return
        if allow_update:
            available = await self.replacement_available_at(
                interaction.guild_id,
                interaction.user.id,
            )
            if available:
                timestamp = int(available.timestamp())
                await interaction.response.send_message(
                    "Player cards may be remade once every 30 days. "
                    f"You can replace yours <t:{timestamp}:R> on <t:{timestamp}:F>.",
                    ephemeral=True,
                )
                return
        if tournament_id is not None:
            event = await self.bot.db.fetchone(
                "SELECT status FROM tournaments WHERE id=? AND guild_id=?",
                (tournament_id, interaction.guild_id),
            )
            if not event or event["status"] not in ("open", "registration"):
                await interaction.response.send_message(
                    "Registration is closed.",
                    ephemeral=True,
                )
                return
        player_cog = self.bot.get_cog("PlayerCog")
        roles = await player_cog.role_summary(interaction.user) if player_cog else {}
        required = ("position", "ego", "playstyle", "primary_strength")
        invalid = [category for category in required if len(roles.get(category, [])) != 1]
        if invalid:
            embed = discord.Embed(
                title="🧭 Complete Your Four Player Roles",
                description=(
                    "Your card is generated from your Discord roles. Choose exactly one role "
                    "in every category, then return and press the button again."
                ),
                color=discord.Color.orange(),
            )
            labels = {
                "position": "Position — server onboarding",
                "ego": "Ego Profile — server onboarding",
                "playstyle": f"Playstyle — <#{PLAYSTYLE_GUIDE_CHANNEL_ID}>",
                "primary_strength": f"Primary Strength — <#{STRENGTH_GUIDE_CHANNEL_ID}>",
            }
            embed.add_field(
                name="Missing or duplicated",
                value="\n".join(
                    (
                        f"• **{labels[category]}**\n"
                        f"  Detected: "
                        f"{', '.join(roles.get(category, [])) or 'None'}"
                    )
                    for category in invalid
                ),
                inline=False,
            )
            embed.add_field(
                name="✅ What to do",
                value=(
                    "Open the linked role channel and select the reaction whose "
                    "**written label** matches your choice. Emoji appearance alone "
                    "can be misleading. Keep exactly one role in each category."
                ),
                inline=False,
            )
            embed.set_footer(
                text="The bot validates live role names and ignores emoji variations."
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        from cogs.setup import normalize

        access_roles = {
            "Cardholder": next(
                (
                    role for role in interaction.guild.roles
                    if normalize(role.name)
                    in {"cardholder", "player cardholder"}
                ),
                None,
            ),
            "Verified Player": next(
                (
                    role for role in interaction.guild.roles
                    if normalize(role.name) == "verified player"
                ),
                None,
            ),
        }
        missing_access = [
            name for name, role in access_roles.items() if role is None
        ]
        bot_member = interaction.guild.me
        blocked_access = [
            role.name for role in access_roles.values()
            if role
            and (
                not bot_member
                or not bot_member.guild_permissions.manage_roles
                or role >= bot_member.top_role
            )
        ]
        if missing_access or blocked_access:
            problems = []
            if missing_access:
                problems.append("Missing roles: " + ", ".join(missing_access))
            if blocked_access:
                problems.append(
                    "Move Globo above: " + ", ".join(blocked_access)
                )
            await interaction.response.send_message(
                "❌ Player Card publishing is temporarily blocked because I "
                "cannot safely complete the access transition.\n"
                + "\n".join(f"• {problem}" for problem in problems),
                ephemeral=True,
            )
            return
        from cogs.setup import split_role_name
        position = (split_role_name(roles["position"][0])[1] or roles["position"][0]).title()
        playstyle = (split_role_name(roles["playstyle"][0])[1] or roles["playstyle"][0]).title()
        ego = (split_role_name(roles["ego"][0])[1] or roles["ego"][0]).title()
        strength = (
            split_role_name(roles["primary_strength"][0])[1]
            or roles["primary_strength"][0]
        ).title()
        await interaction.response.send_modal(
            UsernameModal(
                self,
                tournament_id,
                position,
                playstyle,
                ego,
                strength,
                allow_update,
            )
        )

    async def _uid(self, guild_id: int, user_id: int) -> str:
        row = await self.bot.db.fetchone("SELECT * FROM player_card_uids WHERE guild_id=? AND user_id=?", (guild_id, user_id))
        if not row:
            record_id = await self.bot.db.execute("INSERT INTO player_card_uids(guild_id,user_id) VALUES(?,?)", (guild_id, user_id))
            code = f"RCC-{record_id:03d}-PF"
            await self.bot.db.execute("UPDATE player_card_uids SET uid_code=? WHERE id=?", (code, record_id))
            return code
        if row["uid_code"]: return row["uid_code"]
        code = f"RCC-{row['id']:03d}-PF"
        await self.bot.db.execute("UPDATE player_card_uids SET uid_code=? WHERE id=?", (code, row["id"]))
        return code

    async def _sync_roles(self, member: discord.Member, selections: dict[str, str]) -> list[str]:
        from cogs.setup import category_for, normalize
        updated=[]
        for category, selected in selections.items():
            choices=[role for role in member.guild.roles if not role.managed and category_for(role.name)==category]
            target=next((role for role in choices if normalize(selected)==normalize(role.name)
                         or normalize(selected) in normalize(role.name)),None)
            if not target:
                continue
            old=[role for role in member.roles if role in choices and role != target]
            try:
                if old: await member.remove_roles(*old,reason="Globo self-service player card")
                if target not in member.roles: await member.add_roles(target,reason="Globo self-service player card")
                updated.append(target.name)
            except discord.Forbidden:
                pass
        return updated

    async def _apply_cardholder_access(
        self,
        member: discord.Member,
    ) -> tuple[list[str], list[str]]:
        from cogs.setup import normalize

        unverified = [
            role for role in member.roles
            if normalize(role.name) in {"unverified", "unverified player"}
        ]
        cardholder = next(
            (role for role in member.guild.roles
             if normalize(role.name) in {"cardholder", "player cardholder"}),
            None,
        )
        verified = next(
            (role for role in member.guild.roles
             if normalize(role.name) == "verified player"),
            None,
        )
        missing = []
        if cardholder is None:
            missing.append("Cardholder")
        if verified is None:
            missing.append("🟢 Verified Player")
        if missing:
            return [], missing

        added = [role for role in (cardholder, verified) if role not in member.roles]
        try:
            if added:
                await member.add_roles(*added, reason="Completed Globo Sports player card")
            if unverified:
                await member.remove_roles(
                    *unverified,
                    reason="Completed Globo Sports player card",
                )
        except discord.Forbidden:
            return [], ["Bot role hierarchy or Manage Roles permission"]
        except discord.HTTPException:
            return [], ["Discord role update failed"]

        changed = [f"+{role.name}" for role in added]
        changed.extend(f"-{role.name}" for role in unverified)
        return changed, []

    async def save_card(
        self,
        interaction: discord.Interaction,
        tournament_id: int | None,
        username: str,
        position: str,
        playstyle: str,
        ego: str,
        strength: str,
        allow_update: bool = False,
        *,
        member: discord.Member | None = None,
        bypass_cooldown: bool = False,
    ) -> str | None:
        card_owner = member or interaction.user
        if (not allow_update and
                await self.has_completed_card(interaction.guild_id, card_owner.id)):
            await interaction.response.send_message(
                "Your permanent player card was already created. "
                "A second card cannot be generated.",
                ephemeral=True,
            )
            return
        if allow_update and not bypass_cooldown:
            available = await self.replacement_available_at(
                interaction.guild_id,
                card_owner.id,
            )
            if available:
                timestamp = int(available.timestamp())
                await interaction.response.send_message(
                    f"You can replace your card <t:{timestamp}:R>.",
                    ephemeral=True,
                )
                return
        player_class = class_from_ego(ego)
        if not player_class:
            await interaction.response.send_message("Ego must be **Free**, **World**, **Self**, or **Restrictive**.", ephemeral=True); return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        previous = await self.bot.db.fetchone(
            "SELECT card_message_url FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, card_owner.id),
        )
        previous_message_url = previous["card_message_url"] if previous else None
        old_message = None
        if allow_update and previous_message_url:
            try:
                parts = previous_message_url.rstrip("/").split("/")
                old_channel = interaction.guild.get_channel(int(parts[-2]))
                if isinstance(old_channel, discord.TextChannel):
                    old_message = await old_channel.fetch_message(int(parts[-1]))
                    me = interaction.guild.me
                    can_delete = (
                        old_message.author.id == interaction.client.user.id
                        or (me is not None and old_channel.permissions_for(me).manage_messages)
                    )
                    if not can_delete:
                        await interaction.followup.send(
                            "Your existing card is linked, but I cannot remove its old post. "
                            "Ask staff to grant **Manage Messages** or replace it for you.",
                            ephemeral=True,
                        )
                        return
            except discord.NotFound:
                # The linked legacy post is already gone, so no duplicate can remain.
                old_message = None
            except (ValueError, discord.Forbidden, discord.HTTPException):
                await interaction.followup.send(
                    "❌ I cannot safely verify or remove the existing gallery card, "
                    "so no replacement was published. Ask staff to repair the linked "
                    "card or grant the bot access to its channel.",
                    ephemeral=True,
                )
                return
        uid = await self._uid(interaction.guild_id, card_owner.id)
        await self.bot.db.execute(
            """INSERT INTO player_profiles(guild_id,user_id,rematch_name,player_card_url,card_message_url,created_at,updated_at)
               VALUES(?,?,?,NULL,NULL,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET rematch_name=excluded.rematch_name,updated_at=excluded.updated_at""",
            (interaction.guild_id, card_owner.id, username, utc_now(), utc_now()))
        updated_roles = await self._sync_roles(card_owner, {
            "position": position, "playstyle": playstyle, "ego": ego, "primary_strength": strength})
        image = await asyncio.to_thread(render_card, {"username": username, "position": position,
            "playstyle": playstyle, "ego": ego, "player_class": player_class, "strength": strength, "uid": uid})
        channel = interaction.guild.get_channel(PLAYER_CARD_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send("Card saved, but the configured player-card channel was not found.", file=discord.File(image, filename=f"{uid}.png"), ephemeral=True); return
        message = await channel.send(content=card_owner.mention, file=discord.File(image, filename=f"{uid}.png"))
        old_removed = False
        if allow_update and old_message is not None:
            try:
                await old_message.delete()
                old_removed = True
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                try:
                    await message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
                await interaction.followup.send(
                    "The old linked card could not be removed, so the replacement was cancelled. "
                    "No second active card was saved.",
                    ephemeral=True,
                )
                return
        await self.bot.db.execute(
            """INSERT INTO player_card_details(guild_id,user_id,position,playstyle,ego,player_class,primary_strength,updated_at)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET position=excluded.position,
               playstyle=excluded.playstyle,ego=excluded.ego,player_class=excluded.player_class,
               primary_strength=excluded.primary_strength,updated_at=excluded.updated_at""",
            (interaction.guild_id, card_owner.id, position, playstyle, ego, player_class, strength, utc_now()))
        image_url = message.attachments[0].url if message.attachments else None
        await self.bot.db.execute(
            """UPDATE player_profiles
               SET player_card_url=?,card_message_url=?,card_design_version=2,
                   updated_at=?
               WHERE guild_id=? AND user_id=?""",
            (
                image_url,
                message.jump_url,
                utc_now(),
                interaction.guild_id,
                card_owner.id,
            ),
        )
        access_changes, access_errors = await self._apply_cardholder_access(
            card_owner,
        )
        registered_for_event = tournament_id is not None and not access_errors
        if registered_for_event:
            await self.bot.db.execute(
                """INSERT INTO registrations(tournament_id,user_id,display_name,status,registered_at,updated_at)
                   VALUES(?,?,?,'registered',?,?) ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                   display_name=excluded.display_name,status='registered',updated_at=excluded.updated_at""",
                (
                    tournament_id,
                    card_owner.id,
                    card_owner.display_name,
                    utc_now(),
                    utc_now(),
                ),
            )
        club_roles = self.bot.get_cog("ClubRolesCog")
        if club_roles:
            await club_roles.sync_member(
                card_owner,
                reason="Completed Globo Sports Player Card",
            )
        event_note = str(tournament_id) if tournament_id is not None else "none"
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "playercard.created",
            f"owner={card_owner.id}; uid={uid}; event={event_note}; "
            f"staff_override={member is not None}",
        )
        role_text = f"\nRoles updated: {', '.join(updated_roles)}" if updated_roles else ""
        if access_changes:
            role_text += f"\nAccess updated: {', '.join(access_changes)}"
        if access_errors:
            role_text += (
                "\n⚠️ Card saved, but access roles need staff attention: "
                + ", ".join(access_errors)
            )
        action = "Registered and your" if registered_for_event else "Your"
        replacement_note = "\n♻️ Your previous gallery card was removed." if old_removed else ""
        await interaction.followup.send(
            f"✅ {action} **{player_class}** player card was published: "
            f"{message.jump_url}{role_text}{replacement_note}",
            ephemeral=True,
        )
        return message.jump_url

    @form.command(name="create", description="Create your permanent Globo player card once.")
    async def create(self, interaction: discord.Interaction):
        await self.open_form(interaction)

    def _role_options(
        self,
        guild: discord.Guild | None,
        category: str,
    ) -> list[tuple[str, discord.Role]]:
        if guild is None:
            return []
        from cogs.setup import category_for, split_role_name

        options: list[tuple[str, discord.Role]] = []
        for role in guild.roles:
            if role.managed or category_for(role.name) != category:
                continue
            label = split_role_name(role.name)[1] or role.name
            options.append((tidy(label), role))
        return sorted(options, key=lambda item: item[0].casefold())

    async def _role_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
        category: str,
    ) -> list[app_commands.Choice[str]]:
        needle = tidy(current).casefold()
        return [
            app_commands.Choice(name=label[:100], value=label[:100])
            for label, _role in self._role_options(interaction.guild, category)
            if not needle or needle in label.casefold()
        ][:25]

    async def _identity_from_member_roles(
        self,
        member: discord.Member,
    ) -> tuple[dict[str, str] | None, list[str], list[discord.Role]]:
        """Return exactly one current Player Card identity value per category.

        This is intentionally strict. Staff rebuilds should repair a single
        player card without guessing when the member has missing or duplicated
        onboarding roles.
        """
        from cogs.setup import normalize, split_role_name

        player_cog = self.bot.get_cog("PlayerCog")
        if player_cog:
            roles_by_category = await player_cog.role_summary(member)
        else:
            roles_by_category = {
                "position": [],
                "ego": [],
                "playstyle": [],
                "primary_strength": [],
            }
            from cogs.setup import category_for

            for role in member.roles:
                if role.is_default() or role.managed:
                    continue
                category = category_for(role.name)
                if category in roles_by_category:
                    roles_by_category[category].append(role.name)

        labels = {
            "position": "Position",
            "ego": "Ego Profile",
            "playstyle": "Playstyle",
            "primary_strength": "Primary Strength",
        }
        resolved: dict[str, str] = {}
        selected_roles: list[discord.Role] = []
        issues: list[str] = []

        for category, label in labels.items():
            raw_values = [
                str(value) for value in roles_by_category.get(category, [])
                if str(value).strip()
            ]
            display_values = [
                tidy(split_role_name(value)[1] or value)
                for value in raw_values
            ]
            if len(display_values) != 1:
                if not display_values:
                    issues.append(f"Missing {label}")
                else:
                    issues.append(
                        f"Multiple {label} roles: " + ", ".join(display_values)
                    )
                continue

            value = display_values[0]
            match = next(
                (
                    (option_label, role)
                    for option_label, role in self._role_options(member.guild, category)
                    if normalize(option_label) == normalize(value)
                    or normalize(role.name) == normalize(raw_values[0])
                    or normalize(option_label) in normalize(raw_values[0])
                    or normalize(value) in normalize(role.name)
                ),
                None,
            )
            if match is None:
                issues.append(f"{label} role is not configured: {value}")
                continue
            resolved[category], role = match
            selected_roles.append(role)

        return (resolved if not issues else None, issues, selected_roles)


    async def _identity_for_staff_rebuild(
        self,
        member: discord.Member,
    ) -> tuple[dict[str, str] | None, list[str], list[discord.Role], str]:
        """Prefer saved structured card details, then fall back to current roles."""
        from cogs.setup import normalize

        row = await self.bot.db.fetchone(
            """SELECT position,playstyle,ego,primary_strength
               FROM player_card_details
               WHERE guild_id=? AND user_id=?""",
            (member.guild.id, member.id),
        )
        if row:
            resolved = {
                "position": tidy(str(row["position"] or "")),
                "playstyle": tidy(str(row["playstyle"] or "")),
                "ego": tidy(str(row["ego"] or "")),
                "primary_strength": tidy(str(row["primary_strength"] or "")),
            }
            missing = [
                key.replace("_", " ").title()
                for key, value in resolved.items()
                if not value or value.casefold() == "legacy card"
            ]
            if not missing and class_from_ego(resolved["ego"]) is not None:
                selected_roles: list[discord.Role] = []
                for category, value in resolved.items():
                    match = next(
                        (
                            role for label, role in self._role_options(
                                member.guild,
                                category,
                            )
                            if normalize(label) == normalize(value)
                            or normalize(value) in normalize(role.name)
                        ),
                        None,
                    )
                    if match is not None:
                        selected_roles.append(match)
                return resolved, [], selected_roles, "saved card details"
            if missing:
                return None, [
                    "Saved card details are incomplete: " + ", ".join(missing)
                ], [], "saved card details"

        resolved, issues, selected_roles = await self._identity_from_member_roles(
            member,
        )
        return resolved, issues, selected_roles, "current roles"

    async def _needs_card_rebuild(
        self,
        guild_id: int,
        user_id: int,
        *,
        include_linked: bool,
    ) -> tuple[bool, str]:
        row = await self.bot.db.fetchone(
            """SELECT card_message_url,player_card_url,card_design_version
               FROM player_profiles
               WHERE guild_id=? AND user_id=?""",
            (guild_id, user_id),
        )
        if row is None:
            return True, "missing linked profile"
        if include_linked:
            return True, "staff requested linked-card refresh"
        if int(row["card_design_version"] or 1) >= 2:
            # A modern card can stay even if an older migration left one of the
            # Discord URL fields blank. Ladder eligibility is based on the
            # structured profile/card details, and rebuilding these repeatedly
            # creates gallery clutter.
            return False, "already modern"
        if not row["card_message_url"]:
            return True, "legacy card missing gallery message link"
        if not row["player_card_url"]:
            return True, "legacy card missing image link"
        return True, "legacy card design"


    @form.command(
        name="force-create-from-roles",
        description="Staff: rebuild one player's card from their current roles.",
    )
    @app_commands.describe(
        player="Discord member receiving the card",
        rematch_name="Exact Rematch/in-game username",
    )
    async def force_create_from_roles(
        self,
        interaction: discord.Interaction,
        player: discord.Member,
        rematch_name: app_commands.Range[str, 1, 28],
    ):
        if not await require_staff(interaction):
            return
        if player.bot:
            await interaction.response.send_message(
                "❌ Player Cards cannot be created for bots.",
                ephemeral=True,
            )
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ This command must be used inside the Globo Sports server.",
                ephemeral=True,
            )
            return

        resolved, issues, selected_roles = await self._identity_from_member_roles(
            player,
        )
        if issues or resolved is None:
            await interaction.response.send_message(
                "❌ I cannot safely rebuild this Player Card from roles yet.\n"
                + "\n".join(f"• {issue}" for issue in issues)
                + "\n\nFix the roles first, or use `/playercard-form force-create` "
                "to enter the four details manually.",
                ephemeral=True,
            )
            return
        if class_from_ego(resolved["ego"]) is None:
            await interaction.response.send_message(
                "❌ That Ego Profile cannot produce a Player Class. "
                "Use Free/World or Self/Restrictive.",
                ephemeral=True,
            )
            return

        bot_member = interaction.guild.me
        blocked = [
            role.name for role in selected_roles
            if (
                bot_member is None
                or not bot_member.guild_permissions.manage_roles
                or role >= bot_member.top_role
            )
        ]
        if blocked:
            await interaction.response.send_message(
                "❌ Move the Globo Sports Bot role above these roles first: "
                + ", ".join(blocked),
                ephemeral=True,
            )
            return

        replacing = await self.has_completed_card(interaction.guild_id, player.id)
        await self.save_card(
            interaction,
            None,
            tidy(str(rematch_name)),
            resolved["position"],
            resolved["playstyle"],
            resolved["ego"],
            resolved["primary_strength"],
            allow_update=replacing,
            member=player,
            bypass_cooldown=True,
        )


    @form.command(
        name="rebuild-linked-cards",
        description="Staff: slowly recreate and link missing/legacy player cards.",
    )
    @app_commands.describe(
        limit="Maximum cards to rebuild in this run. Keep this small.",
        delay_seconds="Seconds to wait between card posts.",
        include_linked="Also replace cards that are already linked and modern.",
    )
    async def rebuild_linked_cards(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1, 15] = 5,
        delay_seconds: app_commands.Range[int, 5, 60] = 12,
        include_linked: bool = False,
    ):
        if not await require_staff(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ This command must be used inside the Globo Sports server.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        bot_member = interaction.guild.me
        rebuilt: list[str] = []
        skipped: list[str] = []
        scanned = 0

        members = sorted(
            [member for member in interaction.guild.members if not member.bot],
            key=lambda member: member.display_name.casefold(),
        )

        for member in members:
            if len(rebuilt) >= int(limit):
                break
            scanned += 1
            needs_rebuild, reason = await self._needs_card_rebuild(
                interaction.guild_id,
                member.id,
                include_linked=include_linked,
            )
            if not needs_rebuild:
                continue

            identity, issues, selected_roles, source = (
                await self._identity_for_staff_rebuild(member)
            )
            if issues or identity is None:
                skipped.append(
                    f"{member.display_name}: " + "; ".join(issues[:2])
                )
                continue

            blocked = [
                role.name for role in selected_roles
                if (
                    bot_member is None
                    or not bot_member.guild_permissions.manage_roles
                    or role >= bot_member.top_role
                )
            ]
            if blocked:
                skipped.append(
                    f"{member.display_name}: bot role is below "
                    + ", ".join(blocked[:3])
                )
                continue

            replacing = await self.has_completed_card(
                interaction.guild_id,
                member.id,
            )
            try:
                url = await self.save_card(
                    interaction,
                    None,
                    tidy(member.display_name)[:28],
                    identity["position"],
                    identity["playstyle"],
                    identity["ego"],
                    identity["primary_strength"],
                    allow_update=replacing,
                    member=member,
                    bypass_cooldown=True,
                )
            except Exception as exc:
                skipped.append(f"{member.display_name}: {type(exc).__name__}")
                continue

            if url:
                rebuilt.append(
                    f"{member.display_name} — {reason} via {source}"
                )
                if len(rebuilt) < int(limit):
                    await asyncio.sleep(int(delay_seconds))
            else:
                skipped.append(f"{member.display_name}: no card URL returned")

        summary = [
            "✅ **Slow Player Card Rebuild Finished**",
            f"Scanned: **{scanned}** member(s)",
            f"Rebuilt this run: **{len(rebuilt)} / {int(limit)}**",
            f"Delay used: **{int(delay_seconds)} seconds**",
        ]
        if rebuilt:
            summary.append("\n**Rebuilt**\n" + "\n".join(
                f"• {item}" for item in rebuilt[:10]
            ))
        if skipped:
            summary.append("\n**Skipped / needs staff fix**\n" + "\n".join(
                f"• {item}" for item in skipped[:10]
            ))
        if len(rebuilt) >= int(limit):
            summary.append(
                "\nRun this command again to continue the next small batch."
            )
        else:
            summary.append("\nNo more rebuildable missing/legacy cards were found.")

        await interaction.followup.send(
            "\n".join(summary)[:1900],
            ephemeral=True,
        )


    @form.command(
        name="force-create",
        description="Staff: create or replace a player's official card immediately.",
    )
    @app_commands.describe(
        player="Discord member receiving the card",
        rematch_name="Exact Rematch/in-game username",
        position="Choose one configured Position",
        ego="Choose one configured Ego Profile",
        playstyle="Choose one configured Playstyle",
        primary_strength="Choose one configured Primary Strength",
    )
    async def force_create(
        self,
        interaction: discord.Interaction,
        player: discord.Member,
        rematch_name: app_commands.Range[str, 1, 28],
        position: str,
        ego: str,
        playstyle: str,
        primary_strength: str,
    ):
        if not await require_staff(interaction):
            return
        if player.bot:
            await interaction.response.send_message(
                "❌ Player Cards cannot be created for bots.",
                ephemeral=True,
            )
            return

        from cogs.setup import normalize

        requested = {
            "position": position,
            "ego": ego,
            "playstyle": playstyle,
            "primary_strength": primary_strength,
        }
        resolved: dict[str, str] = {}
        selected_roles: list[discord.Role] = []
        invalid: list[str] = []
        for category, value in requested.items():
            match = next(
                (
                    (label, role)
                    for label, role in self._role_options(interaction.guild, category)
                    if normalize(label) == normalize(value)
                    or normalize(role.name) == normalize(value)
                ),
                None,
            )
            if match is None:
                invalid.append(category.replace("_", " ").title())
                continue
            resolved[category], role = match
            selected_roles.append(role)

        if invalid:
            await interaction.response.send_message(
                "❌ These selections do not match configured server roles: "
                + ", ".join(invalid)
                + ". Choose the values offered by Discord autocomplete.",
                ephemeral=True,
            )
            return
        if class_from_ego(resolved["ego"]) is None:
            await interaction.response.send_message(
                "❌ That Ego Profile cannot produce a Player Class. "
                "Use Free/World or Self/Restrictive.",
                ephemeral=True,
            )
            return

        bot_member = interaction.guild.me
        blocked = [
            role.name for role in selected_roles
            if (
                bot_member is None
                or not bot_member.guild_permissions.manage_roles
                or role >= bot_member.top_role
            )
        ]
        if blocked:
            await interaction.response.send_message(
                "❌ Move the Globo Sports Bot role above these roles first: "
                + ", ".join(blocked),
                ephemeral=True,
            )
            return

        replacing = await self.has_completed_card(interaction.guild_id, player.id)
        await self.save_card(
            interaction,
            None,
            tidy(str(rematch_name)),
            resolved["position"],
            resolved["playstyle"],
            resolved["ego"],
            resolved["primary_strength"],
            allow_update=replacing,
            member=player,
            bypass_cooldown=True,
        )

    @force_create.autocomplete("position")
    async def force_position_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ):
        return await self._role_autocomplete(interaction, current, "position")

    @force_create.autocomplete("ego")
    async def force_ego_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ):
        return await self._role_autocomplete(interaction, current, "ego")

    @force_create.autocomplete("playstyle")
    async def force_playstyle_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ):
        return await self._role_autocomplete(interaction, current, "playstyle")

    @force_create.autocomplete("primary_strength")
    async def force_strength_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ):
        return await self._role_autocomplete(
            interaction,
            current,
            "primary_strength",
        )

    @form.command(name="template", description="Download the blank Globo player-card template.")
    async def template(self, interaction: discord.Interaction):
        image = await asyncio.to_thread(render_card, None)
        await interaction.response.send_message("Blank reusable player-card template:", file=discord.File(image, filename="globo_playercard_blank.png"), ephemeral=True)

    @form.command(name="options", description="Open the player-role setup directions.")
    async def options(self, interaction: discord.Interaction):
        await self.send_role_help(interaction)

    @form.command(
        name="post-role-selectors",
        description="Verify and publish the permanent Globo identity selectors.",
    )
    async def post_role_selectors(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        reports, blockers = await self.ensure_identity_panels(
            interaction.guild
        )
        self._identity_panels_checked.discard(interaction.guild_id)
        if reports and not blockers:
            self._identity_panels_checked.add(interaction.guild_id)
        embed = discord.Embed(
            title="🛡️ PLAYER IDENTITY SELECTOR PREFLIGHT",
            description=(
                "\n".join(reports) if reports else
                "No selector panels were published."
            ),
            color=(
                discord.Color.green() if not blockers
                else discord.Color.orange()
            ),
        )
        embed.add_field(
            name="Status",
            value=(
                "✅ Both selectors are persistent and production-ready."
                if not blockers
                else "⚠️ Fix the blockers below, then run this command again."
            ),
            inline=False,
        )
        if blockers:
            embed.add_field(
                name="Blockers",
                value="\n".join(f"• {item}" for item in blockers)[:1024],
                inline=False,
            )
        embed.set_footer(
            text="Deployment does not change any existing member roles or cards"
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @form.command(name="import-existing", description="Link existing gallery cards to their Discord owners.")
    async def import_existing(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        imported, ambiguous = await self.import_existing_cards(interaction.guild)
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "playercard.import_existing",
            f"imported={imported}; ambiguous={ambiguous}",
        )
        await interaction.followup.send(
            f"✅ Imported **{imported}** existing player cards.\n"
            f"⚠️ **{ambiguous}** image posts could not be connected automatically "
            "because no single player owner was identifiable.",
            ephemeral=True,
        )

    @form.command(name="sync-access", description="Apply cardholder access to all linked players.")
    async def sync_access(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        rows = await self.bot.db.fetchall(
            """SELECT DISTINCT user_id FROM player_profiles
               WHERE guild_id=? AND player_card_url IS NOT NULL AND player_card_url<>''""",
            (interaction.guild_id,),
        )
        updated = 0
        unavailable = 0
        errors: set[str] = set()
        for row in rows:
            member = interaction.guild.get_member(row["user_id"])
            if member is None:
                unavailable += 1
                continue
            changed, problems = await self._apply_cardholder_access(member)
            if changed:
                updated += 1
            errors.update(problems)
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "playercard.sync_access",
            f"linked={len(rows)}; updated={updated}; unavailable={unavailable}",
        )
        result = (
            f"✅ Checked **{len(rows)}** linked cardholders.\n"
            f"Updated: **{updated}**\n"
            f"Not currently in the server/cache: **{unavailable}**"
        )
        if errors:
            result += "\n⚠️ " + "; ".join(sorted(errors))
        await interaction.followup.send(result, ephemeral=True)

    @form.command(name="post-panel", description="Post the permanent self-service player-card panel.")
    async def post_panel(self, interaction: discord.Interaction):
        if not await require_staff(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.guild.get_channel(PLAYER_CARD_PANEL_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send(
                "The configured player-card channel could not be found.",
                ephemeral=True,
            )
            return
        imported, ambiguous = await self.import_existing_cards(interaction.guild)
        embed = discord.Embed(
            title="🌐 GLOBO SPORTS — PLAYER CARD STUDIO",
            description=(
                "Build your official, permanent Globo Sports identity.\n\n"
                "📍 **Position** and 🧠 **Ego Profile** come from server onboarding.\n"
                "🔥 **Playstyle** comes from the Playstyle role channel.\n"
                "🎯 **Primary Strength** comes from the Primary Strength role channel.\n"
                "⭐ Your **Player Class** is calculated automatically.\n\n"
                f"Read the detailed guides in <#{PLAYSTYLE_GUIDE_CHANNEL_ID}> and "
                f"<#{STRENGTH_GUIDE_CHANNEL_ID}>.\n\n"
                "Choose an action below. Your forms and previews are private.\n\n"
                "🔒 Each player keeps **one active permanent card**.\n"
                "🗓️ A card may be replaced only once every **30 days**."
            ),
            color=discord.Color.from_rgb(96, 67, 180),
        )
        embed.add_field(
            name="New players",
            value="Press **Create My Card** after completing server onboarding.",
            inline=False,
        )
        embed.add_field(
            name="Returning players",
            value=(
                "Press **Recreate in New Design** once to upgrade your legacy "
                "card without changing its UID, identity, rank, or statistics. "
                "Normal detail changes remain limited to once every 30 days."
            ),
            inline=False,
        )
        embed.set_footer(text="Globo Sports • Permanent Player Profiles")
        message = None
        async for candidate in channel.history(limit=100, oldest_first=False):
            if (
                candidate.author.id == interaction.client.user.id
                and candidate.embeds
                and "PLAYER CARD STUDIO" in (candidate.embeds[0].title or "")
            ):
                message = candidate
                break
        if message is None:
            message = await channel.send(embed=embed, view=PlayerCardPanel(self))
            panel_action = "posted"
        else:
            await message.edit(embed=embed, view=PlayerCardPanel(self))
            panel_action = "updated"
        try:
            await message.pin(reason="Permanent Globo Sports player-card panel")
        except (discord.Forbidden, discord.HTTPException):
            pass
        await interaction.followup.send(
            f"✅ Permanent player-card panel {panel_action}: {message.jump_url}\n"
            f"Carried over **{imported}** existing cards; "
            f"**{ambiguous}** image posts need manual owner linking.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot): await bot.add_cog(PlayerCardOnboardingCog(bot))
