import sqlite3

import httpx
import pytest

from mediasync.models import ExternalId, MediaEvent
from mediasync.synccore.id_database import IdentifierDatabase
from mediasync.synccore.tmdb import TMDBClient


def make_database(path):
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE identifiers (property_id INTEGER, value TEXT, qid INTEGER)"
        )
        connection.executemany(
            "INSERT INTO identifiers (property_id, value, qid) VALUES (?, ?, ?)",
            [
                (345, "tt0137523", 190050),
                (4529, "1292001", 190050),
                (4947, "550", 190050),
                (12196, "401", 190050),
                (6127, "fight-club", 190050),
                (5732, "253", 190050),
            ],
        )


def movie_event(*external_ids):
    return MediaEvent(
        source="test",
        event_type="playback.completed",
        media_type="movie",
        title="Fight Club",
        user="u",
        external_ids=tuple(external_ids),
        idempotency_key="movie-key",
    )


def test_local_database_returns_every_identifier_for_one_work(tmp_path):
    path = tmp_path / "ids.sqlite3"
    make_database(path)

    match = IdentifierDatabase(path).lookup(
        movie_event(ExternalId("imdb", "tt0137523"))
    )

    assert match is not None
    assert match.qid == 190050
    assert set(match.external_ids) == {
        ExternalId("wikidata", "Q190050"),
        ExternalId("imdb", "tt0137523"),
        ExternalId("douban", "1292001"),
        ExternalId("tmdb", "550"),
        ExternalId("tvdb", "401"),
        ExternalId("letterboxd", "fight-club"),
        ExternalId("bangumi", "253"),
    }


@pytest.mark.asyncio
async def test_resolver_uses_local_database_without_tmdb_token(tmp_path):
    path = tmp_path / "ids.sqlite3"
    make_database(path)
    event = movie_event(ExternalId("imdb", "tt0137523"))

    resolved = await TMDBClient(
        None, id_database=IdentifierDatabase(path)
    ).resolve(event)

    assert resolved.tmdb_id == 550
    assert ExternalId("douban", "1292001") in resolved.external_ids
    assert ExternalId("letterboxd", "fight-club") in resolved.external_ids
    assert ExternalId("bangumi", "253") in resolved.external_ids


@pytest.mark.asyncio
async def test_resolver_falls_back_to_tmdb_and_outputs_external_ids(tmp_path):
    path = tmp_path / "ids.sqlite3"
    make_database(path)
    event = movie_event(ExternalId("imdb", "tt9999999"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/3/find/tt9999999":
            return httpx.Response(200, json={"movie_results": [{"id": 999}]})
        assert request.url.path == "/3/movie/999"
        assert request.url.params["append_to_response"] == "external_ids"
        return httpx.Response(
            200,
            json={
                "id": 999,
                "title": "Fallback Movie",
                "external_ids": {
                    "imdb_id": "tt9999999",
                    "wikidata_id": "Q999",
                    "facebook_id": "fallbackmovie",
                },
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://api.themoviedb.org"
    ) as client:
        resolved = await TMDBClient(
            "api-token", client, IdentifierDatabase(path)
        ).resolve(event)

    assert resolved.tmdb_id == 999
    assert resolved.title == "Fallback Movie"
    assert ExternalId("wikidata", "Q999") in resolved.external_ids
    assert ExternalId("facebook", "fallbackmovie") in resolved.external_ids
