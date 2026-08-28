import httpx
import pytest

from datetime import datetime, timezone

from mediasync.models import AnnotationRequest, ExternalId, MediaEvent, StandardMedia
from mediasync.synccore.tmdb import TMDBClient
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
@pytest.mark.parametrize("episode,status", [(7, "progress"), (8, "complete")])
async def test_tmdb_resolves_episode_status_and_ignores_specials(episode, status):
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
        resolved = await TMDBClient("api-token", client).resolve(episode_event(episode))

    assert resolved.desired_status == status
    assert resolved.is_last_episode is (status == "complete")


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
        status="complete",
        rating=8,
    )
    result = await plugin.mark(
        annotation,
        PluginContext("tmdb", {"session_id": "session"}, {"tmdb_api_token": "api"}),
    )

    assert result.success
    assert seen[1] == "/3/tv/100/rating"
    assert seen[2]["params"]["session_id"] == "session"
