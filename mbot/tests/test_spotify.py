import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from musicbot.cog import MusicCog
from musicbot.config import Settings
from musicbot.sources import SourceResolver


class SpotifyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.resolver = SourceResolver(Settings("", Path("."), None, None, None, None, None, None, "INFO"))
        self.api = self.resolver.spotify = Mock()
        self.api.search.return_value = {"tracks": {"items": [
            {"id": "test123", "name": "Faded", "artists": [{"name": "Alan Walker"}], "duration_ms": 212000}
        ]}}

    async def test_spotify_query(self):
        song, = await self.resolver.resolve("spotify:Alan Walker Faded")
        self.assertEqual(song.query, "ytsearch1:Alan Walker - Faded")
        self.assertEqual(song.duration, 212)
        self.assertEqual(song.url, "https://open.spotify.com/track/test123")

    async def test_play_autocomplete(self):
        cog = MusicCog.__new__(MusicCog)
        cog.resolver = self.resolver
        cog.pending_searches = {}
        interaction = Mock()
        choices = await cog.play_suggestions(interaction, "spotify:Faded")
        self.assertEqual(choices[0].value, "https://open.spotify.com/track/test123")
        self.assertEqual(choices[0].name, "Spotify • Alan Walker - Faded")
        self.assertFalse(await cog.play_suggestions(interaction, "https://youtu.be/example"))
        self.assertFalse(await cog.play_suggestions(interaction, "sc:Faded"))
        self.api.search.assert_called_once()

    async def test_link_does_not_trigger_search(self):
        self.api.track.return_value = {"name": "Faded", "artists": [{"name": "Alan Walker"}]}
        song, = await self.resolver.resolve("https://open.spotify.com/intl-pl/track/test123?si=example")
        self.assertEqual(song.url, "https://open.spotify.com/track/test123")
        self.assertEqual(song.query, "ytsearch1:Alan Walker Faded")
        self.api.search.assert_not_called()

    async def test_access_denied_falls_back_and_limits_retries(self):
        error = RuntimeError()
        error.http_status = 403
        self.api.search.side_effect = error
        data = {"entries": [{"title": "Faded", "url": "https://youtu.be/60ItHLz5WEA"}]}
        with patch.object(self.resolver, "_run_extract", return_value=data) as extract:
            song, = await self.resolver.resolve("sp:Alan Walker Faded")
            self.assertEqual(song.platform, "YouTube")
            self.assertEqual(extract.call_args.args[0], "ytsearch5:Alan Walker Faded")
            self.assertFalse(await self.resolver.spotify_search("Another title"))
            self.api.search.assert_called_once()
