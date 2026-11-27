import httpx
import pytest

from mediasync.models import ExternalId, MediaEvent
from mediasync.synccore.tmdb import TMDBClient


@pytest.mark.asyncio
async def test_standard_season_can_use_parent_show_tmdb_id():
    event = MediaEvent(
        source="standard-client",
        event_type="status.changed",
        media_type="season",
        title="Silo",
        user="u",
        external_ids=(ExternalId("tmdb", "125988"),),
        idempotency_key="season-status-key",
        season_number=1,
        requested_status="wishlist",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/3/tv/125988"
        return httpx.Response(200, json={"id": 125988, "name": "Silo"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.themoviedb.org"
    ) as client:
        resolved = await TMDBClient("api-token", client).resolve(event)

    assert resolved.media_type == "show"
    assert resolved.tmdb_id == 125988
    assert resolved.season_number == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [
    {"tv_results": [{"id": 123}]},
    {"tv_season_results": [{"show_id": 123, "season_number": 1}]},
])
async def test_season_with_only_imdb_resolves_to_parent_show(matches):
    event = MediaEvent("standard", "rating.changed", "season", "Show", "u",
                       (ExternalId("imdb", "tt1234567"),), "season-imdb", season_number=1, rating=8)

    def handler(request):
        if request.url.path == "/3/find/tt1234567":
            assert request.url.params["external_source"] == "imdb_id"
            return httpx.Response(200, json=matches)
        assert request.url.path == "/3/tv/123"
        return httpx.Response(200, json={"id": 123, "name": "Show"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://example.invalid") as client:
        media = await TMDBClient("test", client).resolve(event)
    assert (media.tmdb_id, media.season_number) == (123, 1)
