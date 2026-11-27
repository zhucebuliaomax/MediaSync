from __future__ import annotations

import json

from mediasync import db
from mediasync.errors import error_summary
from mediasync.models import (
    AnnotationRequest,
    ExternalId,
    MarkerResult,
    MediaEvent,
    ResolvedMedia,
    StandardMedia,
)
from mediasync.synccore.id_database import STANDARD_EXTERNAL_ID_PROVIDERS
from mediasync.synccore.plugin_loader import context_for, discover, is_enabled
from mediasync.synccore.tmdb import MediaResolutionError, TMDBClient


def _standard_external_ids(
    event: MediaEvent, media: ResolvedMedia
) -> tuple[ExternalId, ...]:
    """Expose all known ID slots plus any additional IDs returned by a source."""
    all_ids = (*media.external_ids, *event.external_ids)
    known_values: dict[str, str] = {}
    for item in all_ids:
        provider = item.provider.casefold()
        if item.value and provider not in known_values:
            known_values[provider] = item.value
    known_values["tmdb"] = str(media.tmdb_id)
    values = (
        *(
            ExternalId(provider, known_values.get(provider, ""))
            for provider in STANDARD_EXTERNAL_ID_PROVIDERS
        ),
        *(
            item
            for item in all_ids
            if item.provider.casefold() not in STANDARD_EXTERNAL_ID_PROVIDERS
        ),
    )
    seen: set[tuple[str, str]] = set()
    result: list[ExternalId] = []
    for item in values:
        key = (item.provider.casefold(), item.value)
        if key not in seen:
            seen.add(key)
            result.append(ExternalId(key[0], item.value))
    return tuple(result)


def standardize(event: MediaEvent, media: ResolvedMedia) -> AnnotationRequest:
    if event.event_type == "rating.changed":
        status = None
    elif event.event_type == "status.changed":
        status = event.requested_status
    else:
        status = media.desired_status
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
            is_season_finale=media.is_season_finale,
        ),
        status=status,
        rating=event.rating if event.event_type == "rating.changed" else None,
    )


async def process(event: MediaEvent, raw_text: str) -> tuple[bool, str]:
    async with db.delivery_lock(event.idempotency_key):
        return await _deliver(event, raw_text)


async def _deliver(event: MediaEvent, raw_text: str) -> tuple[bool, str]:
    delivery_id, created = db.begin_delivery(
        {
            "event_key": event.idempotency_key,
            "source": event.source,
            "event_type": event.event_type,
            "media_title": event.display_title or event.title,
            "media_type": event.media_type,
            "media_ids": [f"{item.provider}:{item.value}" for item in event.external_ids],
            "source_user": event.user,
            "request_body": raw_text[:20000],
        }
    )
    if not created:
        return True, "重复事件，已忽略"

    if event.event_type not in (
        "playback.completed",
        "rating.changed",
        "status.changed",
    ):
        message = f"忽略事件类型 {event.event_type}"
        db.finish_delivery(delivery_id, "ignored", message)
        return True, message

    if event.event_type == "rating.changed":
        if event.media_type not in ("movie", "show", "season", "episode"):
            message = f"忽略 {event.media_type} 评分"
            db.finish_delivery(delivery_id, "ignored", message)
            return True, message
        if event.rating is None:
            message = "评分事件缺少标准化评分"
            db.finish_delivery(delivery_id, "failed", message)
            return False, message
    elif event.event_type == "playback.completed" and event.media_type not in (
        "movie",
        "episode",
    ):
        message = f"忽略 {event.media_type} 完播事件"
        db.finish_delivery(delivery_id, "ignored", message)
        return True, message
    elif event.event_type == "status.changed" and event.requested_status not in {
        "wishlist", "progress", "complete", "dropped"
    }:
        message = "状态事件缺少有效的标准化状态"
        db.finish_delivery(delivery_id, "failed", message)
        return False, message

    if not event.external_ids:
        message = "未找到 IMDb 或 TMDB 编号"
        db.finish_delivery(delivery_id, "failed", message)
        return False, message

    api_token = db.get_setting("tmdb_api_token")
    try:
        media = await TMDBClient(api_token).resolve(event)
    except Exception as exc:
        message = error_summary(exc, "媒体 ID 解析失败")
        if isinstance(exc, MediaResolutionError):
            message = f"媒体 ID 解析失败：{exc}"
        db.finish_delivery(delivery_id, "failed", message)
        return False, message

    request = standardize(event, media)
    imdb_id = next(
        item.value for item in request.media.external_ids if item.provider == "imdb"
    )
    results: list[MarkerResult] = []
    plugin_logs: list[dict[str, object]] = []
    plugins, plugin_problems = discover()
    eligible = {}
    names = {}
    capabilities = request.capabilities()
    for plugin in plugins:
        manifest = plugin.manifest
        names[manifest.plugin_id] = getattr(manifest, "name", manifest.plugin_id)
        reason = None
        if not is_enabled(manifest.plugin_id):
            reason = "插件未启用"
        elif not (manifest.capabilities & capabilities):
            reason = "插件不支持该动作"
        if reason:
            plugin_logs.append({
                "service": manifest.plugin_id, "name": names[manifest.plugin_id],
                "status": None, "content": reason,
            })
        else:
            eligible[manifest.plugin_id] = plugin

    targets = db.delivery_targets(event.idempotency_key, list(eligible))
    plugin_logs = [entry for entry in plugin_logs if entry["service"] not in targets]
    for service, previous in targets.items():
        plugin = eligible.get(service)
        if previous in ("success", "ignored"):
            result = MarkerResult(service, previous, "沿用此前的处理结果")
        elif plugin is None:
            result = MarkerResult(service, "failed", "原投递目标当前不可用")
        else:
            try:
                result = await plugin.mark(request, context_for(plugin))
                if result.service != service:
                    raise ValueError("插件返回了错误的服务标识")
                if result.status == "failed":
                    result = MarkerResult(service, "failed", error_summary(result.content, "插件处理失败"))
            except Exception as exc:
                result = MarkerResult(service, "failed", error_summary(exc, "插件处理失败"))
            db.record_target(event.idempotency_key, service, result.status)
        results.append(result)
        plugin_logs.append({
            "service": service, "name": names.get(service, service),
            "status": result.status, "content": result.content, "item_uuid": result.item_uuid,
        })

    policy = {
        "schema_version": request.schema_version,
        "resolved_type": request.media.media_type,
        "source_media_type": request.media.source_media_type,
        "tmdb_id": request.media.tmdb_id,
        "imdb_id": imdb_id,
        "external_ids": [
            {"provider": item.provider, "value": item.value}
            for item in request.media.external_ids
        ],
        "status": request.status,
        "season": request.media.season_number,
        "episode": request.media.episode_number,
        "is_last_episode": request.media.is_last_episode,
        "is_season_finale": request.media.is_season_finale,
        "rating": request.rating,
    }
    if not results:
        rendered = json.dumps(
            {
                "policy": policy,
                "message": "没有已启用且支持该动作的标注插件，仅记录日志",
                "plugins": plugin_logs,
                "plugin_problems": [problem.__dict__ for problem in plugin_problems],
            },
            ensure_ascii=False,
            default=str,
        )
        db.finish_delivery(delivery_id, "logged", rendered)
        return True, "已解析并记录；没有插件处理该动作"

    success = all(result.status != "failed" for result in results)
    rendered = json.dumps(
        {
            "policy": policy,
            "results": [
                {
                    "service": result.service,
                    "status": result.status,
                    "content": result.content,
                    "item_uuid": result.item_uuid,
                }
                for result in results
            ],
            "plugins": plugin_logs,
            "plugin_problems": [problem.__dict__ for problem in plugin_problems],
        },
        ensure_ascii=False,
        default=str,
    )
    db.finish_delivery(delivery_id, "success" if success else "failed", rendered)
    return success, "；".join(
        f"{item.service}: {item.status}, {item.content}" for item in results
    )
