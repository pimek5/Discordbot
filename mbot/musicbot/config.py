"""Environment-backed configuration for the music bot."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    database_path: Path
    spotify_client_id: str | None
    spotify_client_secret: str | None
    cookies_file: str | None
    cookies_data: str | None
    cookies_from_browser: str | None
    cookies_profile: str | None
    log_level: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            token=os.getenv("BOT_TOKEN", "").strip(),
            database_path=Path(os.getenv("MUSIC_DB_PATH", str(ROOT / "music_stats.db"))),
            spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID"),
            spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET"),
            cookies_file=os.getenv("YTDL_COOKIES_FILE"),
            cookies_data=os.getenv("YTDL_COOKIES_DATA"),
            cookies_from_browser=os.getenv("YTDL_COOKIES_FROM_BROWSER"),
            cookies_profile=os.getenv("YTDL_COOKIES_PROFILE"),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )
