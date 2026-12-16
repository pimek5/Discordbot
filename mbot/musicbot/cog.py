"""Slash-command application layer for music playback."""

from __future__ import annotations

import asyncio
import logging
import random

import discord
from discord import app_commands
from discord.ext import commands

from .models import GuildQueue, Track
from .panel import PlayerControls
from .queue import QueueStore
from .sources import FILTERS, SourceResolver, TrackInfo
from .voice import Player

logger = logging.getLogger("DJSona.commands")

COMMAND_NAMES = (
    "join", "leave", "play", "pause", "resume", "stop", "skip", "queue",
    "volume", "testaudio", "nowplaying", "np", "clear", "loop", "autoplay",
    "shuffle", "remove", "move", "swap", "filter", "favorite", "favorites",
    "playfav", "search", "setmusicchannel", "musicchanneloff", "247", "history",
    "stats", "help", "invite", "wrapped",
)


class MusicCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.settings = bot.settings
        self.database = bot.database
        self.resolver = SourceResolver(self.settings)
        self.queues = QueueStore()
        self.players: dict[int, Player] = {}
        self.panels: set[PlayerControls] = set()
        self.pending_searches: dict[int, object] = {}

    def set_volume(self, guild_id, percent):
        percent = min(100, max(0, percent))
        queue = self.queue_for(guild_id)
        self.database.set_setting(guild_id, "default_volume", percent)
        queue.volume = percent / 100
        if queue.current and queue.current.source:
            queue.current.source.volume = queue.volume

    async def refresh_panels(self, guild_id):
        await asyncio.gather(*(panel.refresh() for panel in self.panels if panel.player.guild.id == guild_id))

    def player(self, guild):
        if guild.id not in self.players:
            self.players[guild.id] = Player(
                guild, self.queue_for(guild.id), self.resolver, self.database,
                self._send_now_playing, self._send_text,
            )
        return self.players[guild.id]

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.id == self.bot.user.id and before.channel and not after.channel:
            player = self.players.get(member.guild.id)
            if player and not member.guild.voice_client:
                player.stop()

    async def cog_app_command_error(self, interaction, error):
        cause = getattr(error, "original", error)
        if isinstance(cause, discord.HTTPException) and cause.code in (10062, 40060):
            logger.warning("Interaction unavailable (%s). Check for another bot instance.", cause.code)
            return
        logger.error("Command failed: %s", type(cause).__name__)
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send("Command failed. Check your permissions and try again.", ephemeral=True)

    def queue_for(self, guild_id: int) -> GuildQueue:
        queue = self.queues.for_guild(guild_id)
        if queue.current is None and not queue.tracks:
            saved = self.database.get_settings(guild_id)
            queue.volume = max(0, min(100, int(saved.get("default_volume", 50)))) / 100
            queue.stay_connected = bool(saved.get("stay_connected", 0))
            queue.audio_filter = saved.get("audio_filter", "normal")
        return queue

    async def cog_unload(self) -> None:
        for player in self.players.values():
            player.stop()
            if player.idle:
                player.idle.cancel()
        self.resolver.close()

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild:
            await interaction.response.send_message("This command is only available in a server.", ephemeral=True)
            return False
        required = self.database.get_settings(interaction.guild.id).get("music_channel_id")
        if required and interaction.channel_id != int(required):
            await interaction.response.send_message(f"Use music commands in <#{required}>.", ephemeral=True)
            return False
        return True

    async def _defer(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()

    async def _connect(self, interaction: discord.Interaction) -> discord.VoiceClient | None:
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            await interaction.followup.send("Join a voice channel first.", ephemeral=True)
            return None
        channel = member.voice.channel
        me = interaction.guild.me
        permissions = channel.permissions_for(me)
        if not (permissions.view_channel and permissions.connect and permissions.speak):
            await interaction.followup.send("DJ Sona needs View Channel, Connect and Speak permissions.", ephemeral=True)
            return None
        try:
            voice = await self.player(interaction.guild).connect(channel)
        except ValueError as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return None
        except Exception:
            logger.exception("Voice connection failed for guild %s", interaction.guild.id)
            await interaction.followup.send("Could not connect to the voice channel.", ephemeral=True)
            return None
        if me.voice and (me.voice.mute or me.voice.self_mute or me.voice.suppress):
            await interaction.followup.send("Unmute DJ Sona or invite her to speak on stage.", ephemeral=True)
            return None
        return voice

    @staticmethod
    def _track(info: TrackInfo, member: discord.Member) -> Track:
        return Track(
            query=info.query,
            title=info.title,
            url=info.url,
            requester_id=member.id,
            requester_name=member.display_name,
            requester_mention=member.mention,
            duration=info.duration,
            thumbnail=info.thumbnail,
            platform=info.platform,
            fallback_search=info.fallback_search,
            alternatives=info.alternatives,
        )

    async def _send_text(self, guild: discord.Guild, content: str) -> None:
        channel = guild.get_channel_or_thread(self.queue_for(guild.id).text_channel_id or 0)
        if channel and hasattr(channel, "send"):
            try:
                await channel.send(content)
            except discord.HTTPException:
                logger.debug("Unable to send queue status to guild %s", guild.id)

    async def _send_now_playing(self, guild: discord.Guild, track: Track) -> None:
        queue = self.queue_for(guild.id)
        channel = guild.get_channel_or_thread(queue.text_channel_id or 0)
        if not channel or not hasattr(channel, "send"):
            return
        panel = PlayerControls(self, self.player(guild))
        try:
            panel.attach(await channel.send(embed=panel.render(), view=panel))
        except discord.HTTPException:
            logger.debug("Could not send now-playing message for guild %s", guild.id)

    async def _require_current_voice(self, interaction: discord.Interaction) -> discord.VoiceClient | None:
        guild = interaction.guild
        voice = guild.voice_client if guild else None
        member = interaction.user
        if not voice or not isinstance(member, discord.Member) or not member.voice:
            await interaction.response.send_message("Connect to the bot's voice channel first.", ephemeral=True)
            return None
        if member.voice.channel != voice.channel:
            await interaction.response.send_message("Join the same voice channel as the bot.", ephemeral=True)
            return None
        return voice

    @app_commands.command(name="join", description="Join your voice channel")
    async def join(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self._defer(interaction)
        voice = await self._connect(interaction)
        if voice:
            await interaction.followup.send("Connected to your voice channel.")

    @app_commands.command(name="leave", description="Disconnect from voice")
    async def leave(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        if await self._require_current_voice(interaction):
            await self._defer(interaction)
            await self.player(interaction.guild).disconnect()
            await interaction.followup.send("Disconnected.")

    @app_commands.command(name="play", description="Play a YouTube, SoundCloud, or Spotify link or search")
    @app_commands.describe(url="Type a song for YouTube suggestions, use spotify:artist title, or paste a link")
    async def play(self, interaction: discord.Interaction, url: str) -> None:
        await self._play_query(interaction, url)

    @play.autocomplete("url")
    async def play_suggestions(self, interaction: discord.Interaction, current: str):
        user_id = interaction.user.id
        marker = object()
        self.pending_searches[user_id] = marker
        try:
            query = current.strip()
            spotify = query.lower().startswith(("spotify:", "sp:"))
            if spotify or query.lower().startswith(("yt:", "youtube:")):
                query = query.split(":", 1)[1].strip()
            if not 3 <= len(query) <= 160 or "://" in query or query.lower().startswith(
                ("sc:", "soundcloud:", "track:", "album:", "playlist:", "www.", "youtu.be/", "youtube.com/")
            ):
                return []
            await asyncio.sleep(0.3)
            if self.pending_searches.get(user_id) is not marker:
                return []
            async with asyncio.timeout(2.1):
                matches = await self.resolver.spotify_search(query) if spotify else []
                if not matches:
                    matches = await self.resolver.youtube_search(query)
            if self.pending_searches.get(user_id) is not marker:
                return []
            return [app_commands.Choice(name=f"{track.platform.split(' →')[0]} • {track.title}"[:100], value=track.url)
                    for track in matches[:5] if len(track.url) <= 100]
        except Exception as error:
            logger.debug("Autocomplete unavailable: %s", type(error).__name__)
            return []
        finally:
            if self.pending_searches.get(user_id) is marker:
                del self.pending_searches[user_id]

    async def _play_query(self, interaction: discord.Interaction, url: str) -> None:
        if not await self._guard(interaction):
            return
        await self._defer(interaction)
        player = self.player(interaction.guild)
        version = player.generation
        async with player.requests:
            if version != player.generation:
                await interaction.followup.send("Cancelled.")
                return
            voice = await self._connect(interaction)
            if not voice:
                return
            try:
                playlist = any(marker in url.lower() for marker in ("list=", "/playlist/", "/sets/", "spotify:playlist:"))
                infos = await asyncio.wait_for(self.resolver.resolve(url, playlist=playlist), timeout=60)
            except Exception as error:
                logger.warning("Lookup failed: %s", type(error).__name__)
                await interaction.followup.send("Could not load music. Check the link or enter a song title.", ephemeral=True)
                return
            if version != player.generation or not voice.is_connected():
                await interaction.followup.send("Cancelled.")
                return
            if not infos:
                await interaction.followup.send("No results found.")
                return
            if player.queue.volume == 0:
                await interaction.followup.send("Volume is at 0%. Use /volume 50 to turn it up.", ephemeral=True)
                return
            player.queue.text_channel_id = interaction.channel_id
            player.queue.tracks.extend(self._track(info, interaction.user) for info in infos)
            player.start()
            title = discord.utils.escape_markdown(infos[0].title[:120])
            message = f"Queued **{title}**" + (f" and {len(infos) - 1} more." if len(infos) > 1 else ".")
            if url.strip().lower().startswith(("spotify:", "sp:")) and not infos[0].platform.startswith("Spotify"):
                message = f"Spotify returned no matches or is unavailable. Using {infos[0].platform}. {message}"
            await interaction.followup.send(message)

    @app_commands.command(name="pause", description="Pause playback")
    async def pause(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        voice = await self._require_current_voice(interaction)
        if voice and voice.is_playing():
            voice.pause()
            await interaction.response.send_message("Paused.")
            await self.refresh_panels(interaction.guild.id)
        elif voice:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    @app_commands.command(name="resume", description="Resume playback")
    async def resume(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        voice = await self._require_current_voice(interaction)
        if voice and voice.is_paused():
            voice.resume()
            await interaction.response.send_message("Resumed.")
            await self.refresh_panels(interaction.guild.id)
        elif voice:
            await interaction.response.send_message("Playback is not paused.", ephemeral=True)

    @app_commands.command(name="stop", description="Stop playback and clear the queue")
    async def stop(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        if await self._require_current_voice(interaction):
            self.player(interaction.guild).stop()
            await interaction.response.send_message("Playback stopped and queue cleared.")

    @app_commands.command(name="skip", description="Skip the current track")
    async def skip(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        voice = await self._require_current_voice(interaction)
        if voice and self.player(interaction.guild).skip():
            await interaction.response.send_message("Skipped.")
        elif voice:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)

    @app_commands.command(name="queue", description="Show the current queue")
    async def show_queue(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        queue = self.queue_for(interaction.guild.id)
        lines = []
        if queue.current:
            lines.append(f"**Now:** [{queue.current.title}]({queue.current.url}) `[{queue.current.duration_label}]`")
        lines.extend(
            f"`{index}.` [{track.title}]({track.url}) `[{track.duration_label}]`"
            for index, track in enumerate(queue.tracks[:15], 1)
        )
        embed = discord.Embed(title=f"Queue · {len(queue.tracks)} upcoming", description="\n".join(lines) or "Queue is empty.", color=discord.Color.blurple())
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="volume", description="Set playback volume from 0 to 100")
    async def volume(self, interaction: discord.Interaction, volume: app_commands.Range[int, 0, 100]) -> None:
        if not await self._guard(interaction):
            return
        if interaction.guild.voice_client and not await self._require_current_voice(interaction):
            return
        self.set_volume(interaction.guild.id, volume)
        await interaction.response.send_message(f"Volume set to {volume}%.", ephemeral=True)
        await self.refresh_panels(interaction.guild.id)

    @app_commands.command(name="testaudio", description="Send a diagnostic tone through the music voice path")
    async def testaudio(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        await self._defer(interaction)
        voice = await self._connect(interaction)
        if not voice:
            return
        player = self.player(interaction.guild)
        if player.task or player.queue.tracks:
            await interaction.followup.send("Stop playback before testing audio.", ephemeral=True)
            return
        player.queue.text_channel_id = interaction.channel_id
        player.queue.tracks.append(self._track(TrackInfo("", "DJ Sona Audio Test", "", 4, None, "Test"), interaction.user))
        player.start()
        task = player.task
        if not task:
            await interaction.followup.send("Voice connection lost.", ephemeral=True)
            return
        await interaction.followup.send("Playing a four-second test tone.", ephemeral=True)
        try:
            report = await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
            report = "Audio test cancelled."
        await interaction.followup.send(report or "Audio test complete.", ephemeral=True)

    @app_commands.command(name="nowplaying", description="Show the current track")
    async def nowplaying(self, interaction: discord.Interaction) -> None:
        await self._show_nowplaying(interaction)

    async def _show_nowplaying(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        queue = self.queue_for(interaction.guild.id)
        if not queue.current:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        voice = interaction.guild.voice_client
        if queue.current.platform == "Test" or not voice or not (voice.is_playing() or voice.is_paused()):
            await interaction.response.send_message("The music player is not ready yet.", ephemeral=True)
            return
        panel = PlayerControls(self, self.player(interaction.guild))
        response = await interaction.response.send_message(embed=panel.render(), view=panel)
        message_id = response.message_id or (await interaction.original_response()).id
        panel.attach(interaction.channel.get_partial_message(message_id))

    @app_commands.command(name="np", description="Alias for nowplaying")
    async def np(self, interaction: discord.Interaction) -> None:
        await self._show_nowplaying(interaction)

    @app_commands.command(name="clear", description="Clear upcoming tracks")
    async def clear(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        queue = self.queue_for(interaction.guild.id)
        count = len(queue.tracks)
        queue.tracks.clear()
        await interaction.response.send_message(f"Removed {count} upcoming track(s).")

    @app_commands.command(name="loop", description="Set repeat mode")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Off", value="off"),
        app_commands.Choice(name="Current track", value="track"),
        app_commands.Choice(name="Queue", value="queue"),
    ])
    async def loop(self, interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
        if not await self._guard(interaction):
            return
        self.queue_for(interaction.guild.id).loop_mode = mode.value
        await interaction.response.send_message(f"Repeat mode: **{mode.name}**.")
        await self.refresh_panels(interaction.guild.id)

    @app_commands.command(name="autoplay", description="Toggle related-track autoplay")
    async def autoplay(self, interaction: discord.Interaction, enabled: bool) -> None:
        if not await self._guard(interaction):
            return
        self.queue_for(interaction.guild.id).autoplay = enabled
        await interaction.response.send_message(f"Autoplay {'enabled' if enabled else 'disabled'}.")

    @app_commands.command(name="shuffle", description="Shuffle upcoming tracks")
    async def shuffle(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        random.shuffle(self.queue_for(interaction.guild.id).tracks)
        await interaction.response.send_message("Queue shuffled.")

    @app_commands.command(name="remove", description="Remove a track by queue position")
    async def remove(self, interaction: discord.Interaction, position: app_commands.Range[int, 1, 1000]) -> None:
        if not await self._guard(interaction):
            return
        queue = self.queue_for(interaction.guild.id)
        if position > len(queue.tracks):
            await interaction.response.send_message("That position is not in the queue.", ephemeral=True)
            return
        track = queue.tracks.pop(position - 1)
        await interaction.response.send_message(f"Removed **{track.title}**.")

    @app_commands.command(name="move", description="Move a track in the queue")
    async def move(self, interaction: discord.Interaction, from_position: app_commands.Range[int, 1, 1000], to_position: app_commands.Range[int, 1, 1000]) -> None:
        if not await self._guard(interaction):
            return
        tracks = self.queue_for(interaction.guild.id).tracks
        if from_position > len(tracks) or to_position > len(tracks):
            await interaction.response.send_message("A queue position is out of range.", ephemeral=True)
            return
        tracks.insert(to_position - 1, tracks.pop(from_position - 1))
        await interaction.response.send_message(f"Moved track to position {to_position}.")

    @app_commands.command(name="swap", description="Swap two queue positions")
    async def swap(self, interaction: discord.Interaction, first_position: app_commands.Range[int, 1, 1000], second_position: app_commands.Range[int, 1, 1000]) -> None:
        if not await self._guard(interaction):
            return
        tracks = self.queue_for(interaction.guild.id).tracks
        if max(first_position, second_position) > len(tracks):
            await interaction.response.send_message("A queue position is out of range.", ephemeral=True)
            return
        tracks[first_position - 1], tracks[second_position - 1] = tracks[second_position - 1], tracks[first_position - 1]
        await interaction.response.send_message("Queue positions swapped.")

    @app_commands.command(name="filter", description="Set an audio filter for the current queue")
    @app_commands.choices(preset=[
        app_commands.Choice(name="Normal", value="normal"),
        app_commands.Choice(name="Bass boost", value="bassboost"),
        app_commands.Choice(name="Nightcore", value="nightcore"),
        app_commands.Choice(name="Vaporwave", value="vaporwave"),
        app_commands.Choice(name="8D", value="8d"),
        app_commands.Choice(name="Treble", value="treble"),
        app_commands.Choice(name="Vibrato", value="vibrato"),
    ])
    async def filter(self, interaction: discord.Interaction, preset: app_commands.Choice[str]) -> None:
        if not await self._guard(interaction):
            return
        queue = self.queue_for(interaction.guild.id)
        queue.audio_filter = preset.value if preset.value in FILTERS else "normal"
        self.database.set_setting(interaction.guild.id, "audio_filter", queue.audio_filter)
        text = f"Filter set to **{preset.name}** for queued tracks."
        if queue.current:
            text += " The current track is unchanged."
        await interaction.response.send_message(text)

    @app_commands.command(name="favorite", description="Save the current track to your favorites")
    async def favorite(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        track = self.queue_for(interaction.guild.id).current
        if not track:
            await interaction.response.send_message("Nothing is playing.", ephemeral=True)
            return
        added = self.database.add_favorite(interaction.guild.id, interaction.user.id, track.title, track.url)
        await interaction.response.send_message("Added to favorites." if added else "Already in your favorites.", ephemeral=True)

    @app_commands.command(name="favorites", description="List your saved tracks")
    async def favorites(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        rows = self.database.favorites(interaction.guild.id, interaction.user.id)
        if not rows:
            await interaction.response.send_message("You do not have any favorites yet.", ephemeral=True)
            return
        text = "\n".join(f"`{i}.` [{row['title']}]({row['url']})" for i, row in enumerate(rows[:20], 1))
        await interaction.response.send_message(embed=discord.Embed(title="Favorites", description=text), ephemeral=True)

    @app_commands.command(name="playfav", description="Play a favorite by its list number")
    async def playfav(self, interaction: discord.Interaction, number: app_commands.Range[int, 1, 100]) -> None:
        if not await self._guard(interaction):
            return
        rows = self.database.favorites(interaction.guild.id, interaction.user.id)
        if number > len(rows):
            await interaction.response.send_message("Favorite number not found.", ephemeral=True)
            return
        await self._play_query(interaction, rows[number - 1]["url"])

    @app_commands.command(name="search", description="Search YouTube and SoundCloud")
    async def search(self, interaction: discord.Interaction, query: str) -> None:
        if not await self._guard(interaction):
            return
        await self._defer(interaction)
        try:
            if query.lower().startswith(("sc:", "soundcloud:")):
                source_query = "scsearch5:" + query.split(":", 1)[1].strip()
            else:
                text = query.split(":", 1)[1] if query.lower().startswith(("yt:", "youtube:")) else query
                source_query = f"ytsearch5:{text.strip()}"
            infos = await self.resolver.resolve(source_query, limit=5)
            if not infos:
                await interaction.followup.send("No results found.", ephemeral=True)
                return
            lines = [f"`{index}.` [{discord.utils.escape_markdown(item.title[:90])}]({item.url}) · {item.platform}" for index, item in enumerate(infos, 1)]
            await interaction.followup.send("\n".join(lines) + "\nUse `/play` with the result URL or title.", ephemeral=True)
        except Exception as error:
            await interaction.followup.send("Search failed. Please try again.", ephemeral=True)

    @app_commands.command(name="setmusicchannel", description="Restrict music commands to a text channel")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setmusicchannel(self, interaction: discord.Interaction, channel: discord.TextChannel) -> None:
        if not await self._guard(interaction):
            return
        self.database.set_setting(interaction.guild.id, "music_channel_id", channel.id)
        await interaction.response.send_message(f"Music commands are restricted to {channel.mention}.")

    @app_commands.command(name="musicchanneloff", description="Remove the music channel restriction")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def musicchanneloff(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        self.database.set_setting(interaction.guild.id, "music_channel_id", None)
        await interaction.response.send_message("Music channel restriction disabled.")

    @app_commands.command(name="247", description="Keep the bot connected when the queue is empty")
    async def stay_connected(self, interaction: discord.Interaction, enabled: bool) -> None:
        if not await self._guard(interaction):
            return
        queue = self.queue_for(interaction.guild.id)
        queue.stay_connected = enabled
        self.player(interaction.guild).schedule_idle()
        self.database.set_setting(interaction.guild.id, "stay_connected", int(enabled))
        await interaction.response.send_message(f"24/7 mode {'enabled' if enabled else 'disabled'}.")

    @app_commands.command(name="history", description="Show recently played tracks")
    async def history(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        rows = self.database.history(interaction.guild.id, 15)
        text = "\n".join(f"`{index}.` [{row['title']}]({row['url']}) · {row['username']}" for index, row in enumerate(rows, 1))
        await interaction.response.send_message(embed=discord.Embed(title="Recently played", description=text or "No playback history yet."))

    @app_commands.command(name="stats", description="Show music playback statistics")
    async def stats(self, interaction: discord.Interaction) -> None:
        if not await self._guard(interaction):
            return
        data = self.database.stats(interaction.guild.id)
        hours, remainder = divmod(data["seconds"], 3600)
        minutes = remainder // 60
        embed = discord.Embed(title="Server music stats", color=discord.Color.blurple())
        embed.add_field(name="Tracks played", value=str(data["plays"]))
        embed.add_field(name="Listening time", value=f"{hours}h {minutes}m")
        if data["top_tracks"]:
            embed.add_field(name="Top tracks", value="\n".join(f"{row['title']} · {row['plays']}" for row in data["top_tracks"]), inline=False)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="help", description="Show available music commands")
    async def help(self, interaction: discord.Interaction) -> None:
        groups = {
            "Playback": "/join, /play, /search, /np, /nowplaying, /pause, /resume, /skip, /stop, /leave",
            "Queue": "/queue, /clear, /shuffle, /remove, /move, /swap, /loop, /autoplay",
            "Personal": "/favorite, /favorites, /playfav, /history, /stats, /wrapped, /invite",
            "Settings": "/volume, /filter, /247, /setmusicchannel, /musicchanneloff, /testaudio",
        }
        embed = discord.Embed(
            title="DJ Sona • Commands", color=discord.Color.blurple(),
            description="Type a title in /play for YouTube suggestions. Use spotify: for Spotify. "
                        "Audio comes from YouTube or SoundCloud.",
        )
        for title, commands_text in groups.items():
            embed.add_field(name=title, value=commands_text, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="invite", description="Generate an invite link for this bot")
    async def invite(self, interaction: discord.Interaction) -> None:
        app_id = self.bot.application_id or self.bot.user.id
        permissions = discord.Permissions(view_channel=True, send_messages=True, embed_links=True, connect=True, speak=True)
        url = discord.utils.oauth_url(app_id, permissions=permissions, scopes=("bot", "applications.commands"))
        await interaction.response.send_message(f"[Invite this bot]({url})", ephemeral=True)

    @app_commands.command(name="wrapped", description="Show your listening summary")
    @app_commands.choices(scope=[
        app_commands.Choice(name="My stats", value="user"),
        app_commands.Choice(name="Server stats", value="server"),
    ])
    async def wrapped(self, interaction: discord.Interaction, scope: app_commands.Choice[str]) -> None:
        if not await self._guard(interaction):
            return
        user_id = interaction.user.id if scope.value == "user" else None
        data = self.database.stats(interaction.guild.id, user_id)
        title = "Your listening summary" if user_id else "Server listening summary"
        embed = discord.Embed(title=title, color=discord.Color.green())
        embed.add_field(name="Tracks", value=str(data["plays"]))
        embed.add_field(name="Listening time", value=f"{data['seconds'] // 3600}h {(data['seconds'] % 3600) // 60}m")
        if data["top_tracks"]:
            embed.add_field(name="Top tracks", value="\n".join(f"{row['title']} · {row['plays']}" for row in data["top_tracks"]), inline=False)
        await interaction.response.send_message(embed=embed)
