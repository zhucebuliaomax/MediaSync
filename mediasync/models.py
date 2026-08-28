from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class ExternalId:
    provider: str
    value: str


@dataclass(frozen=True)
class MediaEvent:
    source: str
    event_type: str
    media_type: str
    title: str
    user: str
    external_ids: tuple[ExternalId, ...]
    idempotency_key: str
    season_number: int | None = None
    episode_number: int | None = None
    rating: float | None = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class MarkerResult:
    service: str
    success: bool
    message: str
    item_uuid: str | None = None


@dataclass(frozen=True)
class ResolvedMedia:
    media_type: str
    tmdb_id: int
    title: str
    desired_status: str | None
    season_number: int | None = None
    episode_number: int | None = None
    is_last_episode: bool | None = None


@dataclass(frozen=True)
class StandardMedia:
    """Provider-neutral media details handed to annotation plugins."""

    media_type: str
    tmdb_id: int
    title: str
    external_ids: tuple[ExternalId, ...] = ()
    source_media_type: str | None = None
    season_number: int | None = None
    episode_number: int | None = None
    is_last_episode: bool | None = None


@dataclass(frozen=True)
class AnnotationRequest:
    """Stable boundary between SyncCore and an annotation plugin."""

    schema_version: str
    event_key: str
    source: str
    source_event: str
    user: str
    occurred_at: datetime
    media: StandardMedia
    status: str | None = None
    rating: float | None = None

    def capabilities(self) -> frozenset[str]:
        values: set[str] = set()
        if self.status:
            values.add(self.status)
        if self.rating is not None:
            values.add("rating")
        return frozenset(values)
