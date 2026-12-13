"""DJ Sona — one playback task and one voice connection per guild."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import discord

from .models import GuildQueue, Track

log = logging.getLogger("DJ Sona.voice")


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
        self.task: asyncio.Task | None = None
        self.idle: asyncio.TimerHandle | None = None

    async def connect(self, channel):
        async with self.connection_lock:
            voice = self.guild.voice_client
            if voice and not voice.is_connected():
                await voice.disconnect(force=True)
                voice = None
            if voice and voice.channel != channel:
                raise ValueError("Dołącz do kanału, na którym jest DJ Sona.")
            if not voice:
                voice = await channel.connect(timeout=30, reconnect=True, self_deaf=True)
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

    def stop(self):
        self.generation += 1
        self.queue.tracks.clear()
        self.queue.loop_mode = "off"
        self.queue.autoplay = False
        self.skip()

    async def _run(self, voice, track: Track):
        queue = self.queue
        diagnostic = track.platform == "Test"
        try:
            source = await self.resolver.prepare(track, queue.volume, queue.audio_filter)
            track.source = source
            loop = asyncio.get_running_loop()
            done = loop.create_future()

            def finish(error):
                if not done.done():
                    done.set_result(error)

            try:
                if not diagnostic:
                    source.volume = queue.volume
                voice.play(source, after=lambda error: loop.call_soon_threadsafe(finish, error))
            except Exception:
                source.cleanup()
                raise

            if not diagnostic:
                try:
                    self.database.add_history(self.guild.id, track)
                    await self.announce(self.guild, track)
                except Exception:
                    log.exception("Failed to record or announce playback")

            error = await done
            if error:
                raise error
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
                            thumbnail=info.thumbnail, platform=info.platform,
                        ))
                        break
        except Exception as exc:
            log.warning("Playback failed guild=%s error=%s", self.guild.id, type(exc).__name__)
            await self.notify(self.guild, f"Nie udało się odtworzyć **{track.title[:120]}**. Sprawdź źródło lub użyj /testaudio.")
        finally:
            if self.task is asyncio.current_task():
                self.task = None
                queue.current = None
                self.start()
