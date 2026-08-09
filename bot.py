
from __future__ import annotations

import logging
import os
import sys
import traceback
from hashlib import sha256
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from config import settings
from database import Database


def _configure_windows_console_encoding() -> None:
    """Keep emoji-rich startup output safe in terminals and redirected logs."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(
                    encoding="utf-8",
                    errors="replace",
                    line_buffering=True,
                    write_through=True,
                )
            except (OSError, ValueError):
                pass


_configure_windows_console_encoding()

_INSTANCE_LOCK = None
BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOCK_PATH = BASE_DIR / ".globo_bot.lock"
LOG_PATH = LOG_DIR / "globo.log"
BOT_VERSION = "4.0.0-2026.08.09"


def _source_revision() -> str:
    """Return a stable revision even before the canonical tree is in Git."""
    git_head = BASE_DIR / ".git" / "HEAD"
    try:
        head = git_head.read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref_path = BASE_DIR / ".git" / head[5:]
            if ref_path.is_file():
                return ref_path.read_text(encoding="utf-8").strip()[:12]
        elif head:
            return head[:12]
    except OSError:
        pass
    digest = sha256()
    for path in (BASE_DIR / "bot.py", BASE_DIR / "database.py", BASE_DIR / "config.py"):
        try:
            digest.update(path.read_bytes())
        except OSError:
            return "unavailable"
    return f"local-{digest.hexdigest()[:12]}"


def acquire_single_instance_lock() -> None:
    """Prevent two local copies from responding to the same Discord interaction."""
    global _INSTANCE_LOCK
    lock = LOCK_PATH.open("a+b")
    lock.seek(0, os.SEEK_END)
    if lock.tell() == 0:
        lock.write(b"0")
        lock.flush()
    lock.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lock.close()
        raise RuntimeError(
            "Globo Sports Bot is already running. Use the existing terminal "
            "instead of starting another copy."
        ) from exc
    _INSTANCE_LOCK = lock

LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=5, encoding="utf-8"),
    ],
)

EXTENSIONS = [
    "cogs.admin", "cogs.setup", "cogs.permissions", "cogs.events",
    "cogs.teams", "cogs.registration", "cogs.checkin", "cogs.matches",
    "cogs.schedule", "cogs.stats", "cogs.top25", "cogs.players",
    "cogs.playercards", "cogs.availability", "cogs.trophies", "cogs.draft",
    "cogs.commissioner", "cogs.vision", "cogs.event_wizard",
    "cogs.replacements", "cogs.live_center", "cogs.careers",
    "cogs.brackets",
    "cogs.stat_scanner",
    "cogs.operations",
    "cogs.playercard_onboarding",
    "cogs.automation",
    "cogs.moderation",
    "cogs.group_up",
    "cogs.event_calendar",
    "cogs.club_hub",
    "cogs.club_roles",
    "cogs.voice_access",
    "cogs.match_passports",
    "cogs.event_poll",
    "cogs.event_availability",
    "cogs.draft_league",
    "cogs.event_os",
    "cogs.staff_recruitment",
    "cogs.server_layout",
    "cogs.content_library",
    "cogs.challenge_badges",
    "cogs.top25_roles",
]

intents = discord.Intents.default()
intents.members = True
intents.message_content = True


class GloboBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
        )
        self.db = Database(settings.database_path)

    async def setup_hook(self) -> None:
        await self.db.connect()
        await self.db.create_tables()

        migration = await self.db.fetchone(
            "SELECT MAX(version) AS version FROM schema_migrations"
        )
        schema_version = int(migration["version"] or 0) if migration else 0
        print("=" * 64)
        print("GLOBO SPORTS PRODUCTION IDENTITY")
        print(f"Version:       {BOT_VERSION}")
        print(f"Revision:      {_source_revision()}")
        print(f"Source folder: {BASE_DIR}")
        print(f"Database:      {Path(settings.database_path).resolve()}")
        print(f"Schema:        v{schema_version}")
        print(f"Python:        {Path(sys.executable).resolve()}")
        print("=" * 64)

        loaded: list[str] = []

        for extension in EXTENSIONS:
            try:
                await self.load_extension(extension)
                loaded.append(extension)
                print(f"✅ Loaded: {extension}")
            except Exception:
                logging.exception(
                    "Failed to load extension: %s",
                    extension,
                )
                raise

        print(f"✅ Loaded {len(loaded)} modules.")

        if settings.guild_id:
            guild = discord.Object(id=settings.guild_id)

            print("🔄 Synchronizing Discord commands...")
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)

            print(
                f"✅ Synced {len(synced)} command groups "
                "to Globo Sports."
            )
        else:
            print(
                "⚠️ GUILD_ID is not configured. "
                "Synchronizing commands globally."
            )
            synced = await self.tree.sync()
            print(
                f"✅ Synced {len(synced)} global command groups."
            )

    async def on_ready(self) -> None:
        print("----------------------------------------")
        print(f"✅ Logged in as: {self.user}")
        print(
            f"✅ Bot ID: "
            f"{self.user.id if self.user else 'Unknown'}"
        )
        print("🏆 Globo Sports Secret Weapon 4.0 is online.")
        print("----------------------------------------")

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        logging.error(
            "Slash command error: %s\n%s",
            error,
            "".join(
                traceback.format_exception(
                    type(error),
                    error,
                    error.__traceback__,
                )
            ),
        )

        message = (
            "❌ The command encountered an error. "
            "The failure was logged in the bot terminal."
        )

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

    async def close(self) -> None:
        await self.db.close()
        await super().close()


def main() -> None:
    try:
        acquire_single_instance_lock()
    except RuntimeError as exc:
        print(f"⚠️ {exc}")
        raise SystemExit(73) from None
    GloboBot().run(settings.token)


if __name__ == "__main__":
    main()
