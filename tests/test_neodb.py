import json
from datetime import datetime, timezone

import httpx
import pytest

from mediasync.models import AnnotationRequest, StandardMedia
from mediasync.synccore.plugin_api import PluginContext
from plugins.neodb import plugin as neodb_module
from plugins.neodb.plugin import NeoDBPlugin


def request(status="progress", rating=None, source_type="episode", season=1):
    return AnnotationRequest(
        schema_version="1.0",
        event_key="key",
        source="plex",
        source_event="media.scrobble",
        user="u",
        occurred_at=datetime.now(timezone.utc),
        media=StandardMedia(
            "show",
            123,
            "Show",
            source_media_type=source_type,
            season_number=season,
        ),
        status=status,
        rating=rating,
    )


def response(status, method, path, body=None):
    return httpx.Response(
        status,
        json=body or {},
        request=httpx.Request(method, f"https://neodb.test{path}"),
    )


@pytest.mark.asyncio
async def test_client_id_and_secret_are_saved_without_registration(tmp_path, monkeypatch):
    credentials_path = tmp_path / "app_credentials.json"
    monkeypatch.setattr(neodb_module, "CREDENTIALS_PATH", credentials_path)
    plugin = NeoDBPlugin()
    context = PluginContext(
        "neodb",
        {"client_id": "client-id", "client_secret": "client-secret"},
        {"admin_public_url": "https://sync.example.com"},
    )
    await plugin.configure_settings(dict(context.values), context)

    saved = json.loads(credentials_path.read_text())
    assert saved["client_id"] == "client-id"
    assert saved["client_secret"] == "client-secret"
    assert saved["redirect_uri"] == "https://sync.example.com/oauth/plugins/neodb/callback"
    assert plugin.auth_available(context)


@pytest.mark.asyncio
async def test_mark_progress_preserves_existing_fields():
    seen_mark = None
    plugin = NeoDBPlugin()

    async def fake_request(token, method, path, **kwargs):
        nonlocal seen_mark
        if path == "/api/catalog/fetch":
            assert kwargs["params"]["url"] == "https://www.themoviedb.org/tv/123/season/1"
            return response(200, method, path, {"uuid": "item-1"})
        if method == "GET":
            return response(
                200, method, path,
                {"shelf_type": "wishlist", "rating_grade": 8, "comment_text": "好", "tags": ["剧"]},
            )
        seen_mark = kwargs["json"]
        return response(200, method, path, {"ok": True})

    plugin._request = fake_request
    result = await plugin.mark(request(), PluginContext("neodb", {"token": "t"}, {}))

    assert result.status == "success"
    assert seen_mark["shelf_type"] == "progress"
    assert seen_mark["rating_grade"] == 8
    assert seen_mark["comment_text"] == "好"
    assert seen_mark["tags"] == ["剧"]


@pytest.mark.asyncio
async def test_complete_never_downgrades_but_rating_can_change():
    seen_mark = None
    plugin = NeoDBPlugin()

    async def fake_request(token, method, path, **kwargs):
        nonlocal seen_mark
        if path == "/api/catalog/fetch":
            return response(200, method, path, {"uuid": "item-1"})
        if method == "GET":
            return response(
                200, method, path, {
                    "shelf_type": "complete",
                    "visibility": 1,
                    "rating_grade": 7,
                    "comment_text": "保留",
                    "tags": ["原标签"],
                },
            )
        seen_mark = kwargs["json"]
        return response(200, method, path, {"ok": True})

    plugin._request = fake_request
    result = await plugin.mark(
        request(status=None, rating=9, source_type="season"),
        PluginContext("neodb", {"token": "t"}, {}),
    )

    assert result.status == "success"
    assert seen_mark["shelf_type"] == "complete"
    assert seen_mark["rating_grade"] == 9
    assert seen_mark["visibility"] == 1
    assert seen_mark["comment_text"] == "保留"
    assert seen_mark["tags"] == ["原标签"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_type", "status", "rating", "message"),
    [
        ("show", None, 8, "整剧"),
        ("show", "complete", None, "整剧"),
        ("episode", None, 8, "单集评分"),
    ],
)
async def test_unsupported_tv_scopes_are_ignored_without_requests(
    source_type, status, rating, message
):
    plugin = NeoDBPlugin()

    async def unexpected_request(*args, **kwargs):
        raise AssertionError("不支持的层级不应请求 NeoDB")

    plugin._request = unexpected_request
    result = await plugin.mark(
        request(status=status, rating=rating, source_type=source_type),
        PluginContext("neodb", {"token": "t"}, {}),
    )

    assert result.status == "ignored"
    assert message in result.content


@pytest.mark.asyncio
async def test_complete_scrobble_is_not_written_again():
    posts = 0
    plugin = NeoDBPlugin()

    async def fake_request(token, method, path, **kwargs):
        nonlocal posts
        if path == "/api/catalog/fetch":
            return response(200, method, path, {"url": "/api/tv/item-1"})
        if method == "GET":
            return response(
                200, method, path,
                {"shelf_type": "complete", "rating_grade": 9, "comment_text": "保留", "tags": []},
            )
        posts += 1
        return response(200, method, path, {"ok": True})

    plugin._request = fake_request
    result = await plugin.mark(request(), PluginContext("neodb", {"token": "t"}, {}))

    assert result.status == "ignored"
    assert posts == 0
