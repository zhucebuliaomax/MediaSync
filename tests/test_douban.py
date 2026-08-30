from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from mediasync.models import AnnotationRequest, ExternalId, StandardMedia
from mediasync.synccore.plugin_api import PluginContext
from plugins.douban.plugin import (
    DoubanPlugin,
    InterestFormParser,
    douban_rating,
    extract_subject_id,
    merge_interest,
)


COOKIE = 'bid=abc; dbcl2="account:token"; ck=Ab12'
API_KEY = "test-api-key"


def annotation(
    status: str | None = "progress",
    rating: float | None = None,
    imdb: str = "tt0159883",
) -> AnnotationRequest:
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
            external_ids=(
                ExternalId("imdb", imdb),
                ExternalId("tmdb", "123"),
            ),
        ),
        status=status,
        rating=rating,
    )


def test_extracts_subject_id_from_plain_text_or_escaped_url():
    assert extract_subject_id("条目 https://movie.douban.com/subject/1857662/，完成") == "1857662"
    assert extract_subject_id(r'"url":"https:\/\/movie.douban.com\/subject\/1857662\/"') == "1857662"
    assert extract_subject_id("only imdb data") is None


def test_status_priority_and_rating_conversion():
    assert merge_interest("collect", "do") == "collect"
    assert merge_interest("wish", "do") == "do"
    assert douban_rating(0) == 0
    assert douban_rating(1) == 1
    assert douban_rating(7) == 4
    assert douban_rating(9) == 5
    assert douban_rating(8) == 4
    assert douban_rating(10) == 5


@pytest.mark.asyncio
async def test_empty_imdb_is_logged_as_no_operation():
    plugin = DoubanPlugin()
    result = await plugin.mark(
        annotation(imdb=""),
        PluginContext("douban", {"cookie": COOKIE, "api_key": API_KEY}, {}),
    )

    assert result.status == "ignored"
    assert "未提供 IMDb 编号" in result.content


@pytest.mark.asyncio
async def test_complete_does_not_downgrade_and_rating_preserves_other_fields():
    plugin = DoubanPlugin()
    seen_payload = None

    async def resolve(_: str, api_key: str) -> str:
        assert api_key == API_KEY
        return "1857662"

    async def interest_form(client, subject_id):
        parser = InterestFormParser()
        parser.feed(
            '<input name="rating" value="3">'
            '<input name="foldcollect" value="F">'
            '<input name="tags" value="动画 科幻">'
            '<textarea name="comment">保留短评</textarea>'
            '<input name="private" type="checkbox" checked>'
        )
        return "collect", parser

    async def post_interest(client, subject_id, payload):
        nonlocal seen_payload
        seen_payload = payload

    plugin._resolve_subject_id = resolve
    plugin._interest_form = interest_form
    plugin._post_interest = post_interest

    result = await plugin.mark(
        annotation(status="progress", rating=8),
        PluginContext("douban", {"cookie": COOKIE, "api_key": API_KEY}, {}),
    )

    assert result.status == "success"
    assert result.item_uuid == "1857662"
    assert seen_payload == {
        "ck": "Ab12",
        "interest": "collect",
        "rating": "4",
        "foldcollect": "F",
        "tags": "动画 科幻",
        "comment": "保留短评",
        "private": "on",
    }


@pytest.mark.asyncio
async def test_season_rating_resolves_and_marks_the_independent_douban_season():
    plugin = DoubanPlugin()
    seen = {}

    async def resolve(cache_key: str, api_key: str, lookup: str) -> str:
        seen["resolver"] = (cache_key, api_key, lookup)
        return "35468745"

    async def interest_form(client, subject_id):
        assert subject_id == "35468745"
        parser = InterestFormParser()
        parser.feed('<input name="rating" value="">')
        return None, parser

    async def post_interest(client, subject_id, payload):
        seen["payload"] = payload

    plugin._resolve_subject_id = resolve
    plugin._interest_form = interest_form
    plugin._post_interest = post_interest
    request = AnnotationRequest(
        schema_version="1.0",
        event_key="season-rating",
        source="plex",
        source_event="media.rate",
        user="u",
        occurred_at=datetime.now(timezone.utc),
        media=StandardMedia(
            "show",
            125988,
            "Silo",
            external_ids=(
                ExternalId("imdb", ""),
                ExternalId("tmdb", "125988"),
                ExternalId("tvdb", "1928276"),
            ),
            source_media_type="season",
            season_number=1,
        ),
        status=None,
        rating=8,
    )

    result = await plugin.mark(
        request,
        PluginContext("douban", {"cookie": COOKIE, "api_key": API_KEY}, {}),
    )

    assert result.status == "success"
    assert result.item_uuid == "35468745"
    assert seen["resolver"] == (
        "tmdb:125988:season:1",
        API_KEY,
        "Silo Season 1",
    )
    assert seen["payload"]["interest"] == "collect"
    assert seen["payload"]["rating"] == "4"


@pytest.mark.asyncio
async def test_resolver_uses_bare_flags_and_never_contains_cookie(tmp_path, monkeypatch):
    seen_cookie = "not-called"
    seen_query = b""

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_cookie, seen_query
        seen_cookie = request.headers.get("cookie")
        seen_query = request.url.query
        return httpx.Response(
            200,
            text="https://movie.douban.com/subject/1857662/",
        )

    original_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    plugin = DoubanPlugin()
    plugin.cache_path = tmp_path / "subject_cache.json"
    assert await plugin._resolve_subject_id("tt0159883", API_KEY) == "1857662"
    assert seen_cookie is None
    assert seen_query.endswith(b"&format&douban")

    # The second resolution is served from the persistent cache.
    seen_query = b""
    assert await plugin._resolve_subject_id("tt0159883", API_KEY) == "1857662"
    assert seen_query == b""


@pytest.mark.asyncio
async def test_settings_validation_checks_api_then_cookie_without_caching(tmp_path, monkeypatch):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.host == "doubaninfo.com":
            assert request.url.params["url"] == "tt0111161"
            return httpx.Response(
                200,
                text="https://movie.douban.com/subject/1292052/",
            )
        assert request.url.path == "/j/subject/1292052/interest"
        return httpx.Response(
            200,
            json={"html": '<input name="rating" value="">', "interest_status": ""},
        )

    original_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    plugin = DoubanPlugin()
    plugin.cache_path = tmp_path / "subject_cache.json"
    values = {"cookie": COOKIE, "api_key": API_KEY}

    await plugin.validate_settings(values, PluginContext("douban", values, {}))

    assert "doubaninfo.com" in requests[0]
    assert "movie.douban.com" in requests[1]
    assert not plugin.cache_path.exists()


@pytest.mark.asyncio
async def test_identity_reuses_the_full_settings_connection_check():
    plugin = DoubanPlugin()
    seen = []

    async def validate(values, context):
        seen.append(values)

    plugin.validate_settings = validate
    values = {"cookie": COOKIE, "api_key": API_KEY}

    identity = await plugin.identity(PluginContext("douban", values, {}))

    assert seen == [values]
    assert identity == {"display_name": "豆瓣 Cookie 与豆影 API 连接正常"}
