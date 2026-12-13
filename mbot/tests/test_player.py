import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from musicbot.config import Settings
from musicbot.models import GuildQueue, Track
from musicbot.sources import SourceResolver
from musicbot.voice import Player


def song(title):
    return Track(title, title, "https://youtu.be/example", 1, "DJ", "<@1>")


class PlayerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.voice = Mock()
        self.voice.is_connected.return_value = True
        self.guild = SimpleNamespace(voice_client=self.voice, id=1)
        self.queue = GuildQueue(tracks=[song("A"), song("B")])
        self.resolver = SimpleNamespace(prepare=AsyncMock(return_value=Mock()), resolve=AsyncMock())
        self.player = Player(self.guild, self.queue, self.resolver, Mock(), AsyncMock(), AsyncMock())

    async def asyncTearDown(self):
        self.player.stop()
        if self.player.idle:
            self.player.idle.cancel()

    async def begin(self):
        self.player.start()
        await asyncio.sleep(0)
        return self.voice.play.call_args.kwargs["after"]

    async def test_skip_ignores_late_callback_and_repeat(self):
        self.queue.loop_mode = "track"
        old = await self.begin()
        self.player.skip()
        old(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(self.queue.current.title, "B")
        self.assertEqual(self.voice.play.call_count, 2)
        self.assertFalse(self.queue.tracks)

    async def test_stop_during_preparation(self):
        async def slow(*args):
            await asyncio.sleep(60)

        self.resolver.prepare.side_effect = slow
        self.player.start()
        await asyncio.sleep(0)
        self.player.stop()
        await asyncio.sleep(0)
        self.voice.play.assert_not_called()
        self.assertFalse(self.queue.tracks)
        self.assertIsNone(self.queue.current)

    async def test_stop_prevents_autoplay(self):
        self.queue.autoplay = True
        after = await self.begin()
        self.player.stop()
        after(None)
        await asyncio.sleep(0)
        self.resolver.resolve.assert_not_called()
        self.assertFalse(self.queue.tracks)
        self.assertIsNone(self.player.task)

    async def test_natural_end_advances_queue(self):
        after = await self.begin()
        second_started = asyncio.Event()
        self.voice.play.side_effect = lambda *args, **kwargs: second_started.set()
        await asyncio.to_thread(after, None)
        await asyncio.wait_for(second_started.wait(), 1)
        self.assertEqual(self.queue.current.title, "B")
        self.assertEqual(self.voice.play.call_count, 2)

    async def test_failed_track_does_not_block_queue(self):
        self.resolver.prepare.side_effect = [ValueError(), Mock()]
        self.player.start()
        await self.player.task
        await asyncio.sleep(0)
        self.player.notify.assert_awaited_once()
        self.assertEqual(self.queue.current.title, "B")
        self.voice.play.assert_called_once()

    async def test_diagnostic_uses_real_ffmpeg_and_opus(self):
        resolver = SourceResolver(Settings("", Path("."), None, None, None, None, None, None, "INFO"))
        track = song("test")
        track.platform = "Test"
        source = await resolver.prepare(track, 0)
        try:
            await asyncio.to_thread(self.check_frames, source)
        finally:
            source.cleanup()
            resolver.close()

    def check_frames(self, source):
        encoder = discord.opus.Encoder()
        frames = 0
        while frame := source.read():
            self.assertEqual(len(frame), 3840)
            self.assertTrue(any(frame))
            self.assertTrue(encoder.encode(frame, 960))
            frames += 1
        self.assertEqual(frames, 200)
