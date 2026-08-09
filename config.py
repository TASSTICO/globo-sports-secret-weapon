from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


@dataclass(frozen=True)
class Settings:
    token: str
    guild_id: int | None
    database_path: str
    openai_api_key: str | None
    openai_vision_model: str


def load_settings() -> Settings:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    guild_text = os.getenv("GUILD_ID", "").strip()
    database_path = os.getenv("DATABASE_PATH", "globo_sports.db").strip()
    openai_api_key = os.getenv("OPENAI_API_KEY", "").strip() or None
    openai_vision_model = os.getenv("OPENAI_VISION_MODEL", "gpt-5.6").strip()

    if not token:
        raise RuntimeError("DISCORD_TOKEN is missing from .env")

    guild_id = int(guild_text) if guild_text else None
    resolved_database_path = str((BASE_DIR / database_path).resolve()) if not Path(database_path).is_absolute() else database_path
    return Settings(
        token=token,
        guild_id=guild_id,
        database_path=resolved_database_path,
        openai_api_key=openai_api_key,
        openai_vision_model=openai_vision_model,
    )
settings = load_settings()
