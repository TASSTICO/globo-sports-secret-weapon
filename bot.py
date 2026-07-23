from __future__ import annotations

import logging
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

from config import settings
from database import Database


Path("logs").mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler("logs/globo.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"),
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
    GloboBot().run(settings.token)


if __name__ == "__main__":
    main()
