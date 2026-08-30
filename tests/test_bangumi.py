import hashlib
import io
import json
import sqlite3
import zipfile
from datetime import datetime, timezone

import httpx
import pytest

from mediasync.models import AnnotationRequest, ExternalId, StandardMedia
from mediasync.synccore.plugin_api import PluginContext
from plugins.bangumi import plugin as bangumi_module
from plugins.bangumi.plugin import ArchiveIndex, ArchiveUpdater, BangumiPlugin


def annotation(
    *,
    source_type="episode",
    status="progress",
    rating=None,
    season=1,
    episode=1,
    last=False,
):
    return AnnotationRequest(
        schema_version="1.0",
        event_key="silo-event",
        source="plex",
        source_event="media.scrobble" if rating is None else "media.rate",
        user="max",
        occurred_at=datetime.now(timezone.utc),
        media=StandardMedia(
            "show",
            125988,
            "Silo",
            external_ids=(ExternalId("imdb", "tt14688458"),),
            source_media_type=source_type,
            season_number=season,
            episode_number=episode,
            is_last_episode=last,
        ),
        status=status,
        rating=rating,
    )


def response(status, method, path, body=None):
    kwargs = {"json": body} if body is not None else {}
    return httpx.Response(
        status,
        request=httpx.Request(method, f"https://api.bgm.test{path}"),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_archive_index_resolves_silo_season_and_episode(tmp_path, monkeypatch):
    dump = tmp_path / "dump-2026"
    dump.mkdir()
    (dump / "subject.jsonlines").write_text(
        json.dumps(
            {
                "id": 433632,
                "type": 6,
                "name": "Silo Season 1",
                "name_cn": "羊毛战记 第一季",
                "infobox": "|季数= 1\n|imdb_id= tt14688458",
                "date": "2023-05-05",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (dump / "episode.jsonlines").write_text(
        json.dumps(
            {
                "id": 1206006,
                "subject_id": 433632,
                "sort": 1,
                "type": 0,
                "name": "Freedom Day",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("plugins.bangumi.plugin._archive_dirs", lambda: [dump])
    index = ArchiveIndex(tmp_path / "index.sqlite3")

    subject = await index.find_subject(annotation(), "tt14688458", 1)
    title_only = await index.find_subject(annotation(), "", 1)
    episode = await index.find_episode(433632, 1)

    assert subject["id"] == 433632
    assert title_only["id"] == 433632
    assert subject["season"] == 1
    assert episode["id"] == 1206006


@pytest.mark.asyncio
async def test_episode_uses_archive_then_marks_episode_and_season_progress():
    plugin = BangumiPlugin()
    plugin._cached_username = "674692"
    plugin._schedule_archive_update = lambda context: None
    calls = []

    async def find_subject(request, imdb_id, season):
        assert imdb_id == "tt14688458"
        assert season == 1
        return {"id": 433632}

    async def find_episode(subject_id, number):
        assert (subject_id, number) == (433632, 1)
        return {"id": 1206006}

    async def request(token, method, path, **kwargs):
        calls.append((method, path, kwargs.get("json")))
        if method == "GET":
            return response(404, method, path, {"title": "Not Found"})
        return response(204, method, path)

    plugin.index.find_subject = find_subject
    plugin.index.find_episode = find_episode
    plugin._request = request
    plugin._api_subject = lambda *args, **kwargs: pytest.fail("不应调用搜索 API")

    result = await plugin.mark(
        annotation(), PluginContext("bangumi", {"token": "token"}, {})
    )

    assert result.status == "success"
    assert ("PUT", "/v0/users/-/collections/-/episodes/1206006", {"type": 2}) in calls
    assert ("POST", "/v0/users/-/collections/433632", {"type": 3}) in calls
    assert "archive:subject:433632" in result.content


@pytest.mark.asyncio
async def test_last_episode_completes_season():
    plugin = BangumiPlugin()
    plugin._cached_username = "674692"
    plugin._schedule_archive_update = lambda context: None
    writes = []

    async def resolve_subject(token, request):
        return {"id": 433632}, "archive"

    async def resolve_episode(token, subject_id, number):
        return {"id": 1206015}

    async def request(token, method, path, **kwargs):
        if method == "GET":
            return response(200, method, path, {"type": 3, "rate": 0})
        writes.append((method, path, kwargs.get("json")))
        return response(204, method, path)

    plugin._resolve_subject = resolve_subject
    plugin._resolve_episode = resolve_episode
    plugin._request = request

    result = await plugin.mark(
        annotation(episode=10, last=True, status="complete"),
        PluginContext("bangumi", {"token": "token"}, {}),
    )

    assert result.status == "success"
    assert ("PATCH", "/v0/users/-/collections/433632", {"type": 2}) in writes


@pytest.mark.asyncio
async def test_whole_show_and_episode_rating_are_ignored_without_lookup():
    plugin = BangumiPlugin()
    plugin._schedule_archive_update = lambda context: None

    async def unexpected(*args, **kwargs):
        raise AssertionError("不支持的粒度不应匹配条目")

    plugin._resolve_subject = unexpected
    context = PluginContext("bangumi", {"token": "token"}, {})

    whole = await plugin.mark(
        annotation(source_type="show", season=None), context
    )
    episode_rating = await plugin.mark(
        annotation(status=None, rating=8), context
    )

    assert whole.status == "ignored" and "整剧" in whole.content
    assert episode_rating.status == "ignored" and "单集评分" in episode_rating.content


@pytest.mark.asyncio
async def test_no_archive_or_api_match_is_successfully_ignored():
    plugin = BangumiPlugin()
    plugin._schedule_archive_update = lambda context: None

    async def resolve_subject(token, request):
        return None, "api"

    plugin._resolve_subject = resolve_subject
    result = await plugin.mark(
        annotation(source_type="season", rating=8, status=None),
        PluginContext("bangumi", {"token": "token"}, {}),
    )

    assert result.status == "ignored"
    assert "均未唯一匹配" in result.content


def test_archive_rejects_zip_slip(tmp_path):
    archive = tmp_path / "archive.zip"
    destination = tmp_path / "extract"
    destination.mkdir()
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("../outside", "bad")

    with pytest.raises(RuntimeError, match="不安全路径"):
        ArchiveUpdater._safe_extract(archive, destination)


@pytest.mark.asyncio
async def test_archive_update_downloads_verifies_extracts_and_indexes(
    tmp_path, monkeypatch
):
    subject = {
        "id": 433632,
        "type": 6,
        "name": "Silo Season 1",
        "name_cn": "羊毛战记 第一季",
        "infobox": "|季数= 1\n|imdb_id= tt14688458",
        "date": "2023-05-05",
    }
    episode = {
        "id": 1206006,
        "subject_id": 433632,
        "sort": 1,
        "type": 0,
        "name": "Freedom Day",
    }
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w") as archive:
        archive.writestr("dump-test/subject.jsonlines", json.dumps(subject) + "\n")
        archive.writestr("dump-test/episode.jsonlines", json.dumps(episode) + "\n")
    archive_bytes = archive_buffer.getvalue()
    digest = hashlib.sha256(archive_bytes).hexdigest()

    managed = tmp_path / "archive"
    state = tmp_path / "state.json"
    index_path = tmp_path / "index.sqlite3"
    monkeypatch.setattr(bangumi_module, "PLUGIN_DIR", tmp_path)
    monkeypatch.setattr(bangumi_module, "MANAGED_ARCHIVE_DIR", managed)
    monkeypatch.setattr(bangumi_module, "STATE_PATH", state)
    monkeypatch.setattr(bangumi_module, "LATEST_ARCHIVE_URL", "https://archive.test/latest")

    real_client = httpx.AsyncClient

    def handler(request):
        if str(request.url) == "https://archive.test/latest":
            return httpx.Response(
                200,
                json={
                    "name": "dump-test.zip",
                    "browser_download_url": "https://archive.test/dump-test.zip",
                    "digest": f"sha256:{digest}",
                },
            )
        if str(request.url) == "https://archive.test/dump-test.zip":
            return httpx.Response(200, content=archive_bytes)
        return httpx.Response(404)

    monkeypatch.setattr(
        bangumi_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler)),
    )
    updater = ArchiveUpdater(ArchiveIndex(index_path))

    changed = await updater.update()

    assert changed
    assert (managed / "current" / "subject.jsonlines").is_file()
    assert (managed / "current" / "episode.jsonlines").is_file()
    assert json.loads(state.read_text())["name"] == "dump-test.zip"
    with sqlite3.connect(index_path) as database:
        assert database.execute("SELECT id FROM subjects").fetchone()[0] == 433632
