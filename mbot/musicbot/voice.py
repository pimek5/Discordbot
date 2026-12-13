"""DJ Sona — one playback task and one voice connection per guild."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from collections import deque

import discord
from discord.voice_state import ConnectionFlowState, VoiceConnectionState

from .audio import SonaGateway, OpusSender

from .models import GuildQueue, Track

log = logging.getLogger("DJ Sona.voice")


class VoiceTransport(VoiceConnectionState):
    """Count local UDP writes before discord.py handles socket errors."""

    sent = 0
    dropped = 0

    async def _connect_websocket(self, resume):
        ws = await SonaGateway.from_connection_state(
            self, resume=resume, hook=self.hook, seq_ack=getattr(self.ws, "seq_ack", -1)
        )
        self.state = ConnectionFlowState.websocket_connected
        return ws

    @property
    def can_encrypt(self):
        return bool(self.dave_protocol_version and self.dave_session and self.dave_session.can_encrypt)

    def send_packet(self, packet: bytes) -> None:
        try:
            super().send_packet(packet)
        except OSError:
            self.dropped += 1
            raise
        self.sent += 1


class SonaVoice(discord.VoiceClient):
    def create_connection_state(self):
        return VoiceTransport(self)

    def play(self, source, *, after=None):
        if not self.is_connected() or self._player is not None:
            raise discord.ClientException("Voice client unavailable")
        self._player = OpusSender(self, source, after)

    async def wait_for_audio(self):
        state = self._connection
        for _ in range(80):
            if not self.is_connected():
                raise RuntimeError("Voice disconnected")
            if not state.dave_protocol_version or state.can_encrypt:
                return
            await asyncio.sleep(0.1)
        raise TimeoutError("DAVE")


class Player:
    def __init__(self, guild, queue: GuildQueue, resolver, database, announce, notify):
        self.guild = guild
        self.queue = queue
        self.resolver = resolver
        self.database = database
        self.announce = announce
        self.notify = notify
        self.connection_lock = asyncio.Lock()
        self.requests = asyncio.Lock()
        self.generation = 0
        self.recent: deque[Track] = deque(maxlen=51)
        self.task: asyncio.Task | None = None
        self.idle: asyncio.TimerHandle | None = None

    async def connect(self, channel):
        async with self.connection_lock:
            voice = self.guild.voice_client
            if voice and not voice.is_connected():
                await voice.disconnect(force=True)
                voice = None
            if voice and voice.channel != channel:
                raise ValueError("Join the same voice channel as DJ Sona.")
            if not voice:
                voice = await channel.connect(cls=SonaVoice, timeout=30, reconnect=True, self_deaf=True)
            self.schedule_idle()
            return voice

    def schedule_idle(self):
        if self.idle:
            self.idle.cancel()
            self.idle = None
        if not self.task and not self.queue.stay_connected:
            self.idle = asyncio.get_running_loop().call_later(
                180, lambda: asyncio.create_task(self.disconnect(idle=True))
            )

    async def disconnect(self, *, idle=False):
        async with self.connection_lock:
            if idle and (self.task or self.queue.stay_connected or self.requests.locked()):
                self.schedule_idle()
                return
            self.stop()
            if self.idle:
                self.idle.cancel()
                self.idle = None
            if self.guild.voice_client:
                await self.guild.voice_client.disconnect(force=True)

    def start(self):
        if self.task:
            return
        voice = self.guild.voice_client
        if self.queue.tracks and voice and voice.is_connected():
            self.queue.current = self.queue.tracks.pop(0)
            self.task = asyncio.create_task(self._run(voice, self.queue.current))
        self.schedule_idle()

    def skip(self):
        if not self.task:
            return False
        self.task.cancel()
        self.task = None
        self.queue.current = None
        if self.guild.voice_client:
            self.guild.voice_client.stop()
        self.start()
        return True

    def previous(self):
        if not self.task or not self.queue.current or len(self.recent) < 2:
            return False
        current = self.recent.pop()
        previous = self.recent.pop()
        self.queue.tracks[:0] = [previous, current]
        return self.skip()

    def stop(self):
        self.recent.clear()
        self.generation += 1
        self.queue.tracks.clear()
        self.queue.loop_mode = "off"
        self.queue.autoplay = False
        self.skip()

    async def _run(self, voice, track: Track):
        queue = self.queue
        diagnostic = track.platform == "Test"
        try:
            async with asyncio.timeout(80):
                source = await self.resolver.prepare(track, queue.volume, queue.audio_filter)
            track.source = source
            loop = asyncio.get_running_loop()
            done = loop.create_future()

            def finish(error):
                if not done.done():
                    done.set_result(error)

            try:
                if isinstance(voice, SonaVoice):
                    await voice.wait_for_audio()
                    state = voice._connection
                    sent, dropped = state.sent, state.dropped
                    log.info("Audio start source=%s volume=%.2f dave=%s ready=%s",
                             track.platform, source.volume, state.dave_protocol_version, state.can_encrypt)
                if not diagnostic:
                    source.volume = queue.volume
                voice.play(source, after=lambda error: loop.call_soon_threadsafe(finish, error))
            except BaseException:
                source.cleanup()
                raise

            if not diagnostic:
                self.recent.append(track.unloaded_copy())
                try:
                    self.database.add_history(self.guild.id, track)
                    await self.announce(self.guild, track)
                except Exception:
                    log.exception("Failed to record or announce playback")

            error = await done
            if isinstance(voice, SonaVoice):
                writes = state.sent - sent
                failures = state.dropped - dropped
                log.info("Audio end frames=%s peak=%s udp_sent=%s udp_errors=%s dave=%s ready=%s",
                         source.frames, source.peak, writes, failures,
                         state.dave_protocol_version, state.can_encrypt)
            if error:
                raise error
            if diagnostic and isinstance(voice, SonaVoice):
                encryption = "ready" if state.can_encrypt else "inactive"
                return (f"Test • audio frames {source.frames} • peak {source.peak}/32768 • "
                        f"UDP packets sent {writes} • UDP errors {failures} • DAVE {encryption}. "
                        "Check that you heard the tone. The packet count only confirms transmission.")
            if diagnostic or not voice.is_connected():
                return
            if queue.loop_mode == "track":
                queue.tracks.insert(0, track.unloaded_copy())
            elif queue.loop_mode == "queue":
                queue.tracks.append(track.unloaded_copy())
            elif queue.autoplay and not queue.tracks:
                queue.current = None
                results = await self.resolver.resolve(f"ytsearch5:{track.title}", limit=5)
                for info in results:
                    if not queue.autoplay or queue.tracks:
                        break
                    if info.url != track.url and info.title != track.title:
                        queue.tracks.append(replace(
                            track.unloaded_copy(), title=info.title, url=info.url,
                            query=info.query, duration=info.duration,
                            thumbnail=info.thumbnail, platform=info.platform, fallback_search=None,
                        ))
                        break
        except Exception as exc:
            log.warning("Playback failed platform=%s error=%s", track.platform, type(exc).__name__)
            if isinstance(exc, TimeoutError) and str(exc) == "DAVE":
                message = "DAVE encryption is not ready. Use /leave and run /testaudio again."
            elif diagnostic:
                message = f"Audio test failed ({type(exc).__name__})."
            else:
                message = f"Could not play **{track.title[:120]}**. Check the source or run /testaudio."
            if diagnostic:
                return message
            await self.notify(self.guild, message)
        finally:
            if self.task is asyncio.current_task():
                self.task = None
                queue.current = None
                self.start()
