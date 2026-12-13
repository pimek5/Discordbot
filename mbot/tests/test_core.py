from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord
import discord.voice_state
import davey

from musicbot.app import MusicBot
from musicbot.config import Settings
from musicbot.cog import COMMAND_NAMES, MusicCog
from musicbot.database import MusicDatabase
from musicbot.models import Track
from musicbot.queue import QueueStore
from musicbot.sources import _spotify_entity



class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_registers_all_commands_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings("test", Path(directory) / "music.db", None, None, None, None, None, None, "INFO")
            async with MusicBot(settings) as bot:
                with patch.object(bot.tree, "sync", AsyncMock(return_value=[])) as sync:
                    await bot.setup_hook()
                    sync.assert_awaited_once()
                    self.assertEqual({cmd.name for cmd in bot.tree.get_commands()}, set(COMMAND_NAMES))


class VoiceRuntimeTests(unittest.TestCase):
    def test_runtime_has_dave_enabled(self) -> None:
        self.assertEqual(discord.__version__, "2.7.1")
        self.assertTrue(discord.voice_state.has_dave)
        self.assertGreater(davey.DAVE_PROTOCOL_VERSION, 0)

    def test_all_legacy_slash_command_names_are_present(self) -> None:
        registered = {command.name for command in MusicCog.__cog_app_commands__}
        self.assertEqual(registered, set(COMMAND_NAMES))
        self.assertEqual(len(registered), 32)


class QueueTests(unittest.TestCase):
    @staticmethod
    def make_track(title: str) -> Track:
        return Track("query", title, "https://example.test/track", 1, "user", "<@1>")

    def test_enqueue_and_pop_preserve_order_per_guild(self) -> None:
        store = QueueStore()
        store.enqueue(10, [self.make_track("one"), self.make_track("two")])
        store.enqueue(20, [self.make_track("other guild")])
        self.assertEqual(store.pop_next(10).title, "one")
        self.assertEqual(store.pop_next(10).title, "two")
        self.assertEqual(store.pop_next(10), None)
        self.assertEqual(len(store.for_guild(20).tracks), 1)


class DatabaseTests(unittest.TestCase):
    def test_migrates_legacy_history_favorites_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.db"
            connection = sqlite3.connect(path)
            try:
                connection.executescript(
                    """
                    CREATE TABLE play_history (
                        id INTEGER PRIMARY KEY, guild_id TEXT, user_id TEXT, username TEXT,
                        song_title TEXT NOT NULL, song_url TEXT NOT NULL,
                        song_duration INTEGER, played_at TEXT, year INTEGER, month INTEGER
                    );
                    INSERT INTO play_history VALUES (1,'10','20','DJ','Song','https://song',90,'2026-01-01',2026,1);
                    CREATE TABLE favorites (
                        guild_id TEXT NOT NULL, user_id TEXT NOT NULL,
                        song_title TEXT NOT NULL, song_url TEXT NOT NULL,
                        added_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(guild_id,user_id,song_url)
                    );
                    INSERT INTO favorites(guild_id,user_id,song_title,song_url) VALUES('10','20','Song','https://song');
                    CREATE TABLE guild_settings (
                        guild_id TEXT PRIMARY KEY, dj_role_id TEXT, mode_247 INTEGER DEFAULT 0,
                        default_volume INTEGER DEFAULT 50, eq_preset TEXT DEFAULT 'normal',
                        music_channel_id TEXT
                    );
                    INSERT INTO guild_settings VALUES('10',NULL,1,65,'bassboost','123');
                    """
                )
            finally:
                connection.close()

            database = MusicDatabase(path)
            self.assertEqual(database.history(10)[0]["title"], "Song")
            self.assertEqual(database.favorites(10, 20)[0]["url"], "https://song")
            settings = database.get_settings(10)
            self.assertEqual(settings["stay_connected"], 1)
            self.assertEqual(settings["audio_filter"], "bassboost")
            self.assertEqual(settings["music_channel_id"], "123")
            self.assertTrue(database.add_favorite(10, 20, "New", "https://new"))


class SpotifyParsingTests(unittest.TestCase):
    def test_accepts_spotify_urls_and_uris(self) -> None:
        self.assertEqual(_spotify_entity("spotify:track:abc123"), ("track", "abc123"))
        self.assertEqual(
            _spotify_entity("https://open.spotify.com/playlist/playlist123"),
            ("playlist", "playlist123"),
        )


if __name__ == "__main__":
    unittest.main()
