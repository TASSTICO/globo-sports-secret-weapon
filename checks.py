from __future__ import annotations

from enum import IntEnum
from functools import wraps

import discord


def serialized(lock_attribute: str):
    """Run a sensitive interaction only once at a time in this bot process."""
    def decorator(function):
        @wraps(function)
        async def guarded(self, *args, **kwargs):
            async with getattr(self, lock_attribute):
                return await function(self, *args, **kwargs)

        return guarded

    return decorator


class AccessLevel(IntEnum):
    PUBLIC = 0
    PLAYER = 10
    ROSTERED = 20
    CAPTAIN = 30
    STAFF = 40
    COMMISSIONER = 50
    OWNER = 60


SETTING_KEYS = {
    AccessLevel.PLAYER: "player_role_id",
    AccessLevel.CAPTAIN: "captain_role_id",
    AccessLevel.STAFF: "staff_role_id",
    AccessLevel.COMMISSIONER: "commissioner_role_id",
}


async def send_denied(
    interaction: discord.Interaction,
    message: str,
) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                message,
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                message,
                ephemeral=True,
            )
    except discord.HTTPException:
        pass


async def configured_role_id(
    interaction: discord.Interaction,
    key: str,
) -> int | None:
    if (
        not interaction.guild_id
        or not hasattr(interaction.client, "db")
    ):
        return None

    value = await interaction.client.db.get_setting(
        interaction.guild_id,
        key,
    )
    return int(value) if value else None


def has_role_id(
    member: discord.Member,
    role_id: int | None,
) -> bool:
    return bool(
        role_id
        and any(role.id == role_id for role in member.roles)
    )


async def member_access_level(
    interaction: discord.Interaction,
) -> AccessLevel:
    member = interaction.user

    if not isinstance(member, discord.Member):
        return AccessLevel.PUBLIC

    if interaction.guild and member.id == interaction.guild.owner_id:
        return AccessLevel.OWNER

    if member.guild_permissions.administrator:
        return AccessLevel.OWNER

    commissioner_role_id = await configured_role_id(
        interaction,
        "commissioner_role_id",
    )
    if (
        member.guild_permissions.manage_guild
        or has_role_id(member, commissioner_role_id)
    ):
        return AccessLevel.COMMISSIONER

    staff_role_id = await configured_role_id(
        interaction,
        "staff_role_id",
    )
    if has_role_id(member, staff_role_id):
        return AccessLevel.STAFF

    captain_role_id = await configured_role_id(
        interaction,
        "captain_role_id",
    )
    if has_role_id(member, captain_role_id):
        return AccessLevel.CAPTAIN

    player_role_id = await configured_role_id(
        interaction,
        "player_role_id",
    )
    if has_role_id(member, player_role_id):
        return AccessLevel.PLAYER

    # Any real server member is still a player-level user for
    # public profile, schedule, standings, and availability tools.
    return AccessLevel.PLAYER


async def require_level(
    interaction: discord.Interaction,
    required: AccessLevel,
    denial_message: str | None = None,
) -> bool:
    current = await member_access_level(interaction)

    if current >= required:
        return True

    await send_denied(
        interaction,
        denial_message
        or (
            f"❌ This command requires **{required.name.title()}** "
            "access or higher."
        ),
    )
    return False


async def require_player(
    interaction: discord.Interaction,
) -> bool:
    if not isinstance(interaction.user, discord.Member):
        await send_denied(
            interaction,
            "❌ This command must be used inside the Globo server.",
        )
        return False

    return True


async def roster_entry(
    interaction: discord.Interaction,
    tournament_id: int,
    user_id: int | None = None,
):
    user_id = user_id or interaction.user.id

    return await interaction.client.db.fetchone(
        """
        SELECT *
        FROM roster_members
        WHERE tournament_id=?
          AND user_id=?
        LIMIT 1
        """,
        (
            tournament_id,
            user_id,
        ),
    )


async def require_rostered(
    interaction: discord.Interaction,
    tournament_id: int,
) -> bool:
    if await require_staff(interaction, silent=True):
        return True

    row = await roster_entry(
        interaction,
        tournament_id,
    )

    if row:
        return True

    await send_denied(
        interaction,
        "❌ You are not on an active roster for this tournament.",
    )
    return False


async def captain_team(
    interaction: discord.Interaction,
    tournament_id: int,
):
    return await interaction.client.db.fetchone(
        """
        SELECT *
        FROM teams
        WHERE tournament_id=?
          AND captain_id=?
        LIMIT 1
        """,
        (
            tournament_id,
            interaction.user.id,
        ),
    )


async def require_captain(
    interaction: discord.Interaction,
    tournament_id: int,
) -> bool:
    if await require_staff(interaction, silent=True):
        return True

    team = await captain_team(
        interaction,
        tournament_id,
    )

    if team:
        return True

    await send_denied(
        interaction,
        "❌ This command is limited to that event's captains and staff.",
    )
    return False


async def require_match_participant(
    interaction: discord.Interaction,
    match_id: int,
) -> bool:
    if await require_staff(interaction, silent=True):
        return True

    match = await interaction.client.db.fetchone(
        """
        SELECT *
        FROM matches
        WHERE id=?
        """,
        (match_id,),
    )

    if not match:
        await send_denied(
            interaction,
            "❌ Match not found.",
        )
        return False

    roster = await interaction.client.db.fetchone(
        """
        SELECT *
        FROM roster_members
        WHERE tournament_id=?
          AND user_id=?
          AND team_id IN (?,?)
        LIMIT 1
        """,
        (
            match["tournament_id"],
            interaction.user.id,
            match["team1_id"],
            match["team2_id"],
        ),
    )

    if roster:
        return True

    await send_denied(
        interaction,
        "❌ Only players in this match, captains, or staff may report it.",
    )
    return False


async def require_staff(
    interaction: discord.Interaction,
    *,
    silent: bool = False,
) -> bool:
    current = await member_access_level(interaction)

    if current >= AccessLevel.STAFF:
        return True

    if not silent:
        await send_denied(
            interaction,
            "❌ You need the configured Staff role or higher.",
        )
    return False


async def require_commissioner(
    interaction: discord.Interaction,
) -> bool:
    return await require_level(
        interaction,
        AccessLevel.COMMISSIONER,
        "❌ Commissioner access is required.",
    )


async def require_owner(
    interaction: discord.Interaction,
) -> bool:
    return await require_level(
        interaction,
        AccessLevel.OWNER,
        "❌ Server Owner or Administrator access is required.",
    )
