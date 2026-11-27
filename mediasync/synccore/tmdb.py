from __future__ import annotations

from dataclasses import replace
from typing import Any, Iterable

import httpx

from mediasync.config import settings
from mediasync.models import ExternalId, MediaEvent, ResolvedMedia
from mediasync.synccore.id_database import IdentifierDatabase, IdentifierMatch


class MediaResolutionError(RuntimeError):
    """Safe, locally authored explanation of a metadata resolution failure."""


class TMDBClient:
    """Resolve metadata from the local ID index first, then fall back to TMDB."""

    def __init__(
        self,
        api_token: str | None,
        client: httpx.AsyncClient | None = None,
        id_database: IdentifierDatabase | None = None,
    ):
        self.api_token = api_token or ""
        self._client = client
        self.id_database = id_database or IdentifierDatabase()

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if not self.api_token:
            raise MediaResolutionError("本地 ID 数据库未命中，且尚未配置 TMDB API Read Access Token")
        if self._client:
            return await self._client.request(method, path, headers=self.headers, **kwargs)
        async with httpx.AsyncClient(
            base_url=settings.tmdb_api_base_url, timeout=20, follow_redirects=True
        ) as client:
            return await client.request(method, path, headers=self.headers, **kwargs)

    async def validate(self) -> dict[str, Any]:
        response = await self.request("GET", "/3/configuration")
        response.raise_for_status()
        return response.json()

    async def _find_imdb(self, imdb_id: str) -> dict[str, Any]:
        return await self._find_external(imdb_id, "imdb_id")

    async def _find_external(self, external_id: str, source: str) -> dict[str, Any]:
        response = await self.request(
            "GET", f"/3/find/{external_id}", params={"external_source": source}
        )
        response.raise_for_status()
        return response.json()

    async def _details(self, media_type: str, tmdb_id: int) -> dict[str, Any]:
        endpoint = "movie" if media_type == "movie" else "tv"
        response = await self.request(
            "GET",
            f"/3/{endpoint}/{tmdb_id}",
            params={"append_to_response": "external_ids"},
        )
        response.raise_for_status()
        return response.json()

    async def _tv_details(self, tmdb_id: int) -> dict[str, Any]:
        return await self._details("show", tmdb_id)

    @staticmethod
    def _season_lengths(details: dict[str, Any]) -> dict[int, int]:
        seasons = {
            int(item["season_number"]): int(item["episode_count"])
            for item in details.get("seasons") or []
            if int(item.get("season_number") or 0) > 0
            and int(item.get("episode_count") or 0) > 0
        }
        if not seasons:
            raise MediaResolutionError("TMDB 没有可用的季度集数")
        return seasons

    @staticmethod
    def _tmdb_id(match: IdentifierMatch | None) -> int:
        if not match:
            return 0
        return next(
            (
                int(item.value)
                for item in match.external_ids
                if item.provider == "tmdb" and item.value.isdigit()
            ),
            0,
        )

    @staticmethod
    def _api_external_ids(details: dict[str, Any]) -> tuple[ExternalId, ...]:
        raw = details.get("external_ids") or {}
        if not isinstance(raw, dict):
            return ()
        result: list[ExternalId] = []
        for key, value in raw.items():
            if value is None or value == "":
                continue
            result.append(ExternalId(key.removesuffix("_id").casefold(), str(value)))
        return tuple(result)

    @staticmethod
    def _merge_ids(*groups: Iterable[ExternalId]) -> tuple[ExternalId, ...]:
        seen: set[tuple[str, str]] = set()
        result: list[ExternalId] = []
        for group in groups:
            for item in group:
                provider = item.provider.casefold()
                key = (provider, item.value)
                if item.value and key not in seen:
                    seen.add(key)
                    result.append(ExternalId(provider, item.value))
        return tuple(result)

    def _resolved_ids(
        self,
        event: MediaEvent,
        media_type: str,
        tmdb_id: int,
        details: dict[str, Any] | None = None,
        local_match: IdentifierMatch | None = None,
    ) -> tuple[ExternalId, ...]:
        resolved_tmdb = (ExternalId("tmdb", str(tmdb_id)),)
        match = local_match or self.id_database.lookup(
            replace(event, media_type=media_type, external_ids=resolved_tmdb)
        )
        local_ids = match.external_ids if match else ()
        api_ids = self._api_external_ids(details or {})
        return self._merge_ids(resolved_tmdb, local_ids, api_ids, event.external_ids)

    async def resolve(self, event: MediaEvent) -> ResolvedMedia:
        imdb_ids = [item.value for item in event.external_ids if item.provider == "imdb"]
        tmdb_ids = [int(item.value) for item in event.external_ids if item.provider == "tmdb"]
        tvdb_ids = [item.value for item in event.external_ids if item.provider == "tvdb"]
        local_match = self.id_database.lookup(event)
        local_tmdb_id = self._tmdb_id(local_match)

        if event.media_type == "movie":
            if local_tmdb_id:
                return ResolvedMedia(
                    "movie", local_tmdb_id, event.title, "complete",
                    external_ids=self._resolved_ids(
                        event, "movie", local_tmdb_id, local_match=local_match
                    ),
                )
            tmdb_id = tmdb_ids[0] if tmdb_ids else 0
            title = event.title
            if not tmdb_id and imdb_ids:
                found = await self._find_imdb(imdb_ids[0])
                results = found.get("movie_results") or []
                if results:
                    tmdb_id = int(results[0]["id"])
                    title = str(results[0].get("title") or title)
            if not tmdb_id and tvdb_ids:
                found = await self._find_external(tvdb_ids[0], "tvdb_id")
                results = found.get("movie_results") or []
                if results:
                    tmdb_id = int(results[0]["id"])
                    title = str(results[0].get("title") or title)
            if not tmdb_id:
                raise MediaResolutionError("TMDB 无法识别电影编号")
            details = await self._details("movie", tmdb_id)
            return ResolvedMedia(
                "movie", tmdb_id, str(details.get("title") or title), "complete",
                external_ids=self._resolved_ids(event, "movie", tmdb_id, details),
            )

        if event.media_type == "show":
            if local_tmdb_id:
                return ResolvedMedia(
                    "show", local_tmdb_id, event.title, "complete",
                    external_ids=self._resolved_ids(
                        event, "show", local_tmdb_id, local_match=local_match
                    ),
                )
            tmdb_id = tmdb_ids[0] if tmdb_ids else 0
            title = event.title
            if not tmdb_id and imdb_ids:
                found = await self._find_imdb(imdb_ids[0])
                results = found.get("tv_results") or []
                if results:
                    tmdb_id = int(results[0]["id"])
                    title = str(results[0].get("name") or title)
            if not tmdb_id and tvdb_ids:
                found = await self._find_external(tvdb_ids[0], "tvdb_id")
                results = found.get("tv_results") or []
                if results:
                    tmdb_id = int(results[0]["id"])
                    title = str(results[0].get("name") or title)
            if not tmdb_id:
                raise MediaResolutionError("TMDB 无法识别剧目编号")
            details = await self._details("show", tmdb_id)
            return ResolvedMedia(
                "show", tmdb_id, str(details.get("name") or title), "complete",
                external_ids=self._resolved_ids(event, "show", tmdb_id, details),
            )

        if event.media_type == "season":
            season = event.season_number
            if local_tmdb_id and season is not None:
                return ResolvedMedia(
                    "show", local_tmdb_id, event.title, None, season,
                    external_ids=self._resolved_ids(
                        event, "show", local_tmdb_id, local_match=local_match
                    ),
                )
            tmdb_id = 0
            for tvdb_id in tvdb_ids:
                found = await self._find_external(tvdb_id, "tvdb_id")
                results = found.get("tv_season_results") or []
                if results:
                    item = results[0]
                    tmdb_id = int(item["show_id"])
                    season = int(item.get("season_number") or season or 0)
                    break
            if not tmdb_id and tmdb_ids:
                tmdb_id = tmdb_ids[0]
            if not tmdb_id:
                for imdb_id in imdb_ids:
                    found = await self._find_imdb(imdb_id)
                    seasons = found.get("tv_season_results") or []
                    shows = found.get("tv_results") or []
                    if len(seasons) == 1:
                        item = seasons[0]
                        tmdb_id = int(item["show_id"])
                        season = int(item["season_number"])
                        break
                    if not seasons and len(shows) == 1:
                        tmdb_id = int(shows[0]["id"])
                        break
            if not tmdb_id or season is None:
                raise MediaResolutionError("TMDB 无法确定剧目 ID 或季号")
            details = await self._tv_details(tmdb_id)
            return ResolvedMedia(
                "show", tmdb_id, str(details.get("name") or event.title), None, season,
                external_ids=self._resolved_ids(event, "show", tmdb_id, details),
            )

        if event.media_type != "episode":
            raise MediaResolutionError(f"暂不支持媒体类型 {event.media_type}")

        tmdb_id = local_tmdb_id
        season = event.season_number
        episode = event.episode_number
        title = event.title
        if (
            tmdb_id
            and season
            and episode
            and event.event_type in {"rating.changed", "status.changed"}
        ):
            return ResolvedMedia(
                "show", tmdb_id, title, None, season, episode,
                external_ids=self._resolved_ids(
                    event, "show", tmdb_id, local_match=local_match
                ),
            )
        if not tmdb_id:
            for imdb_id in imdb_ids:
                found = await self._find_imdb(imdb_id)
                results = found.get("tv_episode_results") or []
                if results:
                    item = results[0]
                    tmdb_id = int(item["show_id"])
                    season = int(item.get("season_number") or season or 0)
                    episode = int(item.get("episode_number") or episode or 0)
                    title = str(item.get("name") or title)
                    break
                shows = found.get("tv_results") or []
                if shows:
                    tmdb_id = int(shows[0]["id"])
                    break

        if not tmdb_id:
            for tvdb_id in tvdb_ids:
                found = await self._find_external(tvdb_id, "tvdb_id")
                results = found.get("tv_episode_results") or []
                if results:
                    item = results[0]
                    tmdb_id = int(item["show_id"])
                    season = int(item.get("season_number") or season or 0)
                    episode = int(item.get("episode_number") or episode or 0)
                    break

        if not tmdb_id:
            for candidate in tmdb_ids:
                response = await self.request("GET", f"/3/tv/{candidate}")
                if response.status_code == 200:
                    tmdb_id = candidate
                    break
        if not tmdb_id or not season or not episode:
            raise MediaResolutionError("TMDB 无法确定剧目 ID、季号或集号")

        details = await self._tv_details(tmdb_id)
        lengths = self._season_lengths(details)
        last_season = max(lengths)
        last_episode = lengths[last_season]
        is_last = (season, episode) >= (last_season, last_episode)
        return ResolvedMedia(
            "show", tmdb_id, str(details.get("name") or title),
            "complete" if is_last else "progress", season, episode, is_last,
            self._resolved_ids(event, "show", tmdb_id, details, local_match=local_match),
            is_season_finale=episode == lengths[season] if season in lengths else None,
        )
