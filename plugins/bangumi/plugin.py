from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Iterable

import httpx

from mediasync.models import AnnotationRequest, MarkerResult
from mediasync.synccore.plugin_api import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
    SettingField,
)


API_BASE = "https://api.bgm.tv"
LATEST_ARCHIVE_URL = (
    "https://raw.githubusercontent.com/bangumi/Archive/refs/heads/master/aux/latest.json"
)
USER_AGENT = (
    "zhucebuliaomax/MediaSync-Bangumi/0.1.0 "
    "(https://github.com/zhucebuliaomax/MediaSync)"
)
PLUGIN_DIR = Path(__file__).resolve().parent
MANAGED_ARCHIVE_DIR = PLUGIN_DIR / "archive"
INDEX_PATH = PLUGIN_DIR / "bangumi_archive.sqlite3"
STATE_PATH = PLUGIN_DIR / "archive_state.json"
REQUIRED_ARCHIVE_FILES = ("subject.jsonlines", "episode.jsonlines")

SUBJECT_STATUS = {
    "wishlist": 1,
    "complete": 2,
    "progress": 3,
    "dropped": 5,
}
STATUS_PRIORITY = {0: 0, 1: 1, 3: 2, 2: 3, 4: 4, 5: 4}
CHINESE_NUMBERS = {
    "一": 1,
    "二": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}


def _normalise(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in value if character.isalnum())


def _infobox_value(infobox: str, key: str) -> str:
    match = re.search(rf"(?im)^\|\s*{re.escape(key)}\s*=\s*([^\r\n]+)", infobox)
    return match.group(1).strip() if match else ""


def _external_id(infobox: str, provider: str) -> str:
    direct = _infobox_value(infobox, f"{provider}_id")
    if direct:
        return direct.casefold().strip()
    if provider == "imdb":
        match = re.search(r"(?i)imdb\.com/title/(tt\d+)", infobox)
    elif provider == "tmdb":
        match = re.search(r"(?i)themoviedb\.org/(?:tv|movie)/(\d+)", infobox)
    else:
        match = None
    return match.group(1).casefold() if match else ""


def _season_number(name: str, name_cn: str, infobox: str) -> int | None:
    raw = _infobox_value(infobox, "季数")
    match = re.search(r"\d+", raw)
    if match:
        return int(match.group())
    for value in (name, name_cn):
        match = re.search(r"(?i)\bseason\s*(\d+)\b", value)
        if match:
            return int(match.group(1))
        match = re.search(r"第\s*(\d+)\s*季", value)
        if match:
            return int(match.group(1))
        match = re.search(r"第\s*([一二三四五六七八九十])\s*季", value)
        if match:
            return CHINESE_NUMBERS[match.group(1)]
    return None


def _aliases(infobox: str) -> list[str]:
    match = re.search(r"(?ims)^\|\s*别名\s*=\s*\{(.*?)^\s*\}", infobox)
    if not match:
        return []
    return [item.strip() for item in re.findall(r"\[([^\]]+)\]", match.group(1))]


def _archive_dirs() -> list[Path]:
    current = MANAGED_ARCHIVE_DIR / "current"
    managed = (
        [current]
        if current.is_dir()
        and all((current / name).is_file() for name in REQUIRED_ARCHIVE_FILES)
        else []
    )
    candidates = sorted(
        (
            path
            for path in PLUGIN_DIR.glob("dump-*")
            if all((path / name).is_file() for name in REQUIRED_ARCHIVE_FILES)
        ),
        key=lambda path: max((path / name).stat().st_mtime for name in REQUIRED_ARCHIVE_FILES),
        reverse=True,
    )
    return managed + candidates


def _archive_signature(directory: Path) -> str:
    digest = hashlib.sha256()
    for name in REQUIRED_ARCHIVE_FILES:
        stat = (directory / name).stat()
        digest.update(f"{name}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    return digest.hexdigest()


def _iter_jsonlines(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as source:
        for line in source:
            try:
                value = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(value, dict):
                yield value


class ArchiveIndex:
    def __init__(self, index_path: Path = INDEX_PATH) -> None:
        self.index_path = index_path
        self._lock = asyncio.Lock()

    def _valid_for(self, directory: Path) -> bool:
        if not self.index_path.is_file():
            return False
        try:
            with sqlite3.connect(self.index_path) as database:
                row = database.execute(
                    "SELECT value FROM metadata WHERE key = 'signature'"
                ).fetchone()
            return bool(row and row[0] == _archive_signature(directory))
        except sqlite3.Error:
            return False

    def _build(self, directory: Path) -> None:
        temporary = self.index_path.with_suffix(".sqlite3.tmp")
        temporary.unlink(missing_ok=True)
        temporary.parent.mkdir(parents=True, exist_ok=True)
        relevant_subjects: set[int] = set()
        with sqlite3.connect(temporary) as database:
            database.executescript(
                """
                PRAGMA journal_mode = OFF;
                PRAGMA synchronous = OFF;
                CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE subjects (
                    id INTEGER PRIMARY KEY,
                    type INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    name_cn TEXT NOT NULL,
                    name_norm TEXT NOT NULL,
                    name_cn_norm TEXT NOT NULL,
                    aliases_norm TEXT NOT NULL,
                    infobox TEXT NOT NULL,
                    air_date TEXT NOT NULL,
                    season INTEGER,
                    imdb_id TEXT NOT NULL,
                    tmdb_id TEXT NOT NULL
                );
                CREATE TABLE episodes (
                    id INTEGER PRIMARY KEY,
                    subject_id INTEGER NOT NULL,
                    sort REAL NOT NULL,
                    type INTEGER NOT NULL,
                    name TEXT NOT NULL
                );
                CREATE INDEX subjects_imdb ON subjects(imdb_id);
                CREATE INDEX subjects_tmdb ON subjects(tmdb_id);
                CREATE INDEX subjects_name ON subjects(name_norm);
                CREATE INDEX subjects_name_cn ON subjects(name_cn_norm);
                CREATE INDEX episodes_lookup ON episodes(subject_id, type, sort);
                """
            )
            subject_rows = []
            for item in _iter_jsonlines(directory / "subject.jsonlines"):
                if int(item.get("type") or 0) not in (2, 6):
                    continue
                subject_id = int(item["id"])
                relevant_subjects.add(subject_id)
                name = str(item.get("name") or "")
                name_cn = str(item.get("name_cn") or "")
                infobox = str(item.get("infobox") or "")
                alias_values = [_normalise(value) for value in _aliases(infobox)]
                subject_rows.append(
                    (
                        subject_id,
                        int(item["type"]),
                        name,
                        name_cn,
                        _normalise(name),
                        _normalise(name_cn),
                        "|" + "|".join(alias_values) + "|",
                        infobox,
                        str(item.get("date") or ""),
                        _season_number(name, name_cn, infobox),
                        _external_id(infobox, "imdb"),
                        _external_id(infobox, "tmdb"),
                    )
                )
                if len(subject_rows) >= 5000:
                    database.executemany(
                        "INSERT INTO subjects VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", subject_rows
                    )
                    subject_rows.clear()
            if subject_rows:
                database.executemany(
                    "INSERT INTO subjects VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", subject_rows
                )

            episode_rows = []
            for item in _iter_jsonlines(directory / "episode.jsonlines"):
                subject_id = int(item.get("subject_id") or 0)
                if subject_id not in relevant_subjects:
                    continue
                episode_rows.append(
                    (
                        int(item["id"]),
                        subject_id,
                        float(item.get("sort") or 0),
                        int(item.get("type") or 0),
                        str(item.get("name") or ""),
                    )
                )
                if len(episode_rows) >= 5000:
                    database.executemany(
                        "INSERT INTO episodes VALUES (?,?,?,?,?)", episode_rows
                    )
                    episode_rows.clear()
            if episode_rows:
                database.executemany("INSERT INTO episodes VALUES (?,?,?,?,?)", episode_rows)
            database.execute(
                "INSERT INTO metadata VALUES ('signature', ?)",
                (_archive_signature(directory),),
            )
            database.execute(
                "INSERT INTO metadata VALUES ('directory', ?)", (str(directory),)
            )
        os.chmod(temporary, 0o600)
        temporary.replace(self.index_path)

    async def ensure(self) -> Path | None:
        directories = _archive_dirs()
        if not directories:
            return None
        directory = directories[0]
        if self._valid_for(directory):
            return directory
        async with self._lock:
            if not self._valid_for(directory):
                await asyncio.to_thread(self._build, directory)
        return directory

    def _subject_rows(
        self, title: str, imdb_id: str, tmdb_id: str
    ) -> list[sqlite3.Row]:
        title_norm = _normalise(title)
        clauses: list[str] = []
        values: list[Any] = []
        if imdb_id:
            clauses.append("imdb_id = ?")
            values.append(imdb_id.casefold())
        if tmdb_id:
            clauses.append("tmdb_id = ?")
            values.append(tmdb_id)
        if title_norm:
            clauses.extend(
                (
                    "name_norm = ?",
                    "name_cn_norm = ?",
                    "aliases_norm LIKE ?",
                    "name_norm LIKE ?",
                    "name_cn_norm LIKE ?",
                )
            )
            values.extend(
                (
                    title_norm,
                    title_norm,
                    f"%|{title_norm}|%",
                    f"{title_norm}%",
                    f"{title_norm}%",
                )
            )
        if not clauses:
            return []
        with sqlite3.connect(self.index_path) as database:
            database.row_factory = sqlite3.Row
            return database.execute(
                f"SELECT * FROM subjects WHERE {' OR '.join(clauses)} LIMIT 100", values
            ).fetchall()

    async def find_subject(
        self,
        request: AnnotationRequest,
        imdb_id: str,
        season: int | None,
    ) -> dict[str, Any] | None:
        if not await self.ensure():
            return None
        rows = await asyncio.to_thread(
            self._subject_rows,
            request.media.title,
            imdb_id,
            str(request.media.tmdb_id),
        )
        wanted_type = None if request.media.media_type == "movie" else season
        if request.media.media_type == "show":
            rows = [row for row in rows if row["season"] == wanted_type]
        if len(rows) != 1:
            return None
        return dict(rows[0])

    async def find_episode(self, subject_id: int, episode: int) -> dict[str, Any] | None:
        if not self.index_path.is_file():
            return None

        def query() -> sqlite3.Row | None:
            with sqlite3.connect(self.index_path) as database:
                database.row_factory = sqlite3.Row
                return database.execute(
                    "SELECT * FROM episodes WHERE subject_id=? AND type=0 AND sort=?",
                    (subject_id, episode),
                ).fetchone()

        row = await asyncio.to_thread(query)
        return dict(row) if row else None


class ArchiveUpdater:
    def __init__(self, index: ArchiveIndex) -> None:
        self.index = index
        self._lock = asyncio.Lock()

    @staticmethod
    def _state() -> dict[str, Any]:
        try:
            value = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _save_state(value: dict[str, Any]) -> None:
        temporary = STATE_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        os.chmod(temporary, 0o600)
        temporary.replace(STATE_PATH)

    @staticmethod
    def due(hours: int) -> bool:
        try:
            checked_at = float(ArchiveUpdater._state().get("checked_at") or 0)
        except (TypeError, ValueError):
            checked_at = 0
        return time.time() - checked_at >= max(1, hours) * 3600

    @staticmethod
    def _safe_extract(archive: Path, destination: Path) -> Path:
        with zipfile.ZipFile(archive) as source:
            base = destination.resolve()
            for member in source.infolist():
                target = (destination / member.filename).resolve()
                if target != base and base not in target.parents:
                    raise RuntimeError("Archive 压缩包包含不安全路径")
            source.extractall(destination)
        matches = [path.parent for path in destination.rglob("subject.jsonlines")]
        matches = [
            path
            for path in matches
            if all((path / name).is_file() for name in REQUIRED_ARCHIVE_FILES)
        ]
        if len(matches) != 1:
            raise RuntimeError("Archive 解压后未找到唯一的 JSONLines 数据目录")
        return matches[0]

    async def update(self) -> bool:
        async with self._lock:
            MANAGED_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            state = self._state()
            async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
                metadata_response = await client.get(
                    LATEST_ARCHIVE_URL, headers={"User-Agent": USER_AGENT}
                )
                metadata_response.raise_for_status()
                metadata = metadata_response.json()
                name = str(metadata.get("name") or "")
                url = str(metadata.get("browser_download_url") or "")
                digest = str(metadata.get("digest") or "")
                if not name or not url or not digest.startswith("sha256:"):
                    raise RuntimeError("Archive latest.json 缺少下载地址或 SHA-256")
                if Path(name).name != name:
                    raise RuntimeError("Archive latest.json 包含不安全文件名")
                if state.get("name") == name and (MANAGED_ARCHIVE_DIR / "current").is_dir():
                    self._save_state({**state, "checked_at": time.time()})
                    return False
                download = MANAGED_ARCHIVE_DIR / f".{name}.download"
                checksum = hashlib.sha256()
                async with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as response:
                    response.raise_for_status()
                    with download.open("wb") as target:
                        async for chunk in response.aiter_bytes(1024 * 1024):
                            target.write(chunk)
                            checksum.update(chunk)
                if checksum.hexdigest() != digest.removeprefix("sha256:"):
                    download.unlink(missing_ok=True)
                    raise RuntimeError("Archive SHA-256 校验失败")

            staging = MANAGED_ARCHIVE_DIR / ".extracting"
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir()
            try:
                extracted = await asyncio.to_thread(self._safe_extract, download, staging)
                prepared = MANAGED_ARCHIVE_DIR / ".prepared"
                shutil.rmtree(prepared, ignore_errors=True)
                extracted.replace(prepared)
                # Build and validate the replacement index before touching the
                # active Archive. A failed build therefore leaves the last good
                # data directory and its index available.
                await asyncio.to_thread(self.index._build, prepared)
                current = MANAGED_ARCHIVE_DIR / "current"
                previous = MANAGED_ARCHIVE_DIR / ".previous"
                shutil.rmtree(previous, ignore_errors=True)
                if current.exists():
                    current.replace(previous)
                prepared.replace(current)
                shutil.rmtree(previous, ignore_errors=True)
                self._save_state(
                    {"name": name, "digest": digest, "checked_at": time.time()}
                )
                return True
            finally:
                download.unlink(missing_ok=True)
                shutil.rmtree(staging, ignore_errors=True)


class BangumiPlugin:
    manifest = PluginManifest(
        plugin_api_version=PLUGIN_API_VERSION,
        plugin_id="bangumi",
        name="Bangumi",
        description="优先使用本地 Archive，按季同步状态和评分并标记已看单集。",
        capabilities=frozenset({"wishlist", "progress", "complete", "dropped", "rating"}),
        settings=(
            SettingField(
                key="token",
                label="Bangumi Access Token",
                secret=True,
                required=True,
                placeholder="粘贴 Access Token",
                help_text="可在 next.bgm.tv/demo/access-token 生成。",
            ),
            SettingField(
                key="archive_update_hours",
                label="Archive 更新间隔（小时）",
                placeholder="168",
                help_text="默认每 168 小时检查一次；标注时在后台触发更新。",
            ),
        ),
        credential_keys=("token",),
    )

    def __init__(self) -> None:
        self.index = ArchiveIndex()
        self.updater = ArchiveUpdater(self.index)
        self._update_task: asyncio.Task[bool] | None = None
        self._cached_username = ""

    @staticmethod
    def _token(context: PluginContext) -> str:
        token = context.get("token").strip()
        if not token:
            raise RuntimeError("模块已启用但尚未填写 Bangumi Access Token")
        return token

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def _request(
        self, token: str, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        async with httpx.AsyncClient(base_url=API_BASE, timeout=20) as client:
            return await client.request(
                method, path, headers=self._headers(token), **kwargs
            )

    async def validate_settings(
        self, values: dict[str, str], context: PluginContext
    ) -> None:
        token = values.get("token", "").strip()
        if not token:
            raise RuntimeError("Access Token 不能为空")
        raw_hours = values.get("archive_update_hours", "").strip() or "168"
        try:
            if int(raw_hours) < 1:
                raise ValueError
        except ValueError as exc:
            raise RuntimeError("Archive 更新间隔必须是大于 0 的整数小时") from exc
        response = await self._request(token, "GET", "/v0/me")
        response.raise_for_status()

    async def identity(self, context: PluginContext) -> dict[str, Any] | None:
        token = context.get("token").strip()
        if not token:
            return None
        try:
            self._schedule_archive_update(context)
            response = await self._request(token, "GET", "/v0/me")
            response.raise_for_status()
            body = response.json()
            self._cached_username = str(body.get("username") or "")
            return body
        except Exception:
            return {"username": "Token 无效或 Bangumi 暂时不可用", "invalid": True}

    def _schedule_archive_update(self, context: PluginContext) -> None:
        try:
            hours = int(context.get("archive_update_hours", "") or "168")
        except ValueError:
            hours = 168
        if not self.updater.due(hours):
            return
        if self._update_task is None or self._update_task.done():
            self._update_task = asyncio.create_task(self.updater.update())
            self._update_task.add_done_callback(self._archive_update_done)

    @staticmethod
    def _archive_update_done(task: asyncio.Task[bool]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            state = ArchiveUpdater._state()
            ArchiveUpdater._save_state(
                {**state, "checked_at": time.time(), "error": str(exc)[:1000]}
            )

    @staticmethod
    def _imdb_id(request: AnnotationRequest) -> str:
        return next(
            (
                item.value.strip().casefold()
                for item in request.media.external_ids
                if item.provider.casefold() == "imdb" and item.value.strip()
            ),
            "",
        )

    @staticmethod
    def _candidate(item: dict[str, Any]) -> dict[str, Any]:
        infobox_value = item.get("infobox") or ""
        if isinstance(infobox_value, list):
            infobox = "\n".join(
                f"|{entry.get('key', '')}= {entry.get('value', '')}"
                for entry in infobox_value
                if isinstance(entry, dict)
            )
        else:
            infobox = str(infobox_value)
        name = str(item.get("name") or "")
        name_cn = str(item.get("name_cn") or "")
        return {
            **item,
            "name": name,
            "name_cn": name_cn,
            "infobox": infobox,
            "season": _season_number(name, name_cn, infobox),
            "imdb_id": _external_id(infobox, "imdb"),
            "tmdb_id": _external_id(infobox, "tmdb"),
        }

    async def _api_subject(
        self,
        token: str,
        request: AnnotationRequest,
        imdb_id: str,
        season: int | None,
    ) -> dict[str, Any] | None:
        response = await self._request(
            token,
            "POST",
            "/v0/search/subjects",
            params={"limit": 50},
            json={
                "keyword": request.media.title,
                "sort": "match",
                "filter": {"type": [2, 6]},
            },
        )
        response.raise_for_status()
        candidates = [
            self._candidate(item)
            for item in response.json().get("data", [])
            if isinstance(item, dict)
        ]
        if request.media.media_type == "show":
            candidates = [item for item in candidates if item["season"] == season]
        exact_external = [
            item
            for item in candidates
            if (imdb_id and item["imdb_id"] == imdb_id)
            or item["tmdb_id"] == str(request.media.tmdb_id)
        ]
        if len(exact_external) == 1:
            return exact_external[0]
        title = _normalise(request.media.title)
        exact_title = [
            item
            for item in candidates
            if any(
                value == title or value.startswith(title)
                for value in (
                    _normalise(item["name"]),
                    _normalise(item["name_cn"]),
                )
                if value
            )
        ]
        return exact_title[0] if len(exact_title) == 1 else None

    async def _resolve_subject(
        self, token: str, request: AnnotationRequest
    ) -> tuple[dict[str, Any] | None, str]:
        imdb_id = self._imdb_id(request)
        season = request.media.season_number
        local = await self.index.find_subject(request, imdb_id, season)
        if local:
            return local, "archive"
        remote = await self._api_subject(token, request, imdb_id, season)
        return remote, "api"

    async def _resolve_episode(
        self, token: str, subject_id: int, number: int
    ) -> dict[str, Any] | None:
        local = await self.index.find_episode(subject_id, number)
        if local:
            return local
        response = await self._request(
            token,
            "GET",
            "/v0/episodes",
            params={"subject_id": subject_id, "type": 0, "limit": 100},
        )
        response.raise_for_status()
        matches = [
            item
            for item in response.json().get("data", [])
            if float(item.get("sort") or 0) == number and int(item.get("type") or 0) == 0
        ]
        return matches[0] if len(matches) == 1 else None

    async def _collection(self, token: str, subject_id: int) -> dict[str, Any] | None:
        if not self._cached_username:
            identity = await self._request(token, "GET", "/v0/me")
            identity.raise_for_status()
            self._cached_username = str(identity.json().get("username") or "")
        if not self._cached_username:
            raise RuntimeError("Bangumi 账号资料缺少 username")
        response = await self._request(
            token,
            "GET",
            f"/v0/users/{self._cached_username}/collections/{subject_id}",
        )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def _write_subject(
        self,
        token: str,
        subject_id: int,
        status: str | None,
        rating: float | None,
    ) -> list[str]:
        current = await self._collection(token, subject_id)
        payload: dict[str, Any] = {}
        if status:
            incoming = SUBJECT_STATUS[status]
            existing = int((current or {}).get("type") or 0)
            if incoming != existing and STATUS_PRIORITY.get(
                incoming, 0
            ) >= STATUS_PRIORITY.get(existing, 0):
                payload["type"] = incoming
        if rating is not None:
            payload["rate"] = 0 if rating <= 0 else max(1, min(10, round(rating)))
        if not payload:
            return []
        method = "PATCH" if current else "POST"
        response = await self._request(
            token, method, f"/v0/users/-/collections/{subject_id}", json=payload
        )
        if response.status_code not in (200, 202, 204):
            response.raise_for_status()
        parts = []
        if "type" in payload:
            parts.append(f"状态 {status}")
        if "rate" in payload:
            parts.append("清除评分" if payload["rate"] == 0 else f"评分 {payload['rate']}")
        return parts

    async def mark(
        self, request: AnnotationRequest, context: PluginContext
    ) -> MarkerResult:
        try:
            token = self._token(context)
            self._schedule_archive_update(context)
            source_type = request.media.source_media_type or request.media.media_type
            if request.media.media_type == "show" and source_type == "show":
                return MarkerResult("bangumi", "ignored", "Bangumi 按季收藏，不支持整剧标注")
            if source_type == "episode" and request.rating is not None:
                return MarkerResult("bangumi", "ignored", "Bangumi 不支持单集评分")
            if request.media.media_type == "show" and request.media.season_number is None:
                return MarkerResult("bangumi", "ignored", "缺少季号，无法定位 Bangumi 季度条目")

            subject, source = await self._resolve_subject(token, request)
            if not subject:
                return MarkerResult(
                    "bangumi",
                    "ignored",
                    f"Archive 与 Bangumi API 均未唯一匹配条目，已忽略（tmdb:{request.media.tmdb_id}）",
                )
            subject_id = int(subject["id"])
            actions: list[str] = []
            if source_type == "episode" and request.rating is None:
                number = request.media.episode_number
                if number is None:
                    raise RuntimeError("单集标注缺少集号")
                episode = await self._resolve_episode(token, subject_id, number)
                if not episode:
                    return MarkerResult(
                        "bangumi", "ignored", f"未唯一匹配第 {number} 集", str(subject_id)
                    )
                desired = (
                    "complete"
                    if request.status == "complete" or request.media.is_last_episode
                    else "progress"
                )
                actions.extend(await self._write_subject(token, subject_id, desired, None))
                response = await self._request(
                    token,
                    "PUT",
                    f"/v0/users/-/collections/-/episodes/{int(episode['id'])}",
                    json={"type": 2},
                )
                if response.status_code not in (200, 202, 204):
                    response.raise_for_status()
                actions.append(f"第 {number} 集看过")
            else:
                actions.extend(
                    await self._write_subject(
                        token, subject_id, request.status, request.rating
                    )
                )
            return MarkerResult(
                "bangumi",
                "success",
                f"已更新{'，'.join(actions) or '无需修改'}（{source}:subject:{subject_id}）",
                str(subject_id),
            )
        except Exception as exc:
            return MarkerResult("bangumi", "failed", str(exc))


plugin = BangumiPlugin()
