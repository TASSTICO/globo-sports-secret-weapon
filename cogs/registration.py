from __future__ import annotations

import asyncio
import discord
from discord import app_commands
from discord.ext import commands

from checks import require_staff, serialized
from database import utc_now


class RegistrationView(discord.ui.View):
    def __init__(self, cog: "RegistrationCog", tournament_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.tournament_id = tournament_id
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.custom_id = f"{item.custom_id}:{tournament_id}"

    @discord.ui.button(label="Register", emoji="✅", style=discord.ButtonStyle.success, custom_id="globo:reg:join")
    async def register(self, interaction: discord.Interaction, button: discord.ui.Button):
        onboarding = interaction.client.get_cog("PlayerCardOnboardingCog")
        if onboarding and not await onboarding.has_completed_card(
            interaction.guild_id,
            interaction.user.id,
        ):
            await onboarding.open_form(interaction, self.tournament_id)
        else:
            await self.cog.register_user(interaction, self.tournament_id)

    @discord.ui.button(label="Withdraw", emoji="❌", style=discord.ButtonStyle.danger, custom_id="globo:reg:withdraw")
    async def withdraw(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.withdraw_user(interaction, self.tournament_id)


class RegistrationCog(commands.Cog):
    registration = app_commands.Group(name="registration", description="Player registration.")

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._registration_lock = asyncio.Lock()

    async def cog_load(self):
        rows = await self.bot.db.fetchall("SELECT * FROM panels WHERE panel_type='registration'")
        for row in rows:
            self.bot.add_view(RegistrationView(self, row["tournament_id"]), message_id=row["message_id"])

    @serialized("_registration_lock")
    async def register_user(self, interaction: discord.Interaction, tournament_id: int):
        onboarding = self.bot.get_cog("PlayerCardOnboardingCog")
        if (
            onboarding
            and not await onboarding.require_competition_eligibility(interaction)
        ):
            return
        event = await self.bot.db.fetchone(
            "SELECT * FROM tournaments WHERE id=? AND guild_id=?",
            (tournament_id, interaction.guild_id),
        )
        if not event or event["status"] != "open":
            await interaction.response.send_message("🔒 Registration is closed.", ephemeral=True)
            return
        mode_limits = {"1v1": 1, "3v3": 3, "5v5": 5}
        starter_capacity = event["max_teams"] * mode_limits.get(event["mode"].lower(), 5)
        active = await self.bot.db.fetchone(
            "SELECT COUNT(*) AS total FROM registrations "
            "WHERE tournament_id=? AND status='registered' AND user_id<>?",
            (tournament_id, interaction.user.id),
        )
        status = "registered" if active["total"] < starter_capacity else "substitute"
        player_cog = self.bot.get_cog("PlayerCog")
        position = await player_cog.registered_position(interaction.user) if player_cog else None
        if not position:
            await interaction.response.send_message(
                "Choose exactly one Position role before registering.",
                ephemeral=True,
            )
            return
        await self.bot.db.execute(
            """
            INSERT INTO registrations(tournament_id,user_id,display_name,status,registered_at,updated_at)
            VALUES(?,?,?,?,?,?)
            ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                display_name=excluded.display_name,status=excluded.status,updated_at=excluded.updated_at
            """,
            (tournament_id, interaction.user.id, interaction.user.display_name, status, utc_now(), utc_now()),
        )
        if status == "substitute":
            await self.bot.db.execute(
                """INSERT INTO replacement_queue(guild_id,tournament_id,user_id,display_name,
                   preferred_positions,note,status,joined_at,updated_at)
                   VALUES(?,?,?,?,?,'Automatic signup overflow','waiting',?,?)
                   ON CONFLICT(tournament_id,user_id) DO UPDATE SET
                   display_name=excluded.display_name,preferred_positions=excluded.preferred_positions,
                   note=excluded.note,status='waiting',updated_at=excluded.updated_at""",
                (interaction.guild_id, tournament_id, interaction.user.id,
                 interaction.user.display_name, position, utc_now(), utc_now()),
            )
            queue_number = await self.bot.db.fetchone(
                """SELECT COUNT(*) AS total FROM replacement_queue
                   WHERE tournament_id=? AND status='waiting' AND joined_at<=(
                     SELECT joined_at FROM replacement_queue WHERE tournament_id=? AND user_id=?
                   )""",
                (tournament_id, tournament_id, interaction.user.id),
            )
            await interaction.response.send_message(
                f"🟡 Starter capacity is full. You are substitute **#{queue_number['total']}**.\n"
                "You can back out at any time with the **Withdraw** button.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message("✅ Registered as a starter.", ephemeral=True)

    async def withdraw_user(self, interaction: discord.Interaction, tournament_id: int):
        roster = await self.bot.db.fetchone(
            "SELECT id FROM roster_members WHERE tournament_id=? AND user_id=?",
            (tournament_id, interaction.user.id),
        )
        if roster:
            replacement_cog = self.bot.get_cog("ReplacementCog")
            if replacement_cog:
                await replacement_cog.offer_backout_spot(interaction, tournament_id)
        await self.bot.db.execute(
            "UPDATE registrations SET status='withdrawn',updated_at=? "
            "WHERE tournament_id=? AND user_id=?",
            (utc_now(), tournament_id, interaction.user.id),
        )
        await self.bot.db.execute(
            "UPDATE replacement_queue SET status='withdrawn',updated_at=? "
            "WHERE tournament_id=? AND user_id=?",
            (utc_now(), tournament_id, interaction.user.id),
        )
        await interaction.response.send_message(
            "❌ You withdrew. If you held a roster spot, the substitute process has started.",
            ephemeral=True,
        )

    @registration.command(name="post", description="Post registration buttons.")
    async def post(self, interaction: discord.Interaction, tournament_id: int, channel: discord.TextChannel):
        if not await require_staff(interaction):
            return
        message = await channel.send(
            embed=discord.Embed(title="🏆 EVENT REGISTRATION", description="Use the buttons below.", color=discord.Color.green()),
            view=RegistrationView(self, tournament_id),
        )
        await self.bot.db.execute(
            """
            INSERT INTO panels(tournament_id,panel_type,channel_id,message_id)
            VALUES(?,'registration',?,?)
            ON CONFLICT(tournament_id,panel_type) DO UPDATE SET channel_id=excluded.channel_id,message_id=excluded.message_id
            """,
            (tournament_id, channel.id, message.id),
        )
        await interaction.response.send_message(f"✅ Posted in {channel.mention}.", ephemeral=True)

    @registration.command(name="report", description="Show registered players.")
    async def report(self, interaction: discord.Interaction, tournament_id: int):
        rows = await self.bot.db.fetchall(
            "SELECT * FROM registrations WHERE tournament_id=? ORDER BY registered_at",
            (tournament_id,),
        )
        await interaction.response.send_message(
            "\n".join(
                f"{'✅ Starter' if row['status'] == 'registered' else '🟡 Substitute' if row['status'] == 'substitute' else '❌ Withdrawn'} "
                f"<@{row['user_id']}>"
                for row in rows
            ) or "None",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(RegistrationCog(bot))
