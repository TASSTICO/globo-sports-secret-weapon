from __future__ import annotations


class GloboPalette:
    """Canonical Discord colors for Globo's street-football identity."""

    NAVY = 0x091027
    PURPLE = 0x7A5AF8
    GOLD = 0xF1C40F
    GREEN = 0x2ECC71
    ORANGE = 0xF39C12
    RED = 0xE74C3C
    GREY = 0x586069


PUBLIC_STATES = {
    "provisional": {
        "icon": "🟡",
        "label": "PROVISIONAL",
        "color": GloboPalette.ORANGE,
        "meaning": "Evidence or staff approval remains incomplete.",
    },
    "evidence_complete": {
        "icon": "🔵",
        "label": "EVIDENCE COMPLETE",
        "color": GloboPalette.PURPLE,
        "meaning": "Every required game sheet is present.",
    },
    "official": {
        "icon": "🟢",
        "label": "OFFICIAL",
        "color": GloboPalette.GREEN,
        "meaning": "Staff approved and published from the authoritative record.",
    },
    "archived": {
        "icon": "⚫",
        "label": "ARCHIVED",
        "color": GloboPalette.GREY,
        "meaning": "Completed evidence is preserved for staff reference.",
    },
}


TEAM_STYLES = {
    "A": ("🟥", 0xE74C3C),
    "B": ("🟦", 0x3498DB),
    "C": ("🟨", 0xF1C40F),
    "D": ("🟩", 0x2ECC71),
    "E": ("🟪", 0x9B59B6),
    "F": ("🟧", 0xE67E22),
}


def rank_badge(rank_number: int | None) -> str:
    """Return one consistent, high-visibility Discord rank badge."""
    if rank_number is None:
        return "⚪ **UNRANKED**"
    icons = {1: "🥇", 2: "🥈", 3: "🥉"}
    icon = icons.get(rank_number, "🏆")
    return f"{icon} **RANK #{rank_number:02d}**"


def public_status(state: str) -> str:
    """Return an accessible icon plus written status label."""
    style = PUBLIC_STATES.get(state, PUBLIC_STATES["provisional"])
    return f"{style['icon']} **{style['label']}**"


def public_status_color(state: str) -> int:
    """Return the canonical embed color for a public workflow state."""
    return int(
        PUBLIC_STATES.get(state, PUBLIC_STATES["provisional"])["color"]
    )


def public_status_explanation(state: str) -> str:
    style = PUBLIC_STATES.get(state, PUBLIC_STATES["provisional"])
    return f"{public_status(state)} — {style['meaning']}"


def globo_title(section: str, *, icon: str = "🌐") -> str:
    """Create one consistent badge-like public title."""
    cleaned = " ".join(section.strip().split()).upper()
    return f"{icon} GLOBO SPORTS — {cleaned}"


def globo_footer(
    detail: str | None = None,
    *,
    automated: bool = False,
) -> str:
    pieces = ["Globo Sports"]
    if detail:
        pieces.append(" ".join(detail.strip().split()))
    if automated:
        pieces.append("Updates automatically after staff approval")
    return " • ".join(pieces)


def progress_bar(completed: int, total: int, *, width: int = 10) -> str:
    """Produce a compact text-labelled progress bar safe for mobile Discord."""
    if total <= 0:
        return "⬛" * max(width, 1) + " **0/0**"
    width = max(width, 1)
    completed = max(0, min(completed, total))
    blocks = round((completed / total) * width)
    return (
        ("🟩" * blocks)
        + ("⬛" * (width - blocks))
        + f" **{completed}/{total}**"
    )


def discord_channel_link(
    guild_id: int,
    channel_id: int,
    label: str,
    *,
    message_id: int | None = None,
) -> str:
    """Return a stable Markdown hot link with a readable label."""
    destination = (
        f"https://discord.com/channels/{guild_id}/{channel_id}"
        + (f"/{message_id}" if message_id else "")
    )
    return f"[{label}]({destination})"


def team_style(team_letter: str) -> tuple[str, int]:
    return TEAM_STYLES.get(
        team_letter.strip().upper(),
        ("⬜", GloboPalette.GREY),
    )
