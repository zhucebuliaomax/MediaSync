from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from mediasync.models import ExternalId, MediaEvent


SCHEMA_VERSION = "1.0"
EVENT_TYPES = frozenset({"playback.completed", "rating.changed", "status.changed"})
MEDIA_TYPES = frozenset({"movie", "show", "season", "episode"})
STATUSES = frozenset({"wishlist", "progress", "complete", "dropped"})
_SOURCE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PROVIDER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")


class StandardPayloadError(ValueError):
    pass


def _required_string(value: Any, field: str, limit: int = 256) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StandardPayloadError(f"{field} 必须是非空字符串")
    normalized = value.strip()
    if len(normalized) > limit:
        raise StandardPayloadError(f"{field} 不能超过 {limit} 个字符")
    return normalized


def _optional_number(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise StandardPayloadError(f"{field} 必须是正整数")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise StandardPayloadError(f"{field} 必须是正整数") from exc
    if number <= 0:
        raise StandardPayloadError(f"{field} 必须是正整数")
    return number


def _occurred_at(value: Any) -> datetime:
    text = _required_string(value, "occurred_at", 64)
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except ValueError as exc:
        raise StandardPayloadError("occurred_at 必须是 ISO 8601 时间") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StandardPayloadError("occurred_at 必须包含时区")
    return parsed


def _external_ids(value: Any) -> tuple[ExternalId, ...]:
    if not isinstance(value, list) or not value:
        raise StandardPayloadError("media.external_ids 必须是非空数组")
    result: list[ExternalId] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise StandardPayloadError(f"media.external_ids[{index}] 必须是对象")
        provider = _required_string(
            item.get("provider"), f"media.external_ids[{index}].provider", 32
        ).lower()
        external_id = _required_string(
            item.get("value"), f"media.external_ids[{index}].value", 256
        )
        if not _PROVIDER_PATTERN.fullmatch(provider):
            raise StandardPayloadError(f"media.external_ids[{index}].provider 格式无效")
        if provider in {"tmdb", "tvdb"} and (
            not external_id.isdigit() or int(external_id) <= 0
        ):
            raise StandardPayloadError(
                f"media.external_ids[{index}].value 不是有效的 {provider} 编号"
            )
        if provider == "imdb" and not re.fullmatch(r"tt\d+", external_id):
            raise StandardPayloadError(
                f"media.external_ids[{index}].value 不是有效的 imdb 编号"
            )
        pair = (provider, external_id)
        if pair not in seen:
            seen.add(pair)
            result.append(ExternalId(*pair))
    if not any(item.provider in {"tmdb", "imdb", "tvdb"} for item in result):
        raise StandardPayloadError(
            "media.external_ids 至少需要一个 tmdb、imdb 或 tvdb 编号"
        )
    return tuple(result)


def parse(payload_text: str) -> MediaEvent:
    try:
        payload = json.loads(payload_text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise StandardPayloadError("请求内容不是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise StandardPayloadError("请求顶层必须是 JSON 对象")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise StandardPayloadError(f"schema_version 必须是 {SCHEMA_VERSION}")

    source = _required_string(payload.get("source"), "source", 64).lower()
    if not _SOURCE_PATTERN.fullmatch(source):
        raise StandardPayloadError("source 只能包含字母、数字、点、下划线和连字符")
    event_id = _required_string(payload.get("event_id"), "event_id")
    event_type = _required_string(payload.get("event_type"), "event_type", 64)
    if event_type not in EVENT_TYPES:
        raise StandardPayloadError(f"不支持 event_type {event_type}")

    media = payload.get("media")
    if not isinstance(media, dict):
        raise StandardPayloadError("media 必须是对象")
    media_type = _required_string(media.get("type"), "media.type", 16)
    if media_type not in MEDIA_TYPES:
        raise StandardPayloadError(f"不支持 media.type {media_type}")
    title = _required_string(media.get("title"), "media.title", 512)
    season = _optional_number(media.get("season_number"), "media.season_number")
    episode = _optional_number(media.get("episode_number"), "media.episode_number")
    if media_type in {"season", "episode"} and season is None:
        raise StandardPayloadError(f"{media_type} 必须提供 media.season_number")
    if media_type == "episode" and episode is None:
        raise StandardPayloadError("episode 必须提供 media.episode_number")

    rating = payload.get("rating")
    requested_status = payload.get("status")
    if event_type == "rating.changed":
        if isinstance(rating, bool) or not isinstance(rating, (int, float)):
            raise StandardPayloadError("rating.changed 必须提供数字 rating")
        rating = float(rating)
        if not 0 <= rating <= 10:
            raise StandardPayloadError("rating 必须在 0 到 10 之间")
        if requested_status is not None:
            raise StandardPayloadError("rating.changed 不能同时提供 status")
    elif event_type == "status.changed":
        if requested_status not in STATUSES:
            raise StandardPayloadError("status.changed 必须提供有效 status")
        if rating is not None:
            raise StandardPayloadError("status.changed 不能同时提供 rating")
    else:
        if rating is not None or requested_status is not None:
            raise StandardPayloadError("playback.completed 不能提供 rating 或 status")
        if media_type not in {"movie", "episode"}:
            raise StandardPayloadError("playback.completed 只接受 movie 或 episode")

    digest = hashlib.sha256(f"{source}\0{event_id}".encode()).hexdigest()
    return MediaEvent(
        source=source,
        event_type=event_type,
        media_type=media_type,
        title=title,
        display_title=str(media.get("display_title") or title).strip() or title,
        user=str(payload.get("user") or "").strip(),
        external_ids=_external_ids(media.get("external_ids")),
        idempotency_key=f"standard:{digest}",
        season_number=season,
        episode_number=episode,
        rating=rating if isinstance(rating, float) else None,
        requested_status=str(requested_status) if requested_status is not None else None,
        occurred_at=_occurred_at(payload.get("occurred_at")),
        raw=payload,
    )
