import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mediasync.models import ExternalId, MediaEvent, ResolvedMedia
from mediasync.synccore import service


@pytest.fixture
def delivery_db(tmp_path, monkeypatch):
    monkeypatch.setattr(service.db, "settings", SimpleNamespace(database_path=str(tmp_path / "state.db")))
    service.db.init_db()
    return service.db


def test_standardize_always_outputs_tmdb_and_imdb_ids():
    event = MediaEvent(
        source="plex",
        event_type="playback.completed",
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
        ExternalId("tvdb", ""),
        ExternalId("wikidata", ""),
        ExternalId("douban", ""),
        ExternalId("bangumi", ""),
        ExternalId("letterboxd", ""),
    )


def test_standardize_preserves_source_imdb_and_uses_resolved_tmdb_id():
    event = MediaEvent(
        source="plex",
        event_type="playback.completed",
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
        ExternalId("tvdb", ""),
        ExternalId("wikidata", ""),
        ExternalId("douban", ""),
        ExternalId("bangumi", ""),
        ExternalId("letterboxd", ""),
    )


def test_standardize_outputs_all_resolved_platform_ids():
    event = MediaEvent(
        source="plex",
        event_type="playback.completed",
        media_type="movie",
        title="Movie",
        user="u",
        external_ids=(ExternalId("tmdb", "100"),),
        idempotency_key="all-ids-key",
    )
    media = ResolvedMedia(
        "movie",
        100,
        "Movie",
        "complete",
        external_ids=(
            ExternalId("imdb", "tt1234567"),
            ExternalId("douban", "42"),
            ExternalId("bangumi", "253"),
            ExternalId("wikidata", "Q1"),
            ExternalId("facebook", "movie-page"),
        ),
    )

    request = service.standardize(event, media)

    assert request.media.external_ids == (
        ExternalId("imdb", "tt1234567"),
        ExternalId("tmdb", "100"),
        ExternalId("tvdb", ""),
        ExternalId("wikidata", "Q1"),
        ExternalId("douban", "42"),
        ExternalId("bangumi", "253"),
        ExternalId("letterboxd", ""),
        ExternalId("facebook", "movie-page"),
    )


@pytest.mark.asyncio
async def test_process_policy_contains_empty_imdb_id(monkeypatch, delivery_db):
    finished = {}
    event = MediaEvent(
        source="plex",
        event_type="playback.completed",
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


def test_marker_result_requires_normalized_status():
    with pytest.raises(ValueError):
        service.MarkerResult("demo", True, "legacy")


def test_standardize_preserves_explicit_status_intent():
    event = MediaEvent(
        source="standard-client",
        event_type="status.changed",
        media_type="show",
        title="Show",
        user="u",
        external_ids=(ExternalId("tmdb", "100"),),
        idempotency_key="status-key",
        requested_status="wishlist",
    )

    request = service.standardize(
        event, ResolvedMedia("show", 100, "Show", "complete")
    )

    assert request.status == "wishlist"
    assert request.rating is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_type", "season", "episode"),
    [
        ("movie", None, None),
        ("show", None, None),
        ("season", 1, None),
        ("episode", 1, 1),
    ],
)
async def test_all_show_rating_scopes_are_output_to_plugins(
    monkeypatch, source_type, season, episode, delivery_db
):
    finished = {}
    marked = []
    monkeypatch.setattr(service.db, "begin_delivery", lambda _: (1, True))
    monkeypatch.setattr(
        service.db,
        "finish_delivery",
        lambda delivery_id, status, result: finished.update(
            {"id": delivery_id, "status": status, "result": result}
        ),
    )
    monkeypatch.setattr(service.db, "get_setting", lambda _: "api-token")
    event = MediaEvent(
        source="plex",
        event_type="rating.changed",
        media_type=source_type,
        title="Silo",
        user="u",
        external_ids=(ExternalId("tmdb", "100"),),
        idempotency_key=f"key-{source_type}",
        season_number=season,
        episode_number=episode,
        rating=8,
    )

    class FakeTMDBClient:
        def __init__(self, api_token):
            assert api_token == "api-token"

        async def resolve(self, received_event):
            assert received_event is event
            return ResolvedMedia(
                "movie" if source_type == "movie" else "show",
                100,
                "Silo",
                "complete",
                season,
                episode,
                False,
            )

    class Plugin:
        class manifest:
            plugin_id = "capture"
            capabilities = frozenset({"rating"})

        async def mark(self, request, context):
            marked.append(request)
            return service.MarkerResult("capture", "success", "ok")

    monkeypatch.setattr(service, "TMDBClient", FakeTMDBClient)
    monkeypatch.setattr(service, "discover", lambda: ([Plugin()], []))
    monkeypatch.setattr(service, "is_enabled", lambda _: True)
    monkeypatch.setattr(service, "context_for", lambda _: None)

    ok, _ = await service.process(event, "{}")

    assert ok
    assert finished["status"] == "success"
    assert len(marked) == 1
    request = marked[0]
    assert request.rating == 8
    assert request.media.source_media_type == source_type
    assert request.media.season_number == season
    assert request.media.episode_number == episode
    assert request.status is None
    policy = json.loads(finished["result"])["policy"]
    assert policy["source_media_type"] == source_type


@pytest.mark.asyncio
async def test_partial_retry_persists_targets_and_redacts_failures(delivery_db, monkeypatch):
    event = MediaEvent("standard", "playback.completed", "movie", "Movie", "u",
                       (ExternalId("tmdb", "1"),), "retry-key")
    resolved = ResolvedMedia("movie", 1, "Movie", "complete")
    resolver = AsyncMock(side_effect=[RuntimeError("private-detail"), resolved, resolved])
    monkeypatch.setattr(service.TMDBClient, "resolve", resolver)

    def target(name, outcomes):
        manifest = SimpleNamespace(plugin_id=name, name=name, capabilities={"complete"})
        return SimpleNamespace(manifest=manifest, mark=AsyncMock(side_effect=outcomes))

    private = "Client error '401 Unauthorized' for url 'https://example.invalid/?session_id=private-detail'"
    good = target("one", [service.MarkerResult("one", "success", "ok")])
    flaky = target("two", [service.MarkerResult("two", "failed", private),
                           service.MarkerResult("two", "success", "ok")])
    plugins = [good, flaky]
    monkeypatch.setattr(service, "discover", lambda: (plugins, []))
    monkeypatch.setattr(service, "is_enabled", lambda _: True)
    monkeypatch.setattr(service, "context_for", lambda _: None)

    ok, message = await service.process(event, "{}")
    assert not ok and "private-detail" not in message
    ok, message = await service.process(event, "{}")
    assert not ok and "HTTP 401" in message and "private-detail" not in message
    assert "private-detail" not in delivery_db.recent_deliveries(1)[0]["result"]
    plugins.append(target("later", []))
    delivery_db.init_db()
    assert (await service.process(event, "{}"))[0]
    assert (await service.process(event, "{}"))[0]
    assert [p.mark.await_count for p in plugins] == [1, 2, 0]
    assert resolver.await_count == 3


@pytest.mark.asyncio
async def test_concurrent_duplicate_and_interrupted_fanout(delivery_db, monkeypatch):
    event = MediaEvent("standard", "playback.completed", "movie", "Movie", "u",
                       (ExternalId("tmdb", "1"),), "concurrent-key")
    resolver = AsyncMock(return_value=ResolvedMedia("movie", 1, "Movie", "complete"))
    monkeypatch.setattr(service.TMDBClient, "resolve", resolver)
    entered = asyncio.Event()

    async def interrupted(*args):
        entered.set()
        await asyncio.Event().wait()

    first = SimpleNamespace(manifest=SimpleNamespace(plugin_id="a", capabilities={"complete"}),
                            mark=AsyncMock(return_value=service.MarkerResult("a", "success", "ok")))
    second = SimpleNamespace(manifest=SimpleNamespace(plugin_id="b", capabilities={"complete"}),
                             mark=AsyncMock(side_effect=interrupted))
    monkeypatch.setattr(service, "discover", lambda: ([first, second], []))
    monkeypatch.setattr(service, "is_enabled", lambda _: True)
    monkeypatch.setattr(service, "context_for", lambda _: None)
    ongoing = asyncio.create_task(service.process(event, "{}"))
    await asyncio.wait_for(entered.wait(), 2)
    repeat = asyncio.create_task(service.process(event, "{}"))
    await asyncio.sleep(0.08)
    assert resolver.await_count == 1 and not repeat.done()
    ongoing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ongoing
    second.mark.side_effect = None
    second.mark.return_value = service.MarkerResult("b", "success", "ok")
    assert (await asyncio.wait_for(repeat, 2))[0]
    assert first.mark.await_count == 1 and second.mark.await_count == 2
