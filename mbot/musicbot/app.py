"""Bot bootstrap and application lifecycle."""

from __future__ import annotations

import logging

import discord
from discord.ext import commands

from .cog import COMMAND_NAMES, MusicCog
from .config import Settings
from .database import MusicDatabase


class MusicBot(commands.Bot):
    def __init__(self, settings: Settings):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents,
                         activity=discord.Game("DJ Sona • /play"),
                         allowed_mentions=discord.AllowedMentions.none())
        self.settings = settings
        self.database = MusicDatabase(settings.database_path)

    async def setup_hook(self) -> None:
        await self.add_cog(MusicCog(self))
        registered = {command.name for command in self.tree.get_commands()}
        missing = set(COMMAND_NAMES) - registered
        if missing:
            raise RuntimeError(f"Slash command registration is incomplete: {sorted(missing)}")
        synced = await self.tree.sync()
        logging.getLogger("DJSona").info(
            "Slash commands synchronized: %s/%s", len(synced), len(COMMAND_NAMES)
        )

    async def on_ready(self) -> None:
        import discord.voice_state

        logger = logging.getLogger("DJSona")
        logger.info(
            "Logged in as %s | discord.py=%s | DAVE=%s",
            self.user,
            discord.__version__,
            discord.voice_state.has_dave,
        )
        logger.info("Connected to %s servers", len(self.guilds))


def create_bot(settings: Settings | None = None) -> MusicBot:
    settings = settings or Settings.from_env()
    if not settings.token:
        raise RuntimeError("BOT_TOKEN is required")
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return MusicBot(settings)


def main() -> None:
    settings = Settings.from_env()
    create_bot(settings).run(settings.token, log_handler=None)
