"""Small, migration-safe SQLite repository for music state."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


class MusicDatabase:
    ALLOWED_SETTINGS = {"music_channel_id", "stay_connected", "default_volume", "audio_filter"}

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS play_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    username TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    duration INTEGER NOT NULL DEFAULT 0,
                    played_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS history_guild_time
                    ON play_history(guild_id, played_at DESC);
                CREATE TABLE IF NOT EXISTS favorites (
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(guild_id, user_id, url)
                );
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id TEXT PRIMARY KEY,
                    music_channel_id TEXT,
                    stay_connected INTEGER NOT NULL DEFAULT 0,
                    default_volume INTEGER NOT NULL DEFAULT 50,
                    audio_filter TEXT NOT NULL DEFAULT 'normal'
                );
                """
            )
            self._migrate_legacy_columns(connection)

    @staticmethod
    def _migrate_legacy_columns(connection: sqlite3.Connection) -> None:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(play_history)")}
        for new_name, old_name, declaration in (
            ("title", "song_title", "TEXT NOT NULL DEFAULT ''"),
            ("url", "song_url", "TEXT NOT NULL DEFAULT ''"),
            ("duration", "song_duration", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if new_name not in columns and old_name in columns:
                connection.execute(f"ALTER TABLE play_history RENAME COLUMN {old_name} TO {new_name}")

        favorites_columns = {row[1] for row in connection.execute("PRAGMA table_info(favorites)")}
        for new_name, old_name in (("title", "song_title"), ("url", "song_url")):
            if new_name not in favorites_columns and old_name in favorites_columns:
                connection.execute(f"ALTER TABLE favorites RENAME COLUMN {old_name} TO {new_name}")

        settings_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(guild_settings)")
        }
        had_stay_connected = "stay_connected" in settings_columns
        had_audio_filter = "audio_filter" in settings_columns
        for name, declaration in (
            ("music_channel_id", "TEXT"),
            ("stay_connected", "INTEGER NOT NULL DEFAULT 0"),
            ("default_volume", "INTEGER NOT NULL DEFAULT 50"),
            ("audio_filter", "TEXT NOT NULL DEFAULT 'normal'"),
        ):
            if name not in settings_columns:
                connection.execute(f"ALTER TABLE guild_settings ADD COLUMN {name} {declaration}")
        if not had_stay_connected and "mode_247" in settings_columns:
            connection.execute("UPDATE guild_settings SET stay_connected=COALESCE(mode_247, 0)")
        if not had_audio_filter and "eq_preset" in settings_columns:
            connection.execute("UPDATE guild_settings SET audio_filter=COALESCE(eq_preset, 'normal')")

    def add_history(self, guild_id: int, track: Any) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO play_history(guild_id,user_id,username,title,url,duration) VALUES(?,?,?,?,?,?)",
                (str(guild_id), str(track.requester_id), track.requester_name,
                 track.title, track.url, track.duration or 0),
            )

    def history(self, guild_id: int, limit: int = 20) -> list[sqlite3.Row]:
        with self._connect() as connection:
            return list(connection.execute(
                "SELECT * FROM play_history WHERE guild_id=? ORDER BY id DESC LIMIT ?",
                (str(guild_id), limit),
            ))

    def add_favorite(self, guild_id: int, user_id: int, title: str, url: str) -> bool:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO favorites(guild_id,user_id,title,url) VALUES(?,?,?,?)",
                (str(guild_id), str(user_id), title, url),
            )
            return cursor.rowcount > 0

    def favorites(self, guild_id: int, user_id: int) -> list[sqlite3.Row]:
        with self._connect() as connection:
            return list(connection.execute(
                "SELECT * FROM favorites WHERE guild_id=? AND user_id=? ORDER BY added_at DESC",
                (str(guild_id), str(user_id)),
            ))

    def set_setting(self, guild_id: int, key: str, value: Any) -> None:
        if key not in self.ALLOWED_SETTINGS:
            raise ValueError(f"Unsupported guild setting: {key}")
        with self._connect() as connection:
            connection.execute("INSERT OR IGNORE INTO guild_settings(guild_id) VALUES(?)", (str(guild_id),))
            connection.execute(f"UPDATE guild_settings SET {key}=? WHERE guild_id=?", (value, str(guild_id)))

    def get_settings(self, guild_id: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM guild_settings WHERE guild_id=?", (str(guild_id),)
            ).fetchone()
        return dict(row) if row else {}

    def stats(self, guild_id: int, user_id: int | None = None) -> dict[str, Any]:
        where = "guild_id=?"
        params: list[str] = [str(guild_id)]
        if user_id is not None:
            where += " AND user_id=?"
            params.append(str(user_id))
        with self._connect() as connection:
            totals = connection.execute(
                f"SELECT COUNT(*) AS plays, COALESCE(SUM(duration),0) AS seconds FROM play_history WHERE {where}",
                params,
            ).fetchone()
            top = list(connection.execute(
                f"SELECT title,url,COUNT(*) AS plays FROM play_history WHERE {where} "
                "GROUP BY title,url ORDER BY plays DESC LIMIT 5",
                params,
            ))
            users = list(connection.execute(
                "SELECT username,COUNT(*) AS plays FROM play_history WHERE guild_id=? "
                "GROUP BY user_id,username ORDER BY plays DESC LIMIT 5",
                (str(guild_id),),
            )) if user_id is None else []
        return {"plays": totals["plays"], "seconds": totals["seconds"], "top_tracks": top, "top_users": users}
