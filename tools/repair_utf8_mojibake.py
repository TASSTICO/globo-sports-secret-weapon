"""Repair UTF-8 text that was accidentally decoded as Windows-1252 once.

The command is intentionally conservative: it only changes lines containing a
known mojibake sentinel and only when the complete line round-trips cleanly from
Windows-1252 bytes back into valid UTF-8.
"""

from __future__ import annotations

import argparse
from pathlib import Path


SENTINELS = ("Ã", "Â", "â", "ð")


def _legacy_byte(character: str) -> bytes | None:
    """Return the byte represented by a Latin-1/Windows-1252 character."""
    codepoint = ord(character)
    if codepoint <= 0xFF:
        return bytes((codepoint,))
    try:
        encoded = character.encode("cp1252")
    except UnicodeEncodeError:
        return None
    return encoded if len(encoded) == 1 else None


def _repair_fragment(fragment: str) -> str:
    if not any(marker in fragment for marker in SENTINELS):
        return fragment
    raw = bytearray()
    for character in fragment:
        encoded = _legacy_byte(character)
        if encoded is None:
            return fragment
        raw.extend(encoded)
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return fragment


def repair_line(line: str) -> str:
    if not any(marker in line for marker in SENTINELS):
        return line
    fragments: list[str] = []
    current: list[str] = []
    for character in line:
        if _legacy_byte(character) is None:
            if current:
                fragments.append(_repair_fragment("".join(current)))
                current = []
            fragments.append(character)
        else:
            current.append(character)
    if current:
        fragments.append(_repair_fragment("".join(current)))
    return "".join(fragments)


def repair_file(path: Path, *, write: bool) -> int:
    original = path.read_text(encoding="utf-8")
    repaired_lines = [repair_line(line) for line in original.splitlines(keepends=True)]
    repaired = "".join(repaired_lines)
    changed = sum(
        before != after
        for before, after in zip(
            original.splitlines(keepends=True),
            repaired_lines,
            strict=True,
        )
    )
    if write and changed:
        path.write_text(repaired, encoding="utf-8", newline="")
    return changed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()

    total = 0
    for path in args.paths:
        changed = repair_file(path, write=args.write)
        total += changed
        print(f"{path}: {changed} repairable line(s)")
    if not args.write and total:
        print("Run again with --write to apply the verified repairs.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
