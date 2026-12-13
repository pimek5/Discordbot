"""Discord now-playing card and controls for a single playback task."""

import asyncio
import random
from datetime import datetime, timezone

import discord


def now_playing(track, volume, avatar, timestamp, paused=False):
    title = discord.utils.escape_markdown(track.title[:300])
    description = f"**[{title}]({track.url})**" if track.url.startswith(("https://", "http://")) else f"**{title}**"
    embed = discord.Embed(
        title="⏸️ Paused" if paused else "🎵 Now Playing",
        description=description,
        color=0xF5B642 if paused else 0x2ECC71,
        timestamp=timestamp,
    )
    if track.thumbnail:
        embed.set_thumbnail(url=track.thumbnail)
    embed.add_field(name="👤 Added by", value=track.requester_mention)
    embed.add_field(name="⏱️ Duration", value=track.duration_label)
    embed.add_field(name="🌐 Source", value=track.platform)
    embed.add_field(name="🔊 Volume", value=f"{volume}%", inline=False)
    embed.set_footer(text="DJ Sona Music", icon_url=avatar)
    return embed


class VolumeInput(discord.ui.Modal, title="Set volume"):
    level = discord.ui.TextInput(label="Volume (0–100%)", max_length=3)

    def __init__(self, panel):
        super().__init__(timeout=120)
        self.panel = panel
        self.level.default = str(panel.volume)

    async def on_submit(self, interaction):
        if not await self.panel.interaction_check(interaction):
            return
        value = self.level.value.strip()
        if not value.isdecimal() or int(value) > 100:
            await interaction.response.send_message("Enter a whole number from 0 to 100.", ephemeral=True)
            return
        await self.panel.change_volume(interaction, int(value))


class PlayerControls(discord.ui.View):
    def __init__(self, cog, player):
        super().__init__(timeout=None)
        self.cog = cog
        self.player = player
        self.track = player.queue.current
        self.playback = player.task
        self.timestamp = datetime.now(timezone.utc)
        self.message = None
        self.lock = asyncio.Lock()

    @property
    def volume(self):
        return round(self.player.queue.volume * 100)

    def render(self):
        voice = self.player.guild.voice_client
        paused = bool(voice and voice.is_paused())
        self.toggle.label = "Resume" if paused else "Pause"
        self.previous.disabled = len(self.player.recent) < 2
        self.quieter.disabled = self.volume == 0
        self.louder.disabled = self.volume == 100
        mode = self.player.queue.loop_mode
        self.loop.label = {"off": "Loop", "track": "Loop Track", "queue": "Loop Queue"}[mode]
        self.loop.style = discord.ButtonStyle.secondary if mode == "off" else discord.ButtonStyle.success
        return now_playing(self.track, self.volume, self.cog.bot.user.display_avatar.url, self.timestamp, paused)

    def attach(self, message):
        self.message = message
        self.cog.panels.add(self)
        self.playback.add_done_callback(lambda _: asyncio.create_task(self.retire()))

    async def retire(self):
        self.cog.panels.discard(self)
        super().stop()
        async with self.lock:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass

    async def refresh(self):
        async with self.lock:
            if self.player.queue.current is self.track and not self.is_finished():
                try:
                    await self.message.edit(embed=self.render(), view=self)
                except discord.HTTPException:
                    super().stop()
                    self.cog.panels.discard(self)

    async def interaction_check(self, interaction):
        if self.player.queue.current is not self.track or self.is_finished():
            await interaction.response.send_message("This track has ended. Use /np for the current player.", ephemeral=True)
            return False
        return await self.cog._guard(interaction) and bool(await self.cog._require_current_voice(interaction))

    async def update(self, interaction):
        await interaction.response.defer()
        await self.cog.refresh_panels(self.player.guild.id)

    async def change_volume(self, interaction, percent):
        self.cog.set_volume(self.player.guild.id, percent)
        await self.update(interaction)

    @discord.ui.button(label="Pause", style=discord.ButtonStyle.primary, row=0)
    async def toggle(self, interaction, button):
        voice = self.player.guild.voice_client
        if voice.is_paused():
            voice.resume()
        else:
            voice.pause()
        await self.update(interaction)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.primary, row=0)
    async def previous(self, interaction, button):
        if self.player.previous():
            await interaction.response.defer()
        else:
            await interaction.response.send_message("No previous track in this session.", ephemeral=True)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.primary, row=0)
    async def skip(self, interaction, button):
        self.player.skip()
        await interaction.response.defer()

    @discord.ui.button(label="Stop", style=discord.ButtonStyle.danger, row=0)
    async def stop_playback(self, interaction, button):
        self.player.stop()
        await interaction.response.defer()

    @discord.ui.button(label="Shuffle", row=0)
    async def shuffle(self, interaction, button):
        tracks = self.player.queue.tracks
        if len(tracks) < 2:
            await interaction.response.send_message("Queue at least two more tracks to shuffle.", ephemeral=True)
            return
        random.shuffle(tracks)
        await interaction.response.send_message("Queue shuffled.", ephemeral=True)

    @discord.ui.button(label="Loop", row=1)
    async def loop(self, interaction, button):
        queue = self.player.queue
        queue.loop_mode = {"off": "track", "track": "queue", "queue": "off"}[queue.loop_mode]
        await self.update(interaction)

    @discord.ui.button(label="Volume", row=1)
    async def volume_input(self, interaction, button):
        await interaction.response.send_modal(VolumeInput(self))

    @discord.ui.button(label="−10%", emoji="🔉", row=1)
    async def quieter(self, interaction, button):
        await self.change_volume(interaction, self.volume - 10)

    @discord.ui.button(label="+10%", emoji="🔊", row=1)
    async def louder(self, interaction, button):
        await self.change_volume(interaction, self.volume + 10)
