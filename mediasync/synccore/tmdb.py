from __future__ import annotations

from typing import Any

import httpx

from mediasync.config import settings
from mediasync.models import MediaEvent, ResolvedMedia


class TMDBClient:
    """SyncCore's required metadata resolver; this is not an annotation plugin."""

    def __init__(self, api_token: str, client: httpx.AsyncClient | None = None):
        self.api_token = api_token
        self._client = client

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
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

    async def _tv_details(self, tmdb_id: int) -> dict[str, Any]:
        response = await self.request("GET", f"/3/tv/{tmdb_id}")
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _last_regular_episode(details: dict[str, Any]) -> tuple[int, int]:
        seasons = [
            item
            for item in details.get("seasons") or []
            if int(item.get("season_number") or 0) > 0
            and int(item.get("episode_count") or 0) > 0
        ]
        if not seasons:
            raise RuntimeError("TMDB 没有可用的季度集数")
        last = max(seasons, key=lambda item: int(item["season_number"]))
        return int(last["season_number"]), int(last["episode_count"])

    async def resolve(self, event: MediaEvent) -> ResolvedMedia:
        imdb_ids = [item.value for item in event.external_ids if item.provider == "imdb"]
        tmdb_ids = [int(item.value) for item in event.external_ids if item.provider == "tmdb"]
        tvdb_ids = [item.value for item in event.external_ids if item.provider == "tvdb"]

        if event.media_type == "movie":
            tmdb_id = tmdb_ids[0] if tmdb_ids else 0
            title = event.title
            if not tmdb_id and imdb_ids:
                found = await self._find_imdb(imdb_ids[0])
                results = found.get("movie_results") or []
                if results:
                    tmdb_id = int(results[0]["id"])
                    title = str(results[0].get("title") or title)
            if not tmdb_id:
                raise RuntimeError("TMDB 无法识别电影编号")
            return ResolvedMedia("movie", tmdb_id, title, "complete")

        if event.media_type == "show":
            tmdb_id = tmdb_ids[0] if tmdb_ids else 0
            title = event.title
            if not tmdb_id and imdb_ids:
                found = await self._find_imdb(imdb_ids[0])
                results = found.get("tv_results") or []
                if results:
                    tmdb_id = int(results[0]["id"])
                    title = str(results[0].get("name") or title)
            if not tmdb_id:
                raise RuntimeError("TMDB 无法识别剧目编号")
            return ResolvedMedia("show", tmdb_id, title, "complete")

        if event.media_type == "season":
            tmdb_id = 0
            season = event.season_number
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
            if not tmdb_id or season is None:
                raise RuntimeError("TMDB 无法确定剧目 ID 或季号")
            details = await self._tv_details(tmdb_id)
            return ResolvedMedia(
                "show",
                tmdb_id,
                str(details.get("name") or event.title),
                None,
                season,
            )

        if event.media_type != "episode":
            raise RuntimeError(f"暂不支持媒体类型 {event.media_type}")

        tmdb_id = 0
        season = event.season_number
        episode = event.episode_number
        title = event.title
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
            raise RuntimeError("TMDB 无法确定剧目 ID、季号或集号")

        details = await self._tv_details(tmdb_id)
        last_season, last_episode = self._last_regular_episode(details)
        is_last = (season, episode) >= (last_season, last_episode)
        return ResolvedMedia(
            "show",
            tmdb_id,
            str(details.get("name") or title),
            "complete" if is_last else "progress",
            season,
            episode,
            is_last,
        )
