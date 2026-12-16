import asyncio
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import yt_dlp

from musicbot.cog import MusicCog
from musicbot.config import Settings
from musicbot.sources import SourceResolver


FIRST = "https://www.youtube.com/watch?v=52IoCmGPnx8"
SECOND = "https://www.youtube.com/watch?v=60ItHLz5WEA"


class YouTubeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.resolver = SourceResolver(Settings("", Path("."), None, None, None, None, None, None, "INFO"))
        self.addCleanup(self.resolver.close)
        self.cog = MusicCog.__new__(MusicCog)
        self.cog.resolver = self.resolver
        self.cog.pending_searches = {}
        self.resolver.spotify_search = AsyncMock(return_value=[])
        self.resolver._run_extract = Mock(return_value={"entries": [
            None, {"url": SECOND, "availability": "private"},
            {"url": FIRST, "title": "First"}, {"id": "52IoCmGPnx8"},
            {"url": SECOND, "title": "Second"},
        ]})

    async def test_concurrent_title_requests_share_results(self):
        results, queued = await asyncio.gather(
            self.resolver.youtube_search("AC/DC Thunderstruck"),
            self.resolver.resolve("ac/dc thunderstruck"),
        )
        self.assertEqual(results[0].url, queued[0].url)
        self.resolver._run_extract.assert_called_once()

    async def test_plain_autocomplete_and_selected_video(self):
        choices = await self.cog.play_suggestions(Mock(), "artist title")
        self.assertEqual([item.value for item in choices], [FIRST, SECOND])
        self.assertEqual(choices[0].name, "YouTube • First")
        self.resolver.spotify_search.assert_not_called()
        selected, = await self.resolver.resolve(choices[1].value)
        self.assertEqual(selected.query, SECOND)
        self.assertFalse(selected.alternatives)
        self.assertIsNone(selected.fallback_search)
        self.resolver._run_extract.assert_called_once()

    async def test_search_retries_youtube_before_other_sources(self):
        info, = await self.resolver.resolve("artist title")
        track = self.cog._track(info, Mock())
        with patch.object(self.resolver, "_prepare_music", side_effect=[
            yt_dlp.utils.DownloadError("unavailable"), "audio"
        ]) as prepare:
            self.assertEqual(await self.resolver.prepare(track, 0.5), "audio")
            self.assertEqual(prepare.call_count, 2)
            self.assertEqual(track.query, SECOND)
            self.assertEqual(track.platform, "YouTube")
            self.assertEqual(track.alternatives, ())

    async def test_youtube_prefix_and_search_results(self):
        info, = await self.resolver.resolve("yt:artist title")
        self.assertIsNone(info.fallback_search)
        results = await self.resolver.resolve("ytsearch5:artist title", limit=5)
        self.assertEqual([item.url for item in results], [FIRST, SECOND])
        self.resolver._run_extract.assert_called_once()

    async def test_mix_and_short_links_are_one_video(self):
        self.resolver._run_extract.return_value = {"title": "Song", "webpage_url": SECOND}
        for url in (SECOND + "&list=RDabc", "youtu.be/60ItHLz5WEA?si=test",
                    "https://music.youtube.com/watch?v=60ItHLz5WEA&list=PLabc"):
            info, = await self.resolver.resolve(url, playlist=True)
            query, options = self.resolver._run_extract.call_args.args
            self.assertEqual(query, SECOND)
            self.assertTrue(options["noplaylist"])
            self.assertIsNone(info.fallback_search)

    async def test_playlist_stays_a_playlist(self):
        url = "https://www.youtube.com/playlist?list=PL12345678901234567890123456789012"
        await self.resolver.resolve(url, playlist=True)
        query, options = self.resolver._run_extract.call_args.args
        self.assertEqual(query, url)
        self.assertFalse(options["noplaylist"])
