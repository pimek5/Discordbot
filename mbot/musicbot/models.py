"""Domain models shared by queue, sources, and commands."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(slots=True)
class Track:
    query: str
    title: str
    url: str
    requester_id: int
    requester_name: str
    requester_mention: str
    duration: int | None = None
    thumbnail: str | None = None
    platform: str = "YouTube"
    fallback_search: str | None = None
    alternatives: tuple[str, ...] = ()
    source: Any = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def duration_label(self) -> str:
        if self.duration is None:
            return "Live / unknown"
        minutes, seconds = divmod(max(0, int(self.duration)), 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"

    def unloaded_copy(self) -> "Track":
        return Track(
            query=self.query,
            title=self.title,
            url=self.url,
            requester_id=self.requester_id,
            requester_name=self.requester_name,
            requester_mention=self.requester_mention,
            duration=self.duration,
            thumbnail=self.thumbnail,
            platform=self.platform,
            fallback_search=self.fallback_search,
        )


@dataclass(slots=True)
class GuildQueue:
    tracks: list[Track] = field(default_factory=list)
    current: Track | None = None
    volume: float = 0.5
    loop_mode: str = "off"
    autoplay: bool = False
    stay_connected: bool = False
    audio_filter: str = "normal"
    text_channel_id: int | None = None
    control_message_id: int | None = None
