from __future__ import annotations

import json

from mediasync import db
from mediasync.models import (
    AnnotationRequest,
    ExternalId,
    MarkerResult,
    MediaEvent,
    ResolvedMedia,
    StandardMedia,
)
from mediasync.synccore.plugin_loader import context_for, discover, is_enabled
from mediasync.synccore.tmdb import TMDBClient


def _standard_external_ids(
    event: MediaEvent, media: ResolvedMedia
) -> tuple[ExternalId, ...]:
    """Always expose the two identifiers in the stable plugin boundary.

    IMDb is intentionally not inferred: an absent source IMDb ID is represented by
    an empty value. TMDB uses the resolved work ID so episode events point at their
    parent show rather than an episode-level source ID.
    """
    imdb_id = next(
        (item.value for item in event.external_ids if item.provider == "imdb"), ""
    )
    other_ids = tuple(
        item for item in event.external_ids if item.provider not in {"imdb", "tmdb"}
    )
    return (
        ExternalId("imdb", imdb_id),
        ExternalId("tmdb", str(media.tmdb_id)),
        *other_ids,
    )


def standardize(event: MediaEvent, media: ResolvedMedia) -> AnnotationRequest:
    return AnnotationRequest(
        schema_version="1.0",
        event_key=event.idempotency_key,
        source=event.source,
        source_event=event.event_type,
        user=event.user,
        occurred_at=event.occurred_at,
        media=StandardMedia(
            media_type=media.media_type,
            tmdb_id=media.tmdb_id,
            title=media.title,
            external_ids=_standard_external_ids(event, media),
            source_media_type=event.media_type,
            season_number=media.season_number,
            episode_number=media.episode_number,
            is_last_episode=media.is_last_episode,
        ),
        status=media.desired_status,
        rating=event.rating if event.event_type == "media.rate" else None,
    )


async def process(event: MediaEvent, raw_text: str) -> tuple[bool, str]:
    delivery_id, created = db.begin_delivery(
        {
            "event_key": event.idempotency_key,
            "source": event.source,
            "event_type": event.event_type,
            "media_title": event.title,
            "media_type": event.media_type,
            "media_ids": [f"{item.provider}:{item.value}" for item in event.external_ids],
            "plex_user": event.user,
            "request_body": raw_text[:20000],
        }
    )
    if not created:
        return True, "重复事件，已忽略"

    if event.event_type not in ("media.scrobble", "media.rate"):
        message = f"忽略事件类型 {event.event_type}"
        db.finish_delivery(delivery_id, "ignored", message)
        return True, message

    if event.event_type == "media.rate":
        if event.media_type in ("episode", "season"):
            message = "单集或单季评分按规则忽略"
            db.finish_delivery(delivery_id, "ignored", message)
            return True, message
        if event.media_type not in ("movie", "show"):
            message = f"忽略 {event.media_type} 评分"
            db.finish_delivery(delivery_id, "ignored", message)
            return True, message
        if event.rating is None:
            message = "评分事件缺少 userRating"
            db.finish_delivery(delivery_id, "failed", message)
            return False, message
    elif event.media_type not in ("movie", "episode"):
        message = f"忽略 {event.media_type} 完播事件"
        db.finish_delivery(delivery_id, "ignored", message)
        return True, message

    if not event.external_ids:
        message = "未找到 IMDb 或 TMDB 编号"
        db.finish_delivery(delivery_id, "failed", message)
        return False, message

    api_token = db.get_setting("tmdb_api_token")
    if not api_token:
        message = "尚未配置必填的 TMDB API Read Access Token"
        db.finish_delivery(delivery_id, "failed", message)
        return False, message

    try:
        media = await TMDBClient(api_token).resolve(event)
    except Exception as exc:
        message = f"TMDB 解析失败：{exc}"
        db.finish_delivery(delivery_id, "failed", message)
        return False, message

    request = standardize(event, media)
    imdb_id = next(
        item.value for item in request.media.external_ids if item.provider == "imdb"
    )
    results: list[MarkerResult] = []
    plugins, plugin_problems = discover()
    for plugin in plugins:
        manifest = plugin.manifest
        if not is_enabled(manifest.plugin_id):
            continue
        if not (manifest.capabilities & request.capabilities()):
            continue
        try:
            results.append(await plugin.mark(request, context_for(plugin)))
        except Exception as exc:
            results.append(MarkerResult(manifest.plugin_id, False, f"插件异常：{exc}"))

    policy = {
        "schema_version": request.schema_version,
        "resolved_type": request.media.media_type,
        "tmdb_id": request.media.tmdb_id,
        "imdb_id": imdb_id,
        "status": request.status,
        "season": request.media.season_number,
        "episode": request.media.episode_number,
        "is_last_episode": request.media.is_last_episode,
        "rating": request.rating,
    }
    if not results:
        rendered = json.dumps(
            {
                "policy": policy,
                "message": "没有已启用且支持该动作的标注插件，仅记录日志",
                "plugin_problems": [problem.__dict__ for problem in plugin_problems],
            },
            ensure_ascii=False,
        )
        db.finish_delivery(delivery_id, "logged", rendered)
        return True, "已解析并记录；没有插件处理该动作"

    success = all(result.success for result in results)
    rendered = json.dumps(
        {
            "policy": policy,
            "results": [
                {
                    "service": result.service,
                    "success": result.success,
                    "message": result.message,
                    "item_uuid": result.item_uuid,
                }
                for result in results
            ],
            "plugin_problems": [problem.__dict__ for problem in plugin_problems],
        },
        ensure_ascii=False,
    )
    db.finish_delivery(delivery_id, "success" if success else "failed", rendered)
    return success, "；".join(f"{item.service}: {item.message}" for item in results)
