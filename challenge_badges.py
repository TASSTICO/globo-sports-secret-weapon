from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


RARITY_ORDER = {
    "common": 1,
    "uncommon": 2,
    "rare": 3,
    "elite": 4,
    "legendary": 5,
    "secret": 6,
}

RARITY_STYLE = {
    "common": ("⚪", 0xB8C0CC),
    "uncommon": ("🟢", 0x57F287),
    "rare": ("🔵", 0x3498DB),
    "elite": ("🟣", 0x9B59B6),
    "legendary": ("🟠", 0xF1C40F),
    "secret": ("🌌", 0x7D3CFF),
}

ANNOUNCED_RARITIES = frozenset({"legendary", "secret"})
LADDER_PLAYERS_PER_GAME = 6


@dataclass(frozen=True, slots=True)
class BadgeDefinition:
    code: str
    name: str
    rarity: str
    emoji: str
    description: str
    criteria: tuple[tuple[str, int], ...]

    @property
    def announce_unlock(self) -> bool:
        return self.rarity in ANNOUNCED_RARITIES

    def qualifies(self, stats: Mapping[str, int]) -> bool:
        return all(int(stats.get(field, 0) or 0) >= minimum for field, minimum in self.criteria)

    def private_unlock_reason(self) -> str:
        labels = {
            "goals": "goals",
            "assists": "assists",
            "interceptions": "interceptions",
            "saves": "saves",
            "mvps": "MVP awards",
        }
        parts = [
            f"at least {minimum} {labels.get(field, field.replace('_', ' '))}"
            for field, minimum in self.criteria
        ]
        if not parts:
            return "Unlocked in an approved ladder game."
        requirement = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + f", and {parts[-1]}"
        return f"Unlocked for recording {requirement} in one approved ladder game."


# Criteria are deliberately kept in server code and staff audit records. Public
# embeds expose only a badge's name, rarity, art, and flavor text.
BADGES: tuple[BadgeDefinition, ...] = (
    BadgeDefinition(
        "first_blood",
        "First Blood",
        "common",
        "⚽",
        "The ladder has taken notice.",
        (("goals", 1),),
    ),
    BadgeDefinition(
        "spotlight",
        "In the Spotlight",
        "common",
        "⭐",
        "A performance worthy of the match spotlight.",
        (("mvps", 1),),
    ),
    BadgeDefinition(
        "brace",
        "Double Impact",
        "uncommon",
        "⚡",
        "Two decisive strikes changed the match.",
        (("goals", 2),),
    ),
    BadgeDefinition(
        "provider",
        "Playmaker",
        "uncommon",
        "🎯",
        "Created chances that teammates could not ignore.",
        (("assists", 2),),
    ),
    BadgeDefinition(
        "sentinel",
        "Sentinel",
        "uncommon",
        "🛡️",
        "Controlled the danger before it developed.",
        (("interceptions", 8),),
    ),
    BadgeDefinition(
        "safe_hands",
        "Safe Hands",
        "uncommon",
        "🧤",
        "Protected the goal when the pressure arrived.",
        (("saves", 3),),
    ),
    BadgeDefinition(
        "hat_trick",
        "Hat Trick",
        "rare",
        "🎩",
        "A signature scoring performance.",
        (("goals", 3),),
    ),
    BadgeDefinition(
        "midfield_lock",
        "Midfield Lock",
        "rare",
        "🔒",
        "Closed every route through the center.",
        (("interceptions", 12),),
    ),
    BadgeDefinition(
        "shot_stopper",
        "Clutch Keeper",
        "rare",
        "🚫",
        "Turned relentless pressure into nothing.",
        (("saves", 5),),
    ),
    BadgeDefinition(
        "all_action",
        "All-Action Engine",
        "rare",
        "🌪️",
        "Influenced every phase of the game.",
        (("goals", 1), ("assists", 1), ("interceptions", 8)),
    ),
    BadgeDefinition(
        "four_goal_force",
        "Four-Goal Force",
        "elite",
        "💥",
        "A scoring display that overwhelmed the opposition.",
        (("goals", 4),),
    ),
    BadgeDefinition(
        "master_creator",
        "Master Creator",
        "elite",
        "🧠",
        "Saw and delivered passes others could not.",
        (("assists", 3),),
    ),
    BadgeDefinition(
        "iron_wall",
        "Wall",
        "elite",
        "🏰",
        "Nothing crossed the line without a fight.",
        (("interceptions", 16),),
    ),
    BadgeDefinition(
        "guardian",
        "Last Guardian",
        "elite",
        "🪽",
        "Carried the final line of defense.",
        (("saves", 7),),
    ),
    BadgeDefinition(
        "five_star_finisher",
        "Five-Star Finisher",
        "legendary",
        "🌟",
        "A legendary scoring performance entered club history.",
        (("goals", 5),),
    ),
    BadgeDefinition(
        "fortress",
        "The Fortress",
        "legendary",
        "🏯",
        "An entire attack disappeared at the gate.",
        (("interceptions", 20),),
    ),
    BadgeDefinition(
        "miracle_worker",
        "Miracle Worker",
        "legendary",
        "✨",
        "Saved the impossible and kept saving.",
        (("saves", 10),),
    ),
    BadgeDefinition(
        "clean_sweep",
        "Clean Sweep",
        "elite",
        "🧹",
        "A complete Best-of-3 shutout left no doubt.",
        (("mvps", 1), ("interceptions", 10)),
    ),
    BadgeDefinition(
        "captains_choice",
        "Captain’s Choice",
        "rare",
        "🎖️",
        "The performance teammates remember when the match ends.",
        (("mvps", 1), ("assists", 1)),
    ),
    BadgeDefinition(
        "event_mvp",
        "Event MVP",
        "legendary",
        "🌟",
        "The lights found the same player again and again.",
        (("mvps", 1), ("goals", 2), ("assists", 1)),
    ),
    BadgeDefinition(
        "total_dominion",
        "Total Dominion",
        "secret",
        "👑",
        "A performance spoken about long after the final whistle.",
        (("goals", 3), ("assists", 2), ("interceptions", 12)),
    ),
)

BADGES_BY_CODE = {badge.code: badge for badge in BADGES}


def earned_badges(stats: Mapping[str, int]) -> tuple[BadgeDefinition, ...]:
    """Return all badges earned by one approved individual-game stat line."""
    return tuple(
        sorted(
            (badge for badge in BADGES if badge.qualifies(stats)),
            key=lambda badge: (RARITY_ORDER[badge.rarity], badge.name.casefold()),
        )
    )
