import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from musicbot.cog import MusicCog
from musicbot.models import GuildQueue, Track
from musicbot.panel import PlayerControls, VolumeInput
from musicbot.voice import Player


def song(title):
    return Track(title, title, "https://youtu.be/example", 1, "DJ", "<@1>",
                 duration=226, thumbnail="https://example.org/art.jpg")


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.voice = Mock()
        self.voice.is_paused.return_value = False
        self.guild = SimpleNamespace(voice_client=self.voice, id=1)
        self.track = song("Track")
        self.track.source = Mock()
        self.queue = GuildQueue(current=self.track)
        self.player = Player(self.guild, self.queue, Mock(), Mock(), AsyncMock(), AsyncMock())
        self.player.task = asyncio.get_running_loop().create_future()
        self.player.recent.extend([song("Previous"), self.track.unloaded_copy()])
        self.cog = MusicCog.__new__(MusicCog)
        self.cog.bot = Mock()
        self.cog.bot.user.display_avatar.url = "https://example.org/sona.png"
        self.cog.database = Mock()
        self.cog.queue_for = Mock(return_value=self.queue)
        self.cog.panels = set()
        self.panel = PlayerControls(self.cog, self.player)
        self.message = AsyncMock()
        self.panel.attach(self.message)
        self.interaction = SimpleNamespace(response=AsyncMock())

    async def asyncTearDown(self):
        self.player.stop()
        if self.player.idle:
            self.player.idle.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    async def test_embed_and_rows(self):
        card = self.panel.render()
        self.assertEqual(card.title, "🎵 Now Playing")
        self.assertEqual(card.thumbnail.url, self.track.thumbnail)
        self.assertEqual(card.footer.text, "DJ Sona Music")
        self.assertEqual([field.value for field in card.fields], ["<@1>", "3:46", "YouTube", "50%"])
        self.assertEqual([[b["label"] for b in row["components"]] for row in self.panel.to_components()],
                         [["Pause", "Previous", "Skip", "Stop", "Shuffle"],
                          ["Loop", "Volume", "−10%", "+10%"]])

    async def test_live_volume_and_limits(self):
        await self.panel.quieter.callback(self.interaction)
        self.assertEqual(self.track.source.volume, 0.4)
        self.cog.database.set_setting.assert_called_with(1, "default_volume", 40)
        self.assertEqual(self.message.edit.await_args.kwargs["embed"].fields[-1].value, "40%")
        self.assertEqual(VolumeInput(self.panel).level.default, "40")
        self.cog.set_volume(1, 3)
        await self.panel.quieter.callback(self.interaction)
        self.assertTrue(self.panel.quieter.disabled)
        self.assertEqual(self.track.source.volume, 0)
        self.cog.set_volume(1, 99)
        await self.panel.louder.callback(self.interaction)
        self.assertTrue(self.panel.louder.disabled)
        self.assertEqual(self.track.source.volume, 1)

    async def test_previous_keeps_current_song_next(self):
        self.queue.tracks.append(song("Next"))
        self.player.start = Mock()
        await self.panel.previous.callback(self.interaction)
        self.assertEqual([t.title for t in self.queue.tracks], ["Previous", "Track", "Next"])
        self.assertIsNone(self.queue.tracks[1].source)
        self.player.start.assert_called_once()

    async def test_loop_pause_and_stale_controls(self):
        self.voice.is_paused.return_value = True
        self.panel.render()
        self.assertEqual(self.panel.toggle.label, "Resume")
        await self.panel.toggle.callback(self.interaction)
        self.voice.resume.assert_called_once()
        for expected in ("track", "queue", "off"):
            await self.panel.loop.callback(self.interaction)
            self.assertEqual(self.queue.loop_mode, expected)
        self.player.stop()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertFalse(await self.panel.interaction_check(self.interaction))
        self.assertFalse(self.cog.panels)
        self.message.edit.assert_awaited_with(view=None)
