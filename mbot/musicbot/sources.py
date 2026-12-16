"""YouTube, SoundCloud, and Spotify metadata/audio resolution."""

from __future__ import annotations

import asyncio
import audioop
import base64
import logging
import re
import os
import shlex
import shutil
import tempfile
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from weakref import WeakValueDictionary

import aiohttp
import discord
import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE
from imageio_ffmpeg import get_ffmpeg_exe
from spotipy import Spotify
from spotipy.cache_handler import MemoryCacheHandler
from spotipy.oauth2 import SpotifyClientCredentials

from .config import Settings
from .models import Track

logger = logging.getLogger("DJSona.sources")

FILTERS = {
    "normal": "",
    "bassboost": "bass=g=10,dynaudnorm=f=200",
    "nightcore": "aresample=48000,asetrate=60000",
    "vaporwave": "aresample=48000,asetrate=38400",
    "8d": "apulsator=hz=0.08",
    "treble": "treble=g=5",
    "vibrato": "vibrato=f=6.5:d=0.5",
}


@dataclass(slots=True)
class TrackInfo:
    query: str
    title: str
    url: str
    duration: int | None
    thumbnail: str | None
    platform: str
    fallback_search: str | None = None
    alternatives: tuple[str, ...] = ()


def _spotify_entity(value: str) -> tuple[str | None, str | None]:
    raw = value.strip()
    match = re.match(r"spotify:(track|playlist|album):([A-Za-z0-9]+)$", raw, re.I)
    if match:
        return match.group(1).lower(), match.group(2)
    parsed = urlparse(raw)
    parts = [part for part in parsed.path.split("/") if part]
    if parts and parts[0].startswith("intl-"):
        parts.pop(0)
    if parsed.netloc.lower() in {"open.spotify.com", "spotify.com"} and len(parts) >= 2:
        if parts[0] in {"track", "playlist", "album"}:
            return parts[0], parts[1]
    return None, None


class MediaLog:
    """Report source failures without logging signed media URLs."""
    def debug(self, message):
        pass

    def warning(self, message):
        if "403" in message:
            logger.warning("Media provider returned HTTP 403")

    def error(self, message):
        reason = next((term for term in ("403", "429", "Sign in", "unavailable", "format",
                                         "challenge", "timed out", "network", "private")
                       if term.lower() in message.lower()), "unknown")
        logger.warning("Media extraction failed reason=%s", reason)


class SourceResolver:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.spotify: Spotify | None = None
        self.spotify_retry_at = 0.0
        self.youtube_cache: dict[str, tuple[float, list[TrackInfo]]] = {}
        self.search_slots = asyncio.Semaphore(3)
        self.search_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        if settings.spotify_client_id and settings.spotify_client_secret:
            try:
                auth = SpotifyClientCredentials(
                    client_id=settings.spotify_client_id,
                    client_secret=settings.spotify_client_secret,
                    cache_handler=MemoryCacheHandler(),
                )
                self.spotify = Spotify(auth_manager=auth, requests_timeout=5, retries=0, status_retries=0)
            except Exception:
                logger.exception("Spotify API initialization failed")
        self.cookie_path = self._materialize_cookie_data(settings.cookies_data)

    def close(self) -> None:
        if self.cookie_path and self.cookie_path.name.startswith("mbot-cookies-"):
            self.cookie_path.unlink(missing_ok=True)

    @staticmethod
    def _materialize_cookie_data(value: str | None) -> Path | None:
        if not value:
            return None
        raw = value.strip()
        try:
            content = base64.b64decode(raw, validate=True).decode("utf-8")
        except Exception:
            content = raw
        if not content.strip():
            return None
        handle = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="mbot-cookies-", suffix=".txt", delete=False
        )
        try:
            handle.write(content)
            return Path(handle.name)
        finally:
            handle.close()

    def _base_options(self, *, flat: bool, playlist: bool, limit: int) -> dict[str, Any]:
        options = {
            "format": "bestaudio[protocol=https]/bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": not playlist,
            "extract_flat": "in_playlist" if flat else False,
            "playlistend": limit,
            "socket_timeout": 12,
            "logger": MediaLog(),
            "retries": 2,
            "cachedir": False,
            "default_search": "ytsearch1",
            "skip_download": True,
        }
        deno = shutil.which("deno", path=str(Path(sys.executable).parent)) or shutil.which("deno")
        if deno:
            options["js_runtimes"] = {"deno": {"path": deno}}
        elif shutil.which("node"):
            options["js_runtimes"] = {"node": {}}
        if os.getenv("YTDL_USE_COOKIES", "").lower() not in ("1", "true"):
            return options
        cookie_value = self.settings.cookies_file
        cookie_path = Path(cookie_value) if cookie_value else Path(__file__).resolve().parents[1] / "cookies.txt"
        if not cookie_path.is_absolute():
            cookie_path = Path(__file__).resolve().parents[1] / cookie_path
        if self.cookie_path:
            options["cookiefile"] = str(self.cookie_path)
        elif cookie_path.is_file() and cookie_path.stat().st_size:
            options["cookiefile"] = str(cookie_path)
        browser = self.settings.cookies_from_browser
        if browser:
            browser_name, separator, profile = browser.partition(":")
            profile = profile or self.settings.cookies_profile
            options["cookiesfrombrowser"] = (browser_name, profile) if separator or profile else (browser_name,)
        return options

    @staticmethod
    def _run_extract(query: str, options: dict[str, Any]) -> dict[str, Any]:
        # yt-dlp writes its cookie jar on close. Keep mounted files read-only.
        with tempfile.TemporaryDirectory(prefix="sona-") as directory:
            if options.get("cookiefile"):
                copy = shutil.copyfile(options["cookiefile"], Path(directory) / "cookies.txt")
                options = {**options, "cookiefile": str(copy)}
            with yt_dlp.YoutubeDL(options) as downloader:
                return downloader.extract_info(query, download=not options["skip_download"]) or {}

    async def spotify_search(self, text: str) -> list[TrackInfo]:
        if not self.spotify or not text.strip() or time.monotonic() < self.spotify_retry_at:
            return []
        try:
            result = await asyncio.to_thread(
                self.spotify.search, q=text.strip(), limit=5, type="track", market="PL"
            )
        except Exception as exc:
            status = getattr(exc, "http_status", None)
            self.spotify_retry_at = time.monotonic() + (300 if status in (401, 403, 429) else 15)
            logger.warning("Spotify search unavailable (status=%s)", status)
            return []
        tracks = []
        for item in result.get("tracks", {}).get("items", []):
            if not item or not item.get("id") or not item.get("name"):
                continue
            artists = ", ".join(a["name"] for a in item.get("artists", []) if a.get("name"))
            title = f"{artists} - {item['name']}".strip(" -")
            images = (item.get("album") or {}).get("images") or []
            tracks.append(TrackInfo(
                query=f"ytsearch1:{title}", title=title,
                url=f"https://open.spotify.com/track/{item['id']}",
                duration=(item.get("duration_ms") or 0) // 1000 or None,
                thumbnail=images[0].get("url") if images else None,
                platform="Spotify → YouTube", fallback_search=title,
            ))
        return tracks

    async def youtube_search(self, text: str) -> list[TrackInfo]:
        text = text.strip()
        if not text:
            return []
        key = text.casefold()
        # Autocomplete and Enter can request the same title before the first lookup finishes.
        lock = self.search_locks.setdefault(key, asyncio.Lock())
        async with lock, self.search_slots:
            cached = self.youtube_cache.get(key)
            if cached and time.monotonic() < cached[0]:
                return cached[1]
            options = self._base_options(flat=True, playlist=False, limit=5)
            data = await asyncio.to_thread(self._run_extract, f"ytsearch5:{text}", options)
            tracks = []
            seen = set()
            for item in data.get("entries") or []:
                if not item or item.get("availability") in ("private", "needs_auth", "premium_only", "subscriber_only"):
                    continue
                if item.get("live_status") == "is_upcoming":
                    continue
                url = item.get("webpage_url") or item.get("url") or item.get("id") or ""
                video_id = YoutubeIE.get_temp_id(url)
                if not video_id:
                    continue
                url = f"https://www.youtube.com/watch?v={video_id}"
                if url not in seen:
                    tracks.append(replace(self._to_info(item, url), url=url))
                    seen.add(url)
            if tracks:
                if len(self.youtube_cache) >= 64:
                    self.youtube_cache.pop(next(iter(self.youtube_cache)))
                self.youtube_cache[key] = (time.monotonic() + 60, tracks)
            return tracks

    async def resolve(self, raw_query: str, *, playlist: bool = False, limit: int = 50) -> list[TrackInfo]:
        query = raw_query.strip().strip("<>")
        if not query:
            raise ValueError("Enter a song title or link.")
        if "://" in query:
            parsed = urlparse(query)
            host = parsed.hostname or ""
            allowed = ("youtube.com", "youtu.be", "soundcloud.com", "spotify.com", "spotify.link", "spotify.app.link")
            if parsed.scheme not in ("http", "https") or not any(host == h or host.endswith("." + h) for h in allowed):
                raise ValueError("Supported sources are YouTube, SoundCloud and Spotify.")
        if query.lower().startswith(("spotify:", "sp:")) and not _spotify_entity(query)[0]:
            query = query.split(":", 1)[1].strip()
            if not query:
                return []
            matches = await self.spotify_search(query)
            if matches:
                return matches[:1]
            # Continue through the normal search path during a Spotify outage.
        spotify_tracks = await self._resolve_spotify(query)
        if spotify_tracks is not None:
            return [
                TrackInfo(query=item[1], title=item[0], url=item[2], duration=None,
                          thumbnail=None, platform="Spotify → YouTube", fallback_search=item[0])
                for item in spotify_tracks[:limit]
            ]
        if re.match(r"^(?:(?:www|music|m)\.)?(?:youtube\.com|youtu\.be)/", query, re.I):
            query = "https://" + query
        if query.lower().startswith(("sc:", "soundcloud:")):
            query = "scsearch1:" + query.split(":", 1)[1].strip()
        elif not re.match(r"^(?:https?://|scsearch[15]:)", query, re.I):
            prefix = re.match(r"^(yt|youtube|ytsearch1|ytsearch5):", query, re.I)
            text = query[prefix.end():].strip() if prefix else query
            try:
                results = await self.youtube_search(text)
            except yt_dlp.utils.DownloadError:
                if prefix:
                    raise
                results = []
            if prefix and prefix[1].lower() == "ytsearch5":
                return results[:limit]
            if results:
                return [replace(results[0], fallback_search=None if prefix else text,
                                alternatives=tuple(item.url for item in results[1:3]))]
            if prefix or not text:
                return []
            return await self.resolve("sc:" + text, limit=1)

        # A shared video URL can include a radio mix or playlist context.
        video_id = YoutubeIE.get_temp_id(query)
        if video_id:
            query = f"https://www.youtube.com/watch?v={video_id}"
            for expires, tracks in self.youtube_cache.values():
                if expires > time.monotonic():
                    for item in tracks:
                        if item.url == query:
                            return [item]
            playlist = False
        options = self._base_options(flat=True, playlist=playlist, limit=limit)
        if video_id:
            options["ignore_no_formats_error"] = True
        data = await asyncio.to_thread(self._run_extract, query, options)
        entries = data.get("entries")
        if entries is not None:
            results: list[TrackInfo] = []
            for entry in entries:
                if not entry:
                    continue
                item_url = entry.get("webpage_url") or entry.get("url") or ""
                if item_url and not item_url.startswith(("http://", "https://", "ytsearch", "scsearch")):
                    item_url = f"https://www.youtube.com/watch?v={item_url}"
                results.append(self._to_info(entry, item_url or query))
                if len(results) >= limit:
                    break
            return results
        return [self._to_info(data, data.get("webpage_url") or query)] if data else []

    @staticmethod
    def _to_info(data: dict[str, Any], query: str) -> TrackInfo:
        extractor = str(data.get("ie_key") or data.get("extractor_key") or data.get("extractor") or "YouTube").lower()
        platform = "SoundCloud" if "soundcloud" in extractor else "YouTube"
        return TrackInfo(
            query=query,
            title=data.get("title") or "Unknown track",
            url=data.get("webpage_url") or data.get("original_url") or query,
            duration=int(data["duration"]) if data.get("duration") is not None else None,
            thumbnail=data.get("thumbnail"),
            platform=platform,
        )

    async def _resolve_spotify(self, query: str) -> list[tuple[str, str, str]] | None:
        entity_type, entity_id = _spotify_entity(query)
        if not entity_type and urlparse(query).hostname in {"spotify.link", "spotify.app.link"}:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.get(query, allow_redirects=True) as response:
                    query = str(response.url)
            entity_type, entity_id = _spotify_entity(query)
        if not entity_type or not entity_id:
            return None
        if entity_type == "track":
            track_url = f"https://open.spotify.com/track/{entity_id}"
            if self.spotify and time.monotonic() >= self.spotify_retry_at:
                try:
                    track = await asyncio.to_thread(self.spotify.track, entity_id)
                    artists = " ".join(item["name"] for item in track.get("artists", []))
                    name = track.get("name") or entity_id
                    return [(f"{artists} - {name}".strip(" -"), f"ytsearch1:{artists} {name}".strip(), track_url)]
                except Exception:
                    logger.info("Using public Spotify track metadata")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.get(
                    "https://open.spotify.com/oembed",
                    params={"url": f"https://open.spotify.com/track/{entity_id}"},
                ) as response:
                    response.raise_for_status()
                    metadata = await response.json()
            title = (metadata.get("title") or "").strip()
            artist = (metadata.get("author_name") or "").strip()
            if not title:
                raise ValueError("Spotify did not return track metadata")
            return [(f"{artist} - {title}".strip(" -"), f"ytsearch1:{artist} {title}".strip(), track_url)]
        if not self.spotify:
            raise ValueError("Spotify playlists and albums require SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET")
        if entity_type == "playlist":
            metadata = await asyncio.to_thread(self.spotify.playlist, entity_id)
            collection_name = metadata.get("name") or "Spotify Playlist"
            items = await asyncio.to_thread(self.spotify.playlist_items, entity_id, limit=50)
        else:
            metadata = await asyncio.to_thread(self.spotify.album, entity_id)
            collection_name = metadata.get("name") or "Spotify Album"
            items = await asyncio.to_thread(self.spotify.album_tracks, entity_id, limit=50)
        tracks = []
        for item in items.get("items", []):
            track = item.get("track") or item.get("item") or item
            artists = " ".join(artist["name"] for artist in track.get("artists", []))
            if track.get("name"):
                title = f"{artists} - {track['name']}".strip(" -")
                if track.get("id"):
                    tracks.append((title, f"ytsearch1:{title}", f"https://open.spotify.com/track/{track['id']}"))
        if not tracks:
            raise ValueError(f"{collection_name} is empty or unavailable")
        return tracks

    async def prepare(self, track: Track, volume: float, audio_filter: str = "normal") -> discord.AudioSource:
        executable = os.getenv("FFMPEG_PATH") or shutil.which("ffmpeg") or await asyncio.to_thread(get_ffmpeg_exe)
        if track.platform == "Test":
            pcm = discord.FFmpegPCMAudio(
                "sine=frequency=660:duration=4", executable=executable,
                before_options="-nostdin -f lavfi", options="-vn -loglevel error",
            )
            return AudioStream(pcm, volume=0.6)

        cancelled = threading.Event()
        try:
            try:
                return await asyncio.to_thread(
                    self._prepare_music, track, volume, audio_filter, executable, cancelled
                )
            except (yt_dlp.utils.DownloadError, ValueError, RuntimeError):
                for url in track.alternatives:
                    if cancelled.is_set():
                        raise
                    candidate = replace(track, query=url, url=url, thumbnail=None, duration=None)
                    try:
                        stream = await asyncio.to_thread(
                            self._prepare_music, candidate, volume, audio_filter, executable, cancelled
                        )
                    except (yt_dlp.utils.DownloadError, ValueError, RuntimeError):
                        continue
                    track.query, track.url, track.title = candidate.query, candidate.url, candidate.title
                    track.duration, track.thumbnail = candidate.duration, candidate.thumbnail
                    track.alternatives = ()
                    return stream
                if not track.fallback_search:
                    raise
                logger.warning("Primary audio unavailable, trying SoundCloud search")
                results = await self.resolve("sc:" + track.fallback_search, limit=1)
                if not results:
                    raise
                info = results[0]
                track.query, track.title, track.url = info.query, info.title, info.url
                track.platform = "SoundCloud (fallback)"
                track.duration, track.thumbnail = info.duration, info.thumbnail
                track.fallback_search = None
                track.alternatives = ()
                return await asyncio.to_thread(
                    self._prepare_music, track, volume, audio_filter, executable, cancelled
                )
        finally:
            cancelled.set()

    def _prepare_music(self, track, volume, audio_filter, executable, cancelled):
        directory = tempfile.TemporaryDirectory(prefix="sona-audio-", ignore_cleanup_errors=True)
        try:
            def progress(status):
                if cancelled.is_set() or status.get("downloaded_bytes", 0) > 128 * 1024**2:
                    raise yt_dlp.utils.DownloadCancelled()

            options = self._base_options(flat=False, playlist=False, limit=1)
            options.update(
                check_formats="selected", skip_download=False, noprogress=True,
                outtmpl=str(Path(directory.name) / "audio.%(ext)s"),
                progress_hooks=[progress], max_filesize=128 * 1024**2,
                match_filter=lambda info, **kw: "live" if info.get("is_live") else None,
            )
            data = self._run_extract(track.query, options)
            if "entries" in data:
                data = next((entry for entry in data["entries"] if entry), {})
            if cancelled.is_set():
                raise yt_dlp.utils.DownloadCancelled()
            if data.get("is_live"):
                live_options = self._base_options(flat=False, playlist=False, limit=1)
                data = self._run_extract(data.get("webpage_url") or track.query, live_options)
                url = data.get("url", "")
                if not url.startswith(("https://", "http://")):
                    raise ValueError("Live stream unavailable.")
            else:
                downloads = data.get("requested_downloads") or [data]
                path = Path(downloads[0].get("filepath") or "")
                if not path.is_file() or not path.stat().st_size:
                    raise ValueError("No audio file downloaded.")
                url = str(path)
            stream = self._open_music(track, data, url, executable, audio_filter, volume)
            stream.directory = directory
            if cancelled.is_set():
                stream.cleanup()
                raise yt_dlp.utils.DownloadCancelled()
            return stream
        except BaseException:
            directory.cleanup()
            raise

    @staticmethod
    def _open_music(track, data, url, executable, audio_filter, volume):
        track.title = data.get("title") or track.title
        track.url = data.get("webpage_url") or track.url
        track.thumbnail = data.get("thumbnail") or track.thumbnail
        if data.get("duration") is not None:
            track.duration = int(data["duration"])

        before = ("-nostdin -loglevel error -rw_timeout 15000000 "
                  "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5")
        headers = data.get("http_headers") or {}
        for header, flag in (("User-Agent", "-user_agent"), ("Referer", "-referer")):
            if headers.get(header):
                before += f" {flag} {shlex.quote(headers[header])}"
        effect = FILTERS.get(audio_filter)
        pcm = discord.FFmpegPCMAudio(
            url, executable=executable,
            before_options=before if data.get("is_live") else "-nostdin -loglevel error",
            options="-vn" + (f" -af {effect}" if effect else ""),
        )
        stream = AudioStream(pcm, volume=volume)
        try:
            # Trim only digital silence in recorded files. Never block waiting on live audio.
            for _ in range(1 if data.get("is_live") else 1500):
                stream.first = pcm.read()
                if not stream.first or audioop.max(stream.first, 2):
                    break
            if not stream.first:
                raise RuntimeError("No audio frames received.")
            if not data.get("is_live") and not audioop.max(stream.first, 2):
                raise RuntimeError("The first 30 seconds of this recording are silent.")
            return stream
        except BaseException:
            stream.cleanup()
            raise


class AudioStream(discord.PCMVolumeTransformer):
    frames = 0
    peak = 0
    first = None
    directory = None

    def cleanup(self):
        pipe = getattr(self.original, "_stdout", None)
        try:
            super().cleanup()
        finally:
            if pipe:
                pipe.close()
            if self.directory:
                self.directory.cleanup()
                self.directory = None

    def read(self) -> bytes:
        if self.first is not None:
            frame = audioop.mul(self.first, 2, self.volume)
            self.first = None
        else:
            frame = super().read()
        if frame:
            self.frames += 1
            self.peak = max(self.peak, audioop.max(frame, 2))
            if self.frames == 50:
                logger.info("PCM frames=50 peak=%s volume=%.2f", self.peak, self.volume)
        elif not self.frames or getattr(self.original, "_current_error", None):
            raise RuntimeError("FFmpeg could not read the audio stream.")
        return frame
