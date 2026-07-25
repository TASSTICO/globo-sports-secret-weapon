from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now
from server_architecture import channel_id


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
    "Conductor": "Controls tempo and coordinates the entire team.",
    "Link": "Connects defense, midfield, and attack efficiently.",
    "Visionary": "Sees creative opportunities before they develop.",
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
    "Shot Stopping": "Prevents goals through reactions and technique.",
    "Goalkeeping": "Complete goalkeeper command and fundamentals.",
    "Communication": "Improves team organization through clear calls.",
    "Creating Space": "Opens useful areas for teammates and attacks.",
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
    from PIL import Image, ImageDraw, ImageFont

    template = Path(__file__).resolve().parent.parent / "assets" / "playercard_template.png"
    image = Image.open(template).convert("RGB")
    draw = ImageDraw.Draw(image)
    background = (9, 16, 39)
    # Retain the original artwork and icons, but redraw the complete text
    # area. Clearing only sample values damaged colons and caused new values
    # to collide with labels on longer player details.
    regions = [
        (610, 77, 818, 113),
        (112, 143, 810, 199),
        (112, 201, 810, 257),
        (112, 258, 810, 314),
        (112, 315, 810, 371),
        (112, 372, 810, 428),
        (112, 429, 810, 488),
    ]
    for region in regions:
        draw.rectangle(region, fill=background)
    if values:
        regular_path = Path("C:/Windows/Fonts/arial.ttf")
        bold_path = Path("C:/Windows/Fonts/arialbd.ttf")

        def font(path: Path, size: int):
            return (
                ImageFont.truetype(str(path), size)
                if path.exists()
                else ImageFont.load_default()
            )

        def fitted_font(text: str, max_width: int, start: int = 32):
            size = start
            selected = font(regular_path, size)
            while size > 21 and draw.textbbox((0, 0), text, font=selected)[2] > max_width:
                size -= 1
                selected = font(regular_path, size)
            return selected

        label_font = font(bold_path, 31)
        label_color = (245, 243, 247)
        value_color = (220, 216, 226)
        rows = [
            ("Username:", values["username"], 151),
            ("Primary Position:", values["position"], 209),
            ("Archetype:", values["playstyle"], 266),
            ("Ego Profile:", values["ego"], 323),
            ("Player Class:", values["player_class"], 380),
            ("Primary Strength:", values["strength"], 437),
        ]
        for label, raw_value, y in rows:
            clean_value = tidy(str(raw_value))[:40]
            draw.text((120, y), label, fill=label_color, font=label_font)
            label_box = draw.textbbox((120, y), label, font=label_font)
            value_x = label_box[2] + 12
            available = max(80, 802 - value_x)
            value_font = fitted_font(clean_value, available)
            draw.text(
                (value_x, y + 1),
                clean_value,
                fill=value_color,
                font=value_font,
            )

        uid_text = f"UID: {tidy(values['uid'])}"
        uid_font = fitted_font(uid_text, 198, start=19)
        uid_box = draw.textbbox((0, 0), uid_text, font=uid_font)
        draw.text(
            (808 - uid_box[2], 84),
            uid_text,
            fill=(174, 168, 181),
            font=uid_font,
        )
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
            url=f"https://discord.com/channels/1513600555690234030/{PLAYSTYLE_GUIDE_CHANNEL_ID}",
            row=1,
        ))
        self.add_item(discord.ui.Button(
            label="Strength Guide",
            emoji="🎯",
            style=discord.ButtonStyle.link,
            url=f"https://discord.com/channels/1513600555690234030/{STRENGTH_GUIDE_CHANNEL_ID}",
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
        label="Role Setup Help",
        emoji="🧭",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:playercard:options",
    )
    async def options(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.send_role_help(interaction)


class PlayerCardOnboardingCog(commands.Cog):
    form = app_commands.Group(name="playercard-form", description="Self-service Globo player cards.")

    def __init__(self, bot: commands.Bot): self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_view(PlayerCardPanel(self))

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

    async def save_card(self, interaction: discord.Interaction, tournament_id: int | None, username: str,
                        position: str, playstyle: str, ego: str, strength: str,
                        allow_update: bool = False) -> None:
        if (not allow_update and
                await self.has_completed_card(interaction.guild_id, interaction.user.id)):
            await interaction.response.send_message(
                "Your permanent player card was already created. "
                "A second card cannot be generated.",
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
                    f"You can replace your card <t:{timestamp}:R>.",
                    ephemeral=True,
                )
                return
        player_class = class_from_ego(ego)
        if not player_class:
            await interaction.response.send_message("Ego must be **Free**, **World**, **Self**, or **Restrictive**.", ephemeral=True); return
        await interaction.response.defer(ephemeral=True, thinking=True)
        previous = await self.bot.db.fetchone(
            "SELECT card_message_url FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, interaction.user.id),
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
            except (ValueError, discord.NotFound, discord.Forbidden, discord.HTTPException):
                old_message = None
        uid = await self._uid(interaction.guild_id, interaction.user.id)
        if tournament_id is not None:
            await self.bot.db.execute(
                """INSERT INTO registrations(tournament_id,user_id,display_name,status,registered_at,updated_at)
                   VALUES(?,?,?,'registered',?,?) ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                   display_name=excluded.display_name,status='registered',updated_at=excluded.updated_at""",
                (tournament_id, interaction.user.id, interaction.user.display_name, utc_now(), utc_now()))
        await self.bot.db.execute(
            """INSERT INTO player_profiles(guild_id,user_id,rematch_name,player_card_url,card_message_url,created_at,updated_at)
               VALUES(?,?,?,NULL,NULL,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET rematch_name=excluded.rematch_name,updated_at=excluded.updated_at""",
            (interaction.guild_id, interaction.user.id, username, utc_now(), utc_now()))
        updated_roles = await self._sync_roles(interaction.user, {
            "position": position, "playstyle": playstyle, "ego": ego, "primary_strength": strength})
        image = await asyncio.to_thread(render_card, {"username": username, "position": position,
            "playstyle": playstyle, "ego": ego, "player_class": player_class, "strength": strength, "uid": uid})
        channel = interaction.guild.get_channel(PLAYER_CARD_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send("Card saved, but the configured player-card channel was not found.", file=discord.File(image, filename=f"{uid}.png"), ephemeral=True); return
        message = await channel.send(content=interaction.user.mention, file=discord.File(image, filename=f"{uid}.png"))
        old_removed = False
        if allow_update and old_message is not None:
            try:
                await old_message.delete(reason="Replaced by updated permanent player card")
                old_removed = True
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                try:
                    await message.delete(reason="Old player card could not be removed")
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
            (interaction.guild_id, interaction.user.id, position, playstyle, ego, player_class, strength, utc_now()))
        image_url = message.attachments[0].url if message.attachments else None
        await self.bot.db.execute("UPDATE player_profiles SET player_card_url=?,card_message_url=?,updated_at=? WHERE guild_id=? AND user_id=?",
                                  (image_url, message.jump_url, utc_now(), interaction.guild_id, interaction.user.id))
        access_changes, access_errors = await self._apply_cardholder_access(
            interaction.user,
        )
        club_roles = self.bot.get_cog("ClubRolesCog")
        if club_roles:
            await club_roles.sync_member(
                interaction.user,
                reason="Completed Globo Sports Player Card",
            )
        event_note = str(tournament_id) if tournament_id is not None else "none"
        await self.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "playercard.created",
            f"uid={uid}; event={event_note}",
        )
        role_text = f"\nRoles updated: {', '.join(updated_roles)}" if updated_roles else ""
        if access_changes:
            role_text += f"\nAccess updated: {', '.join(access_changes)}"
        if access_errors:
            role_text += (
                "\n⚠️ Card saved, but access roles need staff attention: "
                + ", ".join(access_errors)
            )
        action = "Registered and your" if tournament_id is not None else "Your"
        replacement_note = "\n♻️ Your previous gallery card was removed." if old_removed else ""
        await interaction.followup.send(
            f"✅ {action} **{player_class}** player card was published: "
            f"{message.jump_url}{role_text}{replacement_note}",
            ephemeral=True,
        )

    @form.command(name="create", description="Create your permanent Globo player card once.")
    async def create(self, interaction: discord.Interaction):
        await self.open_form(interaction)

    @form.command(name="template", description="Download the blank Globo player-card template.")
    async def template(self, interaction: discord.Interaction):
        image = await asyncio.to_thread(render_card, None)
        await interaction.response.send_message("Blank reusable player-card template:", file=discord.File(image, filename="globo_playercard_blank.png"), ephemeral=True)

    @form.command(name="options", description="Open the player-role setup directions.")
    async def options(self, interaction: discord.Interaction):
        await self.send_role_help(interaction)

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
            value="View it anytime, or replace it once every 30 days.",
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
