import httpx
import pytest

from dataclasses import replace
from datetime import datetime, timezone

from mediasync.models import (
    AnnotationRequest,
    ExternalId,
    MediaEvent,
    ResolvedMedia,
    StandardMedia,
)
from mediasync.synccore.tmdb import TMDBClient
from mediasync.synccore.service import standardize
from mediasync.synccore.plugin_api import PluginContext
from plugins.tmdb.plugin import TMDBPlugin


def episode_event(number: int) -> MediaEvent:
    return MediaEvent(
        source="plex",
        event_type="media.scrobble",
        media_type="episode",
        title="Show",
        user="u",
        external_ids=(ExternalId("tmdb", "100"),),
        idempotency_key=f"key-{number}",
        season_number=2,
        episode_number=number,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("season,episode,status,season_finale", [
    (1, 10, "progress", True), (2, 7, "progress", False), (2, 8, "complete", True),
])
async def test_tmdb_resolves_episode_status_and_ignores_specials(season, episode, status, season_finale):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer api-token"
        return httpx.Response(
            200,
            json={
                "id": 100,
                "name": "Show",
                "seasons": [
                    {"season_number": 0, "episode_count": 20},
                    {"season_number": 1, "episode_count": 10},
                    {"season_number": 2, "episode_count": 8},
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.themoviedb.org"
    ) as client:
        event = replace(episode_event(episode), season_number=season)
        resolved = await TMDBClient("api-token", client).resolve(event)

    assert standardize(event, resolved).media.is_season_finale is season_finale
    assert resolved.desired_status == status
    assert resolved.is_last_episode is (status == "complete")


@pytest.mark.asyncio
async def test_tmdb_resolves_season_to_parent_show_with_tvdb_id():
    event = MediaEvent(
        source="plex",
        event_type="media.rate",
        media_type="season",
        title="Silo",
        user="u",
        external_ids=(
            ExternalId("tmdb", "196076"),
            ExternalId("tvdb", "1928276"),
        ),
        idempotency_key="season-key",
        season_number=1,
        rating=8,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/3/find/1928276":
            assert request.url.params["external_source"] == "tvdb_id"
            return httpx.Response(
                200,
                json={
                    "tv_season_results": [
                        {"id": 196076, "show_id": 125988, "season_number": 1}
                    ]
                },
            )
        assert request.url.path == "/3/tv/125988"
        return httpx.Response(200, json={"id": 125988, "name": "Silo"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.themoviedb.org"
    ) as client:
        resolved = await TMDBClient("api-token", client).resolve(event)

    assert resolved.media_type == "show"
    assert resolved.tmdb_id == 125988
    assert resolved.title == "Silo"
    assert resolved.desired_status is None
    assert resolved.season_number == 1
    assert ExternalId("tmdb", "125988") in resolved.external_ids
    assert ExternalId("tvdb", "1928276") in resolved.external_ids


@pytest.mark.asyncio
async def test_tmdb_rates_whole_show():
    seen = None

    plugin = TMDBPlugin()

    async def request(context, method, path, **kwargs):
        nonlocal seen
        seen = (method, path, kwargs)
        return httpx.Response(201, request=httpx.Request(method, f"https://tmdb.test{path}"))

    plugin._request = request
    annotation = AnnotationRequest(
        schema_version="1.0",
        event_key="key",
        source="plex",
        source_event="media.rate",
        user="u",
        occurred_at=datetime.now(timezone.utc),
        media=StandardMedia("show", 100, "Show"),
        status=None,
        rating=8,
    )
    result = await plugin.mark(
        annotation,
        PluginContext("tmdb", {"session_id": "session"}, {"tmdb_api_token": "api"}),
    )

    assert result.status == "success"
    assert seen[1] == "/3/tv/100/rating"
    assert seen[2]["params"]["session_id"] == "session"


@pytest.mark.asyncio
async def test_tmdb_rates_episode_at_episode_scope():
    seen = None
    plugin = TMDBPlugin()

    async def request(context, method, path, **kwargs):
        nonlocal seen
        seen = (method, path, kwargs)
        return httpx.Response(201, request=httpx.Request(method, f"https://tmdb.test{path}"))

    plugin._request = request
    annotation = AnnotationRequest(
        schema_version="1.0",
        event_key="episode-rating",
        source="plex",
        source_event="media.rate",
        user="u",
        occurred_at=datetime.now(timezone.utc),
        media=StandardMedia(
            "show",
            125988,
            "Silo",
            source_media_type="episode",
            season_number=1,
            episode_number=1,
        ),
        status=None,
        rating=10,
    )

    result = await plugin.mark(
        annotation,
        PluginContext("tmdb", {"session_id": "session"}, {"tmdb_api_token": "api"}),
    )

    assert result.status == "success"
    assert seen[1] == "/3/tv/125988/season/1/episode/1/rating"


@pytest.mark.asyncio
async def test_tmdb_ignores_season_rating():
    plugin = TMDBPlugin()

    async def unexpected_request(*args, **kwargs):
        raise AssertionError("单季评分不应请求 TMDB")

    plugin._request = unexpected_request
    annotation = AnnotationRequest(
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
            source_media_type="season",
            season_number=1,
        ),
        status=None,
        rating=8,
    )

    result = await plugin.mark(
        annotation,
        PluginContext("tmdb", {"session_id": "session"}, {"tmdb_api_token": "api"}),
    )

    assert result.status == "ignored"
    assert "不支持单季评分" in result.content
