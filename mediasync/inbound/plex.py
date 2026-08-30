from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

from mediasync.models import ExternalId, MediaEvent


class PlexPayloadError(ValueError):
    pass


_GUID_PATTERNS = {
    "imdb": re.compile(r"(?:imdb://|imdb\.com/title/)(tt\d+)", re.I),
    "tmdb": re.compile(r"(?:tmdb://|themoviedb\.org/(?:movie|tv)/)(\d+)", re.I),
    "tvdb": re.compile(r"tvdb://(\d+)", re.I),
}


def _all_guids(metadata: dict[str, Any]) -> list[str]:
    values: list[str] = []
    if metadata.get("guid"):
        values.append(str(metadata["guid"]))
    for key in ("parentGuid", "grandparentGuid"):
        if metadata.get(key):
            values.append(str(metadata[key]))
    for item in metadata.get("Guid") or []:
        if isinstance(item, dict) and item.get("id"):
            values.append(str(item["id"]))
    return values


def extract_external_ids(metadata: dict[str, Any]) -> tuple[ExternalId, ...]:
    external_ids: list[ExternalId] = []
    seen: set[tuple[str, str]] = set()
    for guid in _all_guids(metadata):
        for provider, pattern in _GUID_PATTERNS.items():
            match = pattern.search(guid)
            if match and (provider, match.group(1)) not in seen:
                seen.add((provider, match.group(1)))
                external_ids.append(ExternalId(provider, match.group(1)))
    return tuple(external_ids)


def _number(value: Any, cast: type[int] | type[float]) -> int | float | None:
    if value is None or value == "":
        return None
    try:
        return cast(value)
    except (TypeError, ValueError):
        return None


def display_title(metadata: dict[str, Any], media_type: str, fallback: str) -> str:
    """Join Plex's own title fragments without reformatting season/episode labels."""
    if media_type == "episode":
        candidates = (
            metadata.get("grandparentTitle"),
            metadata.get("parentTitle"),
            metadata.get("title"),
        )
    elif media_type == "season":
        candidates = (metadata.get("parentTitle"), metadata.get("title"))
    else:
        candidates = (metadata.get("title"),)
    parts: list[str] = []
    for candidate in candidates:
        value = str(candidate or "").strip()
        if value and (not parts or value != parts[-1]):
            parts.append(value)
    return "".join(parts) or fallback


def parse(payload_text: str) -> MediaEvent:
    try:
        payload = json.loads(payload_text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise PlexPayloadError("payload 不是有效 JSON") from exc

    event_type = str(payload.get("event") or "")
    metadata = payload.get("Metadata") or {}
    if not event_type or not isinstance(metadata, dict):
        raise PlexPayloadError("缺少 event 或 Metadata")

    external_ids = extract_external_ids(metadata)

    account = payload.get("Account") or {}
    user = str(account.get("title") or account.get("id") or "")
    media_type = str(metadata.get("type") or "unknown")
    title = str(
        metadata.get("grandparentTitle")
        or metadata.get("parentTitle")
        or metadata.get("title")
        or "未知媒体"
    )
    rating_value = metadata.get("userRating")
    rating = _number(rating_value, float)
    timestamp = str(payload.get("createdAt") or metadata.get("updatedAt") or "")
    stable = "|".join(
        [event_type, user, str(metadata.get("ratingKey") or ""), timestamp, str(rating_value or "")]
    )
    event_key = "plex:" + hashlib.sha256(stable.encode()).hexdigest()

    season_number = _number(
        metadata.get("index") if media_type == "season" else metadata.get("parentIndex"),
        int,
    )
    episode_number = (
        _number(metadata.get("index"), int) if media_type == "episode" else None
    )

    return MediaEvent(
        source="plex",
        event_type=event_type,
        media_type=media_type,
        title=title,
        user=user,
        external_ids=external_ids,
        idempotency_key=event_key,
        season_number=season_number,
        episode_number=episode_number,
        rating=float(rating) if rating is not None else None,
        occurred_at=datetime.now(timezone.utc),
        raw=payload,
        display_title=display_title(metadata, media_type, title),
    )
