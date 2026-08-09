from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from checks import require_commissioner
from database import utc_now


DEPARTMENTS = {
    "matchday": ("🤝", "Matchday Assistant"),
    "stats": ("📊", "Stats Verification"),
    "promotion": ("📣", "Promotion Team"),
}

DEPARTMENT_STAFF_ROLES = {
    "matchday": ("🤝", "MATCHDAY STAFF"),
    "stats": ("📊", "STATS VERIFICATION TEAM"),
    "promotion": ("📣", "PROMOTION TEAM"),
}

VOLUNTEER_FORUM_ID = 1530720839388106824


def dangerous_permissions(role: discord.Role) -> list[str]:
    permissions = role.permissions
    checks = {
        "Administrator": permissions.administrator,
        "Ban Members": permissions.ban_members,
        "Kick Members": permissions.kick_members,
        "Timeout Members": permissions.moderate_members,
        "Mute Members": permissions.mute_members,
        "Deafen Members": permissions.deafen_members,
        "Manage Roles": permissions.manage_roles,
        "Manage Server": permissions.manage_guild,
        "Manage Channels": permissions.manage_channels,
        "Manage Webhooks": permissions.manage_webhooks,
    }
    return [name for name, enabled in checks.items() if enabled]


class VolunteerApplicationModal(discord.ui.Modal):
    motivation = discord.ui.TextInput(
        label="Why would you like to help?",
        style=discord.TextStyle.paragraph,
        min_length=20,
        max_length=700,
    )
    timezone = discord.ui.TextInput(
        label="Timezone",
        placeholder="Example: Eastern / EST",
        max_length=80,
    )
    availability = discord.ui.TextInput(
        label="Usual availability",
        placeholder="Days, times, and events per month",
        style=discord.TextStyle.paragraph,
        max_length=400,
    )
    conflict_answer = discord.ui.TextInput(
        label="A friend disputes a ruling—what do you do?",
        style=discord.TextStyle.paragraph,
        min_length=15,
        max_length=500,
    )

    def __init__(self, cog: "StaffRecruitmentCog", department: str):
        emoji, label = DEPARTMENTS[department]
        super().__init__(title=f"{emoji} Apply — {label}")
        self.cog = cog
        self.department = department

    async def on_submit(self, interaction: discord.Interaction):
        existing = await self.cog.bot.db.fetchone(
            """SELECT id,status FROM volunteer_applications
               WHERE guild_id=? AND user_id=?
               AND status IN ('pending','trial')""",
            (interaction.guild_id, interaction.user.id),
        )
        if existing:
            await interaction.response.send_message(
                f"You already have an active **{existing['status']}** application "
                f"(#{existing['id']}).", ephemeral=True,
            )
            return
        application_id = await self.cog.bot.db.execute(
            """INSERT INTO volunteer_applications(
               guild_id,user_id,department,motivation,timezone,availability,
               conflict_answer,status,created_at)
               VALUES(?,?,?,?,?,?,?,'pending',?)""",
            (
                interaction.guild_id,
                interaction.user.id,
                self.department,
                str(self.motivation),
                str(self.timezone),
                str(self.availability),
                str(self.conflict_answer),
                utc_now(),
            ),
        )
        await self.cog.bot.db.execute(
            """INSERT INTO volunteer_staff_actions(
               application_id,actor_id,action,details,created_at)
               VALUES(?,?,'submitted','',?)""",
            (application_id, interaction.user.id, utc_now()),
        )
        await self.cog.post_review(interaction.guild, application_id)
        await interaction.response.send_message(
            "✅ Your private application was submitted. Staff will contact you "
            "after review. No permissions are granted automatically.",
            ephemeral=True,
        )


class RecruitmentPanel(discord.ui.View):
    def __init__(self, cog: "StaffRecruitmentCog"):
        super().__init__(timeout=None)
        self.cog = cog

    async def open_application(
        self, interaction: discord.Interaction, department: str
    ):
        try:
            modal = VolunteerApplicationModal(self.cog, department)
            await interaction.response.send_modal(modal)
        except (ValueError, TypeError, discord.HTTPException) as exc:
            if interaction.response.is_done():
                await interaction.followup.send(
                    f"❌ The application form could not open: `{exc}`",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"❌ The application form could not open: `{exc}`",
                    ephemeral=True,
                )

    @discord.ui.button(
        label="Matchday Assistant",
        emoji="🤝",
        style=discord.ButtonStyle.primary,
        custom_id="globo:volunteer:apply:matchday",
    )
    async def matchday(self, interaction: discord.Interaction, _):
        await self.open_application(interaction, "matchday")

    @discord.ui.button(
        label="Stats Verification",
        emoji="📊",
        style=discord.ButtonStyle.success,
        custom_id="globo:volunteer:apply:stats",
    )
    async def stats(self, interaction: discord.Interaction, _):
        await self.open_application(interaction, "stats")

    @discord.ui.button(
        label="Promotion Team",
        emoji="📣",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:volunteer:apply:promotion",
    )
    async def promotion(self, interaction: discord.Interaction, _):
        await self.open_application(interaction, "promotion")


class ApplicationReviewView(discord.ui.View):
    def __init__(self, cog: "StaffRecruitmentCog", application_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.application_id = application_id
        for item in self.children:
            if item.custom_id:
                item.custom_id = f"{item.custom_id}:{application_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await require_commissioner(interaction)

    async def decide(
        self, interaction: discord.Interaction, status: str, action: str
    ):
        row = await self.cog.bot.db.fetchone(
            "SELECT * FROM volunteer_applications WHERE id=?",
            (self.application_id,),
        )
        if not row or row["status"] != "pending":
            await interaction.response.send_message(
                "This application was already decided.", ephemeral=True
            )
            return
        role = None
        member = interaction.guild.get_member(row["user_id"])
        if status == "trial":
            role_text = await self.cog.bot.db.get_setting(
                interaction.guild_id, "crew_trial_role_id"
            )
            role = interaction.guild.get_role(int(role_text)) if role_text else None
            if not member or not role:
                await interaction.response.send_message(
                    "Trial approval is blocked because the applicant or configured "
                    "Crew Trial role is unavailable.",
                    ephemeral=True,
                )
                return
            unsafe = dangerous_permissions(role)
            if unsafe:
                await interaction.response.send_message(
                    "Trial approval is blocked because the role now has unsafe "
                    "permissions: " + ", ".join(unsafe),
                    ephemeral=True,
                )
                return
        trial_expires = (
            (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
            if status == "trial" else None
        )
        if status == "trial" and member and role:
            try:
                await member.add_roles(
                    role, reason=f"Volunteer trial application #{self.application_id}"
                )
            except discord.HTTPException:
                await interaction.response.send_message(
                    "Discord rejected the role assignment. The application remains "
                    "pending; check the bot role hierarchy.",
                    ephemeral=True,
                )
                return
        await self.cog.bot.db.execute(
            """UPDATE volunteer_applications
               SET status=?,reviewed_by=?,reviewed_at=?,trial_expires_at=?
               WHERE id=?""",
            (
                status, interaction.user.id, utc_now(), trial_expires,
                self.application_id,
            ),
        )
        await self.cog.bot.db.execute(
            """INSERT INTO volunteer_staff_actions(
               application_id,actor_id,action,details,created_at)
               VALUES(?,?,?,?,?)""",
            (self.application_id, interaction.user.id, action, "", utc_now()),
        )
        await self.cog.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            f"volunteer.{action}",
            f"application={self.application_id};user={row['user_id']}",
        )
        embed = interaction.message.embeds[0]
        embed.color = (
            discord.Color.green() if status == "trial" else discord.Color.red()
        )
        embed.add_field(
            name="Decision",
            value=f"**{status.upper()}** by {interaction.user.mention}",
            inline=False,
        )
        if status == "trial":
            next_view: discord.ui.View = TrialManagementView(
                self.cog, self.application_id
            )
            self.cog.bot.add_view(next_view)
        else:
            for item in self.children:
                item.disabled = True
            next_view = self
        await interaction.response.edit_message(embed=embed, view=next_view)
        applicant = interaction.guild.get_member(row["user_id"])
        if applicant:
            try:
                message = (
                    "🌱 Your Globo Sports volunteer application was approved for a "
                    "supervised 30-day Crew Trial. This role does not include moderation "
                    "or competitive decision powers."
                    if status == "trial"
                    else "Thank you for applying to help Globo Sports. We are not moving "
                    "forward with this application right now. You remain fully welcome "
                    "as a member and player."
                )
                await self.cog.bot.db.send_player_dm(applicant, message)
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label="Approve 30-Day Trial",
        emoji="🌱",
        style=discord.ButtonStyle.success,
        custom_id="globo:volunteer:review:trial",
    )
    async def approve(self, interaction: discord.Interaction, _):
        await self.decide(interaction, "trial", "trial_approved")

    @discord.ui.button(
        label="Decline Privately",
        emoji="✖️",
        style=discord.ButtonStyle.danger,
        custom_id="globo:volunteer:review:decline",
    )
    async def decline(self, interaction: discord.Interaction, _):
        await self.decide(interaction, "declined", "declined")


class TrialManagementView(discord.ui.View):
    def __init__(self, cog: "StaffRecruitmentCog", application_id: int):
        super().__init__(timeout=None)
        self.cog = cog
        self.application_id = application_id
        for item in self.children:
            if item.custom_id:
                item.custom_id = f"{item.custom_id}:{application_id}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await require_commissioner(interaction)

    async def _application(self):
        return await self.cog.bot.db.fetchone(
            "SELECT * FROM volunteer_applications WHERE id=?",
            (self.application_id,),
        )

    async def _finish_message(
        self,
        interaction: discord.Interaction,
        *,
        title: str,
        value: str,
        color: discord.Color,
        disable_all: bool,
    ):
        embed = interaction.message.embeds[0]
        embed.color = color
        embed.add_field(name=title, value=value, inline=False)
        if disable_all:
            for item in self.children:
                item.disabled = True
        await interaction.edit_original_response(embed=embed, view=self)

    @discord.ui.button(
        label="Promote to Staff",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="globo:volunteer:trial:promote",
    )
    async def promote(self, interaction: discord.Interaction, _):
        await interaction.response.defer(ephemeral=False)
        row = await self._application()
        if not row or row["status"] != "trial":
            await interaction.followup.send(
                "This trial is no longer active.", ephemeral=True
            )
            return
        member = interaction.guild.get_member(row["user_id"])
        if not member:
            await interaction.followup.send(
                "The applicant is no longer available in this server.",
                ephemeral=True,
            )
            return
        staff_role, error = await self.cog.ensure_department_staff_role(
            interaction.guild, row["department"]
        )
        if error:
            await interaction.followup.send(f"❌ {error}", ephemeral=True)
            return
        unsafe = dangerous_permissions(staff_role)
        if unsafe:
            await interaction.followup.send(
                "Promotion is blocked because the department role has unsafe "
                "permissions: " + ", ".join(unsafe),
                ephemeral=True,
            )
            return
        trial_text = await self.cog.bot.db.get_setting(
            interaction.guild_id, "crew_trial_role_id"
        )
        trial_role = (
            interaction.guild.get_role(int(trial_text)) if trial_text else None
        )
        try:
            await member.add_roles(
                staff_role,
                reason=f"Volunteer application #{self.application_id} promoted",
            )
            if trial_role and trial_role in member.roles:
                await member.remove_roles(
                    trial_role,
                    reason=f"Volunteer application #{self.application_id} completed",
                )
        except discord.HTTPException:
            await interaction.followup.send(
                "Discord rejected the role update. Check that the bot role is "
                "above both volunteer roles, then try again.",
                ephemeral=True,
            )
            return
        await self.cog.bot.db.execute(
            """UPDATE volunteer_applications
               SET status='staff',reviewed_by=?,reviewed_at=?,
                   trial_expires_at=NULL
               WHERE id=? AND status='trial'""",
            (interaction.user.id, utc_now(), self.application_id),
        )
        await self.cog.bot.db.execute(
            """INSERT INTO volunteer_staff_actions(
               application_id,actor_id,action,details,created_at)
               VALUES(?,?,'promoted_to_staff',?,?)""",
            (
                self.application_id,
                interaction.user.id,
                f"role_id={staff_role.id}",
                utc_now(),
            ),
        )
        await self.cog.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "volunteer.promoted_to_staff",
            f"application={self.application_id};user={row['user_id']};"
            f"role={staff_role.id}",
        )
        await self._finish_message(
            interaction,
            title="✅ Final Trial Decision",
            value=(
                f"**PROMOTED** by {interaction.user.mention}\n"
                f"Department role: {staff_role.mention}\n"
                "The temporary Crew Trial role was removed."
            ),
            color=discord.Color.green(),
            disable_all=True,
        )
        try:
            await self.bot.db.send_player_dm(
                member,
                f"✅ Your Globo Sports trial is complete. You were promoted to "
                f"**{staff_role.name}**. This volunteer role does not grant timeout, "
                "mute, kick, ban, or administrator permissions."
            )
        except discord.HTTPException:
            pass

    @discord.ui.button(
        label="Let Trial Expire",
        emoji="⏳",
        style=discord.ButtonStyle.secondary,
        custom_id="globo:volunteer:trial:expire",
    )
    async def let_expire(self, interaction: discord.Interaction, button):
        await interaction.response.defer(ephemeral=False)
        row = await self._application()
        if not row or row["status"] != "trial":
            await interaction.followup.send(
                "This trial is no longer active.", ephemeral=True
            )
            return
        button.disabled = True
        expires = row["trial_expires_at"] or "the scheduled 30-day deadline"
        await self.cog.bot.db.execute(
            """INSERT INTO volunteer_staff_actions(
               application_id,actor_id,action,details,created_at)
               VALUES(?,?,'trial_allowed_to_expire',?,?)""",
            (self.application_id, interaction.user.id, str(expires), utc_now()),
        )
        await self.cog.bot.db.audit(
            interaction.guild_id,
            interaction.user.id,
            "volunteer.trial_allowed_to_expire",
            f"application={self.application_id};user={row['user_id']}",
        )
        await self._finish_message(
            interaction,
            title="⏳ Trial Expiration Selected",
            value=(
                f"Selected by {interaction.user.mention}.\n"
                f"Scheduled expiry: `{expires}`\n"
                "The applicant keeps Crew Trial access until automatic expiration. "
                "**Promote to Staff** remains available until then."
            ),
            color=discord.Color.orange(),
            disable_all=False,
        )


class StaffRecruitmentCog(commands.Cog):
    staff_recruitment = app_commands.Group(
        name="staff-recruitment",
        description="Safe volunteer recruitment and supervised trials.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.expire_trials.start()

    def cog_unload(self):
        self.expire_trials.cancel()

    async def cog_load(self):
        self.bot.add_view(RecruitmentPanel(self))
        rows = await self.bot.db.fetchall(
            "SELECT id FROM volunteer_applications WHERE status='pending'"
        )
        for row in rows:
            self.bot.add_view(ApplicationReviewView(self, row["id"]))
        trial_rows = await self.bot.db.fetchall(
            """SELECT id,guild_id,review_thread_id,review_message_id
               FROM volunteer_applications WHERE status='trial'"""
        )
        for row in trial_rows:
            view = TrialManagementView(self, row["id"])
            self.bot.add_view(view)
            guild = self.bot.get_guild(row["guild_id"])
            if not guild or not row["review_thread_id"]:
                continue
            thread = guild.get_thread(row["review_thread_id"])
            if not thread:
                try:
                    fetched = await guild.fetch_channel(row["review_thread_id"])
                except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                    fetched = None
                thread = fetched if isinstance(fetched, discord.Thread) else None
            if not thread or not row["review_message_id"]:
                continue
            try:
                message = await thread.fetch_message(row["review_message_id"])
                await message.edit(view=view)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                pass

    @tasks.loop(minutes=10)
    async def expire_trials(self):
        try:
            await self._expire_trials_tick()
        except Exception:
            logging.exception(
                "Volunteer trial expiry failed; it will retry next cycle."
            )

    async def _expire_trials_tick(self):
        rows = await self.bot.db.fetchall(
            """SELECT * FROM volunteer_applications
               WHERE status='trial' AND trial_expires_at IS NOT NULL
               AND trial_expires_at<=?""",
            (utc_now(),),
        )
        for row in rows:
            guild = self.bot.get_guild(row["guild_id"])
            role_text = await self.bot.db.get_setting(
                row["guild_id"], "crew_trial_role_id"
            )
            member = guild.get_member(row["user_id"]) if guild else None
            role = guild.get_role(int(role_text)) if guild and role_text else None
            if member and role:
                try:
                    await member.remove_roles(
                        role, reason=f"Volunteer trial #{row['id']} expired"
                    )
                except discord.HTTPException:
                    continue
            await self.bot.db.execute(
                """UPDATE volunteer_applications SET status='trial_expired'
                   WHERE id=? AND status='trial'""",
                (row["id"],),
            )
            await self.bot.db.execute(
                """INSERT INTO volunteer_staff_actions(
                   application_id,actor_id,action,details,created_at)
                   VALUES(?,0,'trial_expired','Automatic 30-day expiry',?)""",
                (row["id"], utc_now()),
            )

    @expire_trials.before_loop
    async def before_expire_trials(self):
        await self.bot.wait_until_ready()

    async def post_review(self, guild: discord.Guild, application_id: int):
        row = await self.bot.db.fetchone(
            "SELECT * FROM volunteer_applications WHERE id=?", (application_id,)
        )
        channel_text = await self.bot.db.get_setting(
            guild.id, "volunteer_review_channel_id"
        )
        channel = guild.get_channel(int(channel_text)) if channel_text else None
        if not row or not isinstance(channel, discord.ForumChannel):
            return
        emoji, department = DEPARTMENTS[row["department"]]
        embed = discord.Embed(
            title=f"{emoji} Volunteer Application #{application_id}",
            description=f"Applicant: <@{row['user_id']}>\nDepartment: **{department}**",
            color=discord.Color.orange(),
        )
        embed.add_field(name="Motivation", value=row["motivation"], inline=False)
        embed.add_field(name="Timezone", value=row["timezone"], inline=True)
        embed.add_field(name="Availability", value=row["availability"], inline=False)
        embed.add_field(
            name="Conflict-of-Interest Answer",
            value=row["conflict_answer"],
            inline=False,
        )
        embed.set_footer(
            text="Approval grants only the configured Crew Trial role · No admin power"
        )
        department_tag = department.casefold()
        tags = [
            tag for tag in channel.available_tags
            if (
                "new" in tag.name.casefold()
                or department_tag.split()[0] in tag.name.casefold()
            )
        ][:2]
        created = await channel.create_thread(
            name=(
                f"{emoji} {guild.get_member(row['user_id']).display_name if guild.get_member(row['user_id']) else row['user_id']}"
                f" — {department}"
            )[:100],
            embed=embed,
            view=ApplicationReviewView(self, application_id),
            applied_tags=tags,
        )
        await self.bot.db.execute(
            """UPDATE volunteer_applications
               SET review_thread_id=?,review_message_id=? WHERE id=?""",
            (created.thread.id, created.message.id, application_id),
        )

    async def ensure_trial_role(
        self, guild: discord.Guild
    ) -> tuple[discord.Role | None, str | None]:
        bot_member = guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            return None, (
                "I need **Manage Roles** to create `🌱 CREW TRIAL`. "
                "Enable that permission for the Globo Sports Bot role."
            )
        role = discord.utils.find(
            lambda item: item.name == "🌱 CREW TRIAL", guild.roles
        )
        try:
            if role:
                role = await role.edit(
                    permissions=discord.Permissions.none(),
                    hoist=False,
                    mentionable=False,
                    reason="Secure Globo Sports Crew Trial permissions",
                )
            else:
                role = await guild.create_role(
                    name="🌱 CREW TRIAL",
                    permissions=discord.Permissions.none(),
                    colour=discord.Colour.from_rgb(91, 135, 122),
                    hoist=False,
                    mentionable=False,
                    reason="Globo Sports supervised volunteer program",
                )
        except discord.Forbidden:
            return None, (
                "Discord denied role creation. Give the Globo Sports Bot "
                "**Manage Roles** and place its role above staff trial roles."
            )
        except discord.HTTPException as exc:
            return None, f"Discord could not create the role: {exc}"
        await self.bot.db.set_setting(
            guild.id, "crew_trial_role_id", str(role.id)
        )
        return role, None

    async def ensure_department_staff_role(
        self, guild: discord.Guild, department: str
    ) -> tuple[discord.Role | None, str | None]:
        definition = DEPARTMENT_STAFF_ROLES.get(department)
        if not definition:
            return None, "This application has an unknown department."
        bot_member = guild.me
        if not bot_member or not bot_member.guild_permissions.manage_roles:
            return None, "The bot needs **Manage Roles** to promote this applicant."
        emoji, label = definition
        role_name = f"{emoji} {label}"
        role = discord.utils.find(lambda item: item.name == role_name, guild.roles)
        try:
            if role:
                unsafe = dangerous_permissions(role)
                if unsafe:
                    return None, (
                        f"`{role_name}` has unsafe permissions: "
                        + ", ".join(unsafe)
                    )
            else:
                role = await guild.create_role(
                    name=role_name,
                    permissions=discord.Permissions.none(),
                    colour=discord.Colour.from_rgb(68, 118, 147),
                    hoist=False,
                    mentionable=False,
                    reason="Safe Globo Sports volunteer department role",
                )
        except discord.Forbidden:
            return None, (
                "Discord denied the role update. Put the Globo Sports Bot role "
                "above volunteer roles."
            )
        except discord.HTTPException as exc:
            return None, f"Discord could not prepare the department role: {exc}"
        return role, None

    @staff_recruitment.command(
        name="create-trial-role",
        description="Create or repair the safe Crew Trial role.",
    )
    async def create_trial_role(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        role, error = await self.ensure_trial_role(interaction.guild)
        if error:
            await interaction.followup.send(f"❌ {error}", ephemeral=True)
            return
        await interaction.followup.send(
            f"✅ {role.mention} is ready with zero moderation permissions.",
            ephemeral=True,
        )

    @staff_recruitment.command(
        name="setup",
        description="Configure the private forum and create a safe Crew Trial role.",
    )
    async def setup(
        self,
        interaction: discord.Interaction,
    ):
        if not await require_commissioner(interaction):
            return
        forum_id = VOLUNTEER_FORUM_ID
        review_channel = interaction.guild.get_channel(forum_id)
        if not isinstance(review_channel, discord.ForumChannel):
            try:
                fetched = await interaction.guild.fetch_channel(forum_id)
            except (discord.Forbidden, discord.NotFound, discord.HTTPException):
                fetched = None
            review_channel = (
                fetched if isinstance(fetched, discord.ForumChannel) else None
            )
        if not review_channel:
            await interaction.response.send_message(
                "❌ I cannot access that forum. Confirm the ID and give the Globo "
                "Sports Bot **View Channel**, **Send Messages**, and "
                "**Create Posts** access in the private forum.",
                ephemeral=True,
            )
            return
        bot_member = interaction.guild.me
        forum_permissions = review_channel.permissions_for(bot_member)
        required_permissions = {
            "View Channel": forum_permissions.view_channel,
            "Send Messages": forum_permissions.send_messages,
            "Create Posts": forum_permissions.create_public_threads,
            "Send Messages in Posts": forum_permissions.send_messages_in_threads,
            "Embed Links": forum_permissions.embed_links,
            "Read Message History": forum_permissions.read_message_history,
        }
        missing_permissions = [
            name for name, enabled in required_permissions.items() if not enabled
        ]
        if missing_permissions:
            await interaction.response.send_message(
                "❌ I found the volunteer forum, but the Globo Sports Bot is "
                "missing:\n• " + "\n• ".join(missing_permissions),
                ephemeral=True,
            )
            return
        trial_role, role_error = await self.ensure_trial_role(interaction.guild)
        if role_error:
            await interaction.response.send_message(
                f"❌ {role_error}", ephemeral=True
            )
            return
        dangerous = dangerous_permissions(trial_role)
        if dangerous:
            await interaction.response.send_message(
                "❌ The Crew Trial role is unsafe and was rejected.\n"
                "Remove these permissions first: " + ", ".join(dangerous),
                ephemeral=True,
            )
            return
        await self.bot.db.set_setting(
            interaction.guild_id, "volunteer_review_channel_id", str(forum_id)
        )
        await self.bot.db.set_setting(
            interaction.guild_id, "crew_trial_role_id", str(trial_role.id)
        )
        await interaction.response.send_message(
            f"✅ Applications route privately to {review_channel.mention}.\n"
            f"Approved applicants receive only {trial_role.mention}.",
            ephemeral=True,
        )

    @staff_recruitment.command(
        name="post",
        description="Post the official volunteer recruitment panel here.",
    )
    async def post(self, interaction: discord.Interaction):
        if not await require_commissioner(interaction):
            return
        embed = discord.Embed(
            title="⚽ HELP BUILD THE FUTURE OF GLOBO SPORTS",
            description=(
                "Globo Sports is expanding, and we’re inviting passionate community "
                "members to help deliver organized, accurate, and exciting competitive "
                "Rematch events.\n\n**No previous experience is required.** We value "
                "reliability, fairness, enthusiasm, and a willingness to learn."
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="🤝 Matchday Assistant",
            value=(
                "Guide players, support check-ins, organize match progression, "
                "flag missing evidence, and calmly escalate problems."
            ),
            inline=False,
        )
        embed.add_field(
            name="📊 Stats Verification",
            value=(
                "Compare screenshots with extracted statistics, identify mistakes, "
                "and protect the accuracy of official leaderboards."
            ),
            inline=False,
        )
        embed.add_field(
            name="📣 Promotion Team",
            value=(
                "Create hype, prepare approved announcements and recaps, and help "
                "introduce new players and teams to Globo Sports."
            ),
            inline=False,
        )
        embed.add_field(
            name="🌱 How Joining Works",
            value=(
                "1. Choose a department below\n"
                "2. Submit a private application\n"
                "3. Complete a supervised 30-day trial and training rehearsal\n"
                "4. Earn department access after staff approval"
            ),
            inline=False,
        )
        embed.add_field(
            name="🔐 Fairness & Player Protection",
            value=(
                "Volunteers receive only the access required for their assignment. "
                "Staff roles never provide competitive advantages. Volunteers cannot "
                "review decisions involving themselves, their team, or their opponents."
            ),
            inline=False,
        )
        embed.set_footer(
            text="Globo Sports · Build the club · Protect the competition · Support the players"
        )
        await interaction.response.send_message(
            embed=embed, view=RecruitmentPanel(self)
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(StaffRecruitmentCog(bot))
