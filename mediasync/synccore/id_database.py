from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mediasync.config import settings
from mediasync.models import ExternalId, MediaEvent


logger = logging.getLogger(__name__)

DATABASE_ASSET = "mediasync_ids.sqlite3.gz"
PROPERTY_PROVIDER = {
    345: "imdb",
    4529: "douban",
    4947: "tmdb",
    4983: "tmdb",
    12558: "tmdb",
    12559: "tmdb",
    12196: "tvdb",
    4835: "tvdb",
    12397: "tvdb",
    7043: "tvdb",
    6127: "letterboxd",
    5732: "bangumi",
}
STANDARD_EXTERNAL_ID_PROVIDERS = (
    "imdb",
    "tmdb",
    "tvdb",
    "wikidata",
    "douban",
    "bangumi",
    "letterboxd",
)
WORK_TMDB_PROPERTY = {"movie": 4947, "show": 4983}
LOOKUP_PROPERTIES = {
    "movie": {"imdb": (345,), "tmdb": (4947,), "tvdb": (12196,)},
    "show": {"imdb": (345,), "tmdb": (4983,), "tvdb": (4835,)},
    "season": {"imdb": (345,), "tmdb": (4983,), "tvdb": (12397, 4835)},
    "episode": {"imdb": (345,), "tmdb": (4983,), "tvdb": (7043, 4835)},
}


@dataclass(frozen=True)
class IdentifierMatch:
    qid: int
    external_ids: tuple[ExternalId, ...]


def _metadata_path(database_path: Path) -> Path:
    return database_path.with_suffix(database_path.suffix + ".release.json")


def _validate_database(database_path: Path) -> None:
    uri = f"file:{database_path}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        row = connection.execute(
            "SELECT 1 FROM identifiers LIMIT 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("ID 数据库 identifiers 表为空")


def _replace_database(compressed_path: Path, database_path: Path) -> None:
    database_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{database_path.name}.", dir=database_path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output, gzip.open(
            compressed_path, "rb"
        ) as source:
            while chunk := source.read(1024 * 1024):
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        _validate_database(temporary_path)
        os.replace(temporary_path, database_path)
    finally:
        temporary_path.unlink(missing_ok=True)


async def _download(client: httpx.AsyncClient, url: str, target: Path) -> str:
    digest = hashlib.sha256()
    async with client.stream("GET", url) as response:
        response.raise_for_status()
        with target.open("wb") as output:
            async for chunk in response.aiter_bytes():
                output.write(chunk)
                digest.update(chunk)
    return digest.hexdigest()


async def _update_id_database() -> bool:
    database_path = Path(settings.id_database_path)
    metadata_path = _metadata_path(database_path)
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MediaSync-IDData-Updater",
    }
    async with httpx.AsyncClient(timeout=60, follow_redirects=True, headers=headers) as client:
        response = await client.get(settings.id_database_release_url)
        response.raise_for_status()
        release = response.json()
        asset = next(
            (item for item in release.get("assets", []) if item.get("name") == DATABASE_ASSET),
            None,
        )
        if not asset:
            raise RuntimeError(f"最新 Release 缺少 {DATABASE_ASSET}")

        identity = {
            "release": str(release.get("tag_name") or ""),
            "asset_id": int(asset["id"]),
            "digest": str(asset.get("digest") or ""),
        }
        try:
            current = json.loads(metadata_path.read_text(encoding="utf-8"))
            if current == identity:
                _validate_database(database_path)
                return False
        except (OSError, ValueError, sqlite3.Error, RuntimeError):
            pass

        database_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="mediasync-id-data-", dir=database_path.parent
        ) as temporary_directory:
            compressed_path = Path(temporary_directory) / DATABASE_ASSET
            actual_digest = await _download(
                client, str(asset["browser_download_url"]), compressed_path
            )
            expected_digest = str(asset.get("digest") or "")
            if expected_digest.startswith("sha256:"):
                expected_digest = expected_digest.removeprefix("sha256:")
                if actual_digest != expected_digest:
                    raise RuntimeError("ID 数据库压缩包 SHA-256 校验失败")
            await asyncio.to_thread(_replace_database, compressed_path, database_path)

        temporary_metadata = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
        temporary_metadata.write_text(
            json.dumps(identity, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )
        os.replace(temporary_metadata, metadata_path)
        logger.info("已更新本地 ID 数据库到 %s", identity["release"])
        return True


async def update_id_database() -> bool:
    """Refresh the release index at startup without making the service unavailable."""
    try:
        return await _update_id_database()
    except Exception:
        if Path(settings.id_database_path).is_file():
            logger.exception("本地 ID 数据库更新失败，继续使用现有版本")
        else:
            logger.exception("本地 ID 数据库下载失败，将在查询时 fallback 到 TMDB")
        return False


class IdentifierDatabase:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or settings.id_database_path)

    def lookup(self, event: MediaEvent) -> IdentifierMatch | None:
        if not self.path.is_file():
            return None
        lookup_type = event.media_type
        target_type = "movie" if lookup_type == "movie" else "show"
        target_property = WORK_TMDB_PROPERTY[target_type]
        candidates = LOOKUP_PROPERTIES.get(lookup_type, {})
        uri = f"file:{self.path}?mode=ro"
        try:
            with sqlite3.connect(uri, uri=True) as connection:
                for external_id in event.external_ids:
                    properties = candidates.get(external_id.provider.casefold(), ())
                    for property_id in properties:
                        rows = connection.execute(
                            """
                            SELECT DISTINCT source.qid
                            FROM identifiers AS source
                            JOIN identifiers AS target ON target.qid = source.qid
                            WHERE source.property_id = ? AND source.value = ?
                              AND target.property_id = ?
                            ORDER BY source.qid
                            """,
                            (property_id, external_id.value, target_property),
                        ).fetchall()
                        if len(rows) != 1:
                            continue
                        qid = int(rows[0][0])
                        identifiers = connection.execute(
                            """
                            SELECT property_id, value FROM identifiers
                            WHERE qid = ? ORDER BY property_id, value
                            """,
                            (qid,),
                        ).fetchall()
                        values = [ExternalId("wikidata", f"Q{qid}")]
                        values.extend(
                            ExternalId(PROPERTY_PROVIDER[int(pid)], str(value))
                            for pid, value in identifiers
                            if int(pid) in PROPERTY_PROVIDER
                        )
                        return IdentifierMatch(qid, _deduplicate(values))
        except sqlite3.Error:
            logger.exception("查询本地 ID 数据库失败，将 fallback 到 TMDB")
        return None


def _deduplicate(values: list[ExternalId]) -> tuple[ExternalId, ...]:
    seen: set[tuple[str, str]] = set()
    result: list[ExternalId] = []
    for item in values:
        key = (item.provider.casefold(), item.value)
        if item.value and key not in seen:
            seen.add(key)
            result.append(ExternalId(key[0], item.value))
    return tuple(result)
