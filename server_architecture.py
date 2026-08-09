"""Canonical Globo Sports Discord information architecture.

This module is the single source of truth for permanent Globo channel routes.
Event-created channels and message IDs remain database-backed.
"""

from __future__ import annotations

from dataclasses import dataclass


GLOBO_GUILD_ID = 1513600555690234030


@dataclass(frozen=True, slots=True)
class ChannelRoute:
    key: str
    name: str
    channel_id: int
    audience: str
    purpose: str

    @property
    def mention(self) -> str:
        return f"<#{self.channel_id}>"

    @property
    def url(self) -> str:
        return (
            f"https://discord.com/channels/"
            f"{GLOBO_GUILD_ID}/{self.channel_id}"
        )


CHANNELS = {
    "announcements": ChannelRoute(
        "announcements",
        "📢┃ANNOUNCEMENTS",
        1513600556134961375,
        "everyone",
        "Official club announcements and scheduled community votes.",
    ),
    "player_cards": ChannelRoute(
        "player_cards",
        "🎴┃PLAYER-CARDS",
        1520762933699936436,
        "verified",
        "Permanent published player-card gallery.",
    ),
    "player_card_studio": ChannelRoute(
        "player_card_studio",
        "🪪┃PLAYER-CARD-STUDIO",
        1528147529022312499,
        "everyone",
        "Canonical card creation, viewing, and controlled updates.",
    ),
    "playstyle_guide": ChannelRoute(
        "playstyle_guide",
        "⚽┃PLAYSTYLE",
        1520604097336574055,
        "everyone",
        "Read-only playstyle definitions and role selection.",
    ),
    "strength_guide": ChannelRoute(
        "strength_guide",
        "💪┃PRIMARY-STRENGTH",
        1522807902275108914,
        "everyone",
        "Read-only strength definitions and role selection.",
    ),
    "event_calendar": ChannelRoute(
        "event_calendar",
        "📅┃EVENT-CALENDAR",
        1525251813933318347,
        "verified",
        "Canonical registration, check-in, kickoff, and window dates.",
    ),
    "group_up": ChannelRoute(
        "group_up",
        "📣┃GROUP-UP",
        1520968430163857448,
        "verified",
        "Opt-in player matchmaking.",
    ),
    "clubhouse": ChannelRoute(
        "clubhouse",
        "💬┃CLUBHOUSE",
        1520519462565052607,
        "verified",
        "General club conversation.",
    ),
    "rankings": ChannelRoute(
        "rankings",
        "🏆┃OFFICIAL-TOP-25",
        1521700548758470706,
        "verified",
        "Only authoritative public Top 25 ranking board.",
    ),
    "challenge_center": ChannelRoute(
        "challenge_center",
        "⚔️┃LADDER-CHALLENGES",
        1530642908640841861,
        "verified",
        "Visual action center for ladder challenge interactions.",
    ),
    "competition_rules": ChannelRoute(
        "competition_rules",
        "📘┃COMPETITION-RULES",
        1530642964773339138,
        "verified",
        "The single authoritative Top 25 and Ladder ruleset.",
    ),
    "tournament_performance": ChannelRoute(
        "tournament_performance",
        "📊┃PLAYER-PERFORMANCE",
        1531120535491186870,
        "verified",
        "Gallery forum for approved tournament performance datasets.",
    ),
    "rankings_library": ChannelRoute(
        "rankings_library",
        "🏆┃TOP-25-RANKINGS-ARCHIVE",
        1531121758256631838,
        "verified",
        "Gallery forum for official ranking documents and archived datasets.",
    ),
    "live_match_center": ChannelRoute(
        "live_match_center",
        "🔴┃LIVE-MATCH-CENTER",
        1530009798299488317,
        "verified",
        "Canonical public live event state.",
    ),
    "submit_results": ChannelRoute(
        "submit_results",
        "📸┃SUBMIT-RESULTS",
        1521700607340187791,
        "competitor",
        "Screenshot-only evidence intake.",
    ),
    "commissioner_review": ChannelRoute(
        "commissioner_review",
        "📥┃MATCH-REVIEW",
        1529995504354853075,
        "event_staff",
        "One consolidated approval ticket per Best-of-3 series.",
    ),
    "staff_feed": ChannelRoute(
        "staff_feed",
        "📋┃AUDIT-LOG",
        1528147371811147857,
        "staff",
        "Operational audit and exception routing.",
    ),
}

CHANNEL_ALIASES = {
    # Match Passports are staff operational records, never public live-board
    # messages. They may still be published manually by staff when needed.
    "match_passports": "commissioner_review",
}


def channel(key: str) -> ChannelRoute:
    """Return a permanent channel route or fail loudly during development."""
    key = CHANNEL_ALIASES.get(key, key)
    try:
        return CHANNELS[key]
    except KeyError as exc:
        raise KeyError(f"Unknown canonical Globo channel route: {key}") from exc


def channel_id(key: str) -> int:
    return channel(key).channel_id


def channel_mention(key: str) -> str:
    return channel(key).mention


def channel_url(key: str, *, message_id: int | None = None) -> str:
    base = channel(key).url
    return f"{base}/{message_id}" if message_id else base
