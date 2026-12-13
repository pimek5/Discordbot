"""Per-guild queue operations with explicit transition invariants."""

from __future__ import annotations

from .models import GuildQueue, Track


class QueueStore:
    def __init__(self) -> None:
        self._queues: dict[int, GuildQueue] = {}

    def for_guild(self, guild_id: int) -> GuildQueue:
        return self._queues.setdefault(guild_id, GuildQueue())

    def enqueue(self, guild_id: int, tracks: list[Track]) -> int:
        queue = self.for_guild(guild_id)
        queue.tracks.extend(tracks)
        return len(queue.tracks)

    def pop_next(self, guild_id: int) -> Track | None:
        queue = self.for_guild(guild_id)
        if not queue.tracks:
            return None
        return queue.tracks.pop(0)
