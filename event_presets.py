from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EventPreset:
    key: str
    name: str
    mode: str
    format: str
    min_entrants: int
    preferred_entrants: int
    max_entrants: int
    min_teams: int
    preferred_teams: int
    max_teams: int
    starters: int
    substitutes: int
    nights: int
    group_best_of: int
    semifinal_best_of: int
    final_best_of: int


EVENT_PRESETS: dict[str, EventPreset] = {
    "1v1": EventPreset(
        "1v1", "1v1 Tournament", "1v1", "single_elimination",
        8, 16, 32, 8, 16, 32, 1, 0, 1, 3, 3, 5,
    ),
    "3v3_byot": EventPreset(
        "3v3_byot", "3v3 Bring Your Own Team", "3v3", "hybrid",
        12, 24, 64, 4, 8, 16, 3, 1, 1, 3, 3, 5,
    ),
    "5v5_draft": EventPreset(
        "5v5_draft", "5v5 Draft League", "5v5", "draft",
        20, 40, 80, 8, 8, 8, 5, 0, 4, 3, 5, 5,
    ),
    "5v5_rush": EventPreset(
        "5v5_rush", "5v5 Rematch Rush Cup", "5v5", "hybrid",
        20, 30, 48, 4, 6, 8, 5, 1, 1, 1, 3, 3,
    ),
}


def preset_for(key: str) -> EventPreset:
    normalized = key.strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "1v1_tournament": "1v1",
        "3v3": "3v3_byot",
        "draft": "5v5_draft",
        "snake": "5v5_draft",
        "snake_draft": "5v5_draft",
        "5v5_snake": "5v5_draft",
        "5v5_snake_4_team": "5v5_draft",
        "rush": "5v5_rush",
        "rematch_rush": "5v5_rush",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in EVENT_PRESETS:
        raise ValueError(
            "Unknown preset. Use: 1v1, 3v3_byot, 5v5_draft, or 5v5_rush."
        )
    return EVENT_PRESETS[normalized]


def required_game_sheets(best_of: int) -> int:
    if best_of < 1 or best_of % 2 == 0:
        raise ValueError("Best-of must be a positive odd number.")
    return best_of // 2 + 1
