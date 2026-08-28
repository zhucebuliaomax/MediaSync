import json

import pytest

from mediasync.inbound.plex import parse
from mediasync.models import ExternalId, MediaEvent, ResolvedMedia
from mediasync.synccore import service


def test_standardize_always_outputs_tmdb_and_imdb_ids():
    event = MediaEvent(
        source="plex",
        event_type="media.scrobble",
        media_type="movie",
        title="Movie",
        user="u",
        external_ids=(ExternalId("tmdb", "100"),),
        idempotency_key="key",
    )

    request = service.standardize(
        event, ResolvedMedia("movie", 100, "Movie", "complete")
    )

    assert request.media.external_ids == (
        ExternalId("imdb", ""),
        ExternalId("tmdb", "100"),
    )


def test_standardize_preserves_source_imdb_and_uses_resolved_tmdb_id():
    event = MediaEvent(
        source="plex",
        event_type="media.scrobble",
        media_type="episode",
        title="Episode",
        user="u",
        external_ids=(
            ExternalId("imdb", "tt1234567"),
            ExternalId("tmdb", "999"),
        ),
        idempotency_key="key",
        season_number=1,
        episode_number=2,
    )

    request = service.standardize(
        event, ResolvedMedia("show", 100, "Show", "progress", 1, 2, False)
    )

    assert request.media.external_ids == (
        ExternalId("imdb", "tt1234567"),
        ExternalId("tmdb", "100"),
    )


@pytest.mark.asyncio
async def test_process_policy_contains_empty_imdb_id(monkeypatch):
    finished = {}
    event = MediaEvent(
        source="plex",
        event_type="media.scrobble",
        media_type="movie",
        title="Movie",
        user="u",
        external_ids=(ExternalId("tmdb", "100"),),
        idempotency_key="key",
    )

    class FakeTMDBClient:
        def __init__(self, api_token):
            assert api_token == "api-token"

        async def resolve(self, received_event):
            assert received_event is event
            return ResolvedMedia("movie", 100, "Movie", "complete")

    monkeypatch.setattr(service.db, "begin_delivery", lambda _: (1, True))
    monkeypatch.setattr(
        service.db,
        "finish_delivery",
        lambda delivery_id, status, result: finished.update(
            {"id": delivery_id, "status": status, "result": result}
        ),
    )
    monkeypatch.setattr(service.db, "get_setting", lambda _: "api-token")
    monkeypatch.setattr(service, "TMDBClient", FakeTMDBClient)
    monkeypatch.setattr(service, "discover", lambda: ([], []))

    ok, _ = await service.process(event, "{}")

    policy = json.loads(finished["result"])["policy"]
    assert ok
    assert finished["status"] == "logged"
    assert policy["tmdb_id"] == 100
    assert policy["imdb_id"] == ""


@pytest.mark.asyncio
async def test_episode_rating_is_ignored_before_tmdb(monkeypatch):
    finished = {}
    monkeypatch.setattr(service.db, "begin_delivery", lambda _: (1, True))
    monkeypatch.setattr(
        service.db,
        "finish_delivery",
        lambda delivery_id, status, result: finished.update(
            {"id": delivery_id, "status": status, "result": result}
        ),
    )
    monkeypatch.setattr(
        service.db,
        "get_setting",
        lambda _: (_ for _ in ()).throw(AssertionError("不应读取 TMDB 配置")),
    )
    event = parse(
        json.dumps(
            {
                "event": "media.rate",
                "Metadata": {
                    "type": "episode",
                    "ratingKey": "1",
                    "userRating": 10,
                    "Guid": [{"id": "tmdb://100"}],
                },
            }
        )
    )

    ok, message = await service.process(event, "{}")

    assert ok
    assert "单集" in message
    assert finished["status"] == "ignored"
