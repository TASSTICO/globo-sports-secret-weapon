from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff
from database import utc_now


class PlayerCardCog(commands.Cog):
    playercard = app_commands.Group(
        name="playercard",
        description="Publish, link, replace, and retrieve player cards.",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @playercard.command(name="link", description="Link an existing card to a player.")
    async def link(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        rematch_name: str,
        card_url: str,
        message_url: str | None = None,
    ) -> None:
        if not await require_staff(interaction):
            return
        await self.bot.db.execute(
            '''
            INSERT INTO player_profiles(
                guild_id,user_id,rematch_name,player_card_url,
                card_message_url,created_at,updated_at
            )
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(guild_id,user_id) DO UPDATE SET
                rematch_name=excluded.rematch_name,
                player_card_url=excluded.player_card_url,
                card_message_url=excluded.card_message_url,
                updated_at=excluded.updated_at
            ''',
            (
                interaction.guild_id,
                member.id,
                rematch_name,
                card_url,
                message_url,
                utc_now(),
                utc_now(),
            ),
        )
        await interaction.response.send_message(
            f"✅ Player card linked to {member.mention}.",
            ephemeral=True,
        )

    @playercard.command(name="publish", description="Publish and link an official uploaded card.")
    async def publish(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        rematch_name: str,
        card_image: discord.Attachment,
        channel: discord.TextChannel,
    ) -> None:
        if not await require_staff(interaction):
            return
        if not (card_image.content_type and card_image.content_type.startswith("image/")):
            await interaction.response.send_message("❌ Upload an image file.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        file = await card_image.to_file(filename=f"{member.id}_playercard.png")
        embed = discord.Embed(
            title=f"🌐 GLOBO SPORTS PLAYER CARD — {rematch_name}",
            description=f"Discord: {member.mention}",
            color=discord.Color.blurple(),
        )
        embed.set_image(url=f"attachment://{file.filename}")
        message = await channel.send(embed=embed, file=file)
        image_url = message.attachments[0].url if message.attachments else card_image.url
        await self.bot.db.execute(
            '''
            INSERT INTO player_profiles(
                guild_id,user_id,rematch_name,player_card_url,
                card_message_url,created_at,updated_at
            )
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(guild_id,user_id) DO UPDATE SET
                rematch_name=excluded.rematch_name,
                player_card_url=excluded.player_card_url,
                card_message_url=excluded.card_message_url,
                updated_at=excluded.updated_at
            ''',
            (
                interaction.guild_id,
                member.id,
                rematch_name,
                image_url,
                message.jump_url,
                utc_now(),
                utc_now(),
            ),
        )
        await interaction.followup.send(
            f"✅ Official card published: {message.jump_url}",
            ephemeral=True,
        )

    @playercard.command(name="lookup", description="Open a player's linked card.")
    async def lookup(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        profile = await self.bot.db.fetchone(
            "SELECT * FROM player_profiles WHERE guild_id=? AND user_id=?",
            (interaction.guild_id, member.id),
        )
        if not profile or not profile["player_card_url"]:
            await interaction.response.send_message("❌ No card is linked.", ephemeral=True)
            return
        embed = discord.Embed(
            title=f"🪪 {profile['rematch_name'] or member.display_name}",
            color=discord.Color.blurple(),
        )
        embed.set_image(url=profile["player_card_url"])
        if profile["card_message_url"]:
            embed.add_field(
                name="Original Post",
                value=f"[Open in Discord]({profile['card_message_url']})",
                inline=False,
            )
        # Lookup previews are temporary; the permanent gallery post and
        # database link are not changed or deleted.
        await interaction.response.send_message(embed=embed, delete_after=120)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(PlayerCardCog(bot))
