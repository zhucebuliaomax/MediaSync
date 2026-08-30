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
