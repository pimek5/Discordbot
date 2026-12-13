import asyncio
import audioop
import struct
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from musicbot.audio import OpusSender, SonaGateway
from musicbot.config import Settings
from musicbot.models import Track
from musicbot.sources import SourceResolver


class AudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ws = SonaGateway(None, loop=asyncio.get_running_loop())
        self.session = Mock()
        self.ws._connection = SimpleNamespace(
            dave_protocol_version=1, dave_pending_transitions={}, dave_session=self.session,
            _execute_transition=AsyncMock(), _recover_from_invalid_commit=AsyncMock(),
        )
        self.ws.send_transition_ready = AsyncMock()

    async def test_welcome_immediate_transition(self):
        await self.ws.received_binary_message(struct.pack(">HBH", 1, 30, 0) + b"welcome")
        self.session.process_welcome.assert_called_once_with(b"welcome")
        self.session.prepare_transition.assert_called_once_with(0, 1)
        self.ws.send_transition_ready.assert_not_awaited()

    async def test_commit_then_execute(self):
        await self.ws.received_binary_message(struct.pack(">HBH", 2, 29, 42) + b"commit")
        self.session.prepare_transition.assert_called_once_with(42, 1)
        self.ws.send_transition_ready.assert_awaited_once_with(42)
        self.session.execute_transition.assert_not_called()
        await self.ws.received_message({"op": 22, "d": {"transition_id": 42}})
        self.session.execute_transition.assert_called_once_with(42)
        self.ws._connection._execute_transition.assert_awaited_once_with(42)

    async def test_ignored_commit(self):
        self.session.process_commit.return_value = False
        await self.ws.received_binary_message(struct.pack(">HBH", 2, 29, 42) + b"commit")
        self.session.prepare_transition.assert_not_called()
        self.ws.send_transition_ready.assert_not_awaited()

    async def test_signal_survives_sender_and_opus_decoder(self):
        resolver = SourceResolver(Settings("", Path("."), None, None, None, None, None, None, "INFO"))
        source = await resolver.prepare(Track("", "test", "", 0, "", "", platform="Test"), 0)
        decoder = discord.opus.Decoder()
        peaks = []

        def receive(packet, *, encode):
            self.assertFalse(encode)
            peaks.append(audioop.max(decoder.decode(packet), 2))

        client = SimpleNamespace(
            _connection=SimpleNamespace(dave_protocol_version=1, can_encrypt=True),
            is_connected=lambda: True, wait_for_audio=AsyncMock(),
            ws=SimpleNamespace(speak=AsyncMock()), send_audio_packet=receive,
        )
        after = Mock()
        sender = client._player = OpusSender(client, source, after)
        sender.pause()
        await asyncio.sleep(0.06)
        self.assertFalse(peaks)
        sender.resume()
        await asyncio.wait_for(sender.task, 10)
        after.assert_called_once_with(None)
        self.assertEqual(len(peaks), 205)
        self.assertGreater(min(peaks[:200]), 500)
        self.assertIsNone(client._player)
        resolver.close()
