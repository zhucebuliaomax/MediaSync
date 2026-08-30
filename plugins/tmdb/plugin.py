from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx

from mediasync.models import AnnotationRequest, MarkerResult
from mediasync.synccore.plugin_api import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
)


API_BASE = "https://api.themoviedb.org"
WEB_BASE = "https://www.themoviedb.org"


class TMDBPlugin:
    # TMDB v3 auth does not echo arbitrary OAuth state; its request token stays in session.
    oauth_uses_state = False
    manifest = PluginManifest(
        plugin_api_version=PLUGIN_API_VERSION,
        plugin_id="tmdb",
        name="TMDB",
        description="可标记想看、在看、看过和评分（支持单集评分）。",
        capabilities=frozenset({"wishlist", "rating"}),
        credential_keys=("session_id", "account_id", "username"),
    )

    @staticmethod
    def _headers(context: PluginContext) -> dict[str, str]:
        token = context.get_core("tmdb_api_token")
        if not token:
            raise RuntimeError("尚未配置 SyncCore 的 TMDB API token")
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def _request(
        self, context: PluginContext, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            base_url=API_BASE, timeout=20, follow_redirects=True
        ) as client:
            return await client.request(
                method, path, headers=self._headers(context), **kwargs
            )

    def auth_available(self, context: PluginContext) -> bool:
        return bool(context.get_core("tmdb_api_token"))

    async def identity(self, context: PluginContext) -> dict[str, Any] | None:
        session_id = context.get("session_id")
        if not session_id:
            return None
        try:
            response = await self._request(
                context, "GET", "/3/account", params={"session_id": session_id}
            )
            response.raise_for_status()
            return response.json()
        except Exception:
            return {"username": "session 无效或 TMDB 暂时不可用", "invalid": True}

    async def auth_start(
        self, context: PluginContext, callback_url: str, state: str
    ) -> tuple[str, dict[str, str]]:
        response = await self._request(context, "GET", "/3/authentication/token/new")
        response.raise_for_status()
        request_token = str(response.json()["request_token"])
        query = urlencode({"redirect_to": callback_url})
        return (
            f"{WEB_BASE}/authenticate/{request_token}?{query}",
            {"request_token": request_token},
        )

    async def auth_callback(
        self,
        context: PluginContext,
        callback_url: str,
        query: dict[str, str],
        state_data: dict[str, str],
    ) -> dict[str, str]:
        request_token = state_data.get("request_token", "")
        if not request_token:
            raise RuntimeError("TMDB 登录状态已过期")
        response = await self._request(
            context,
            "POST",
            "/3/authentication/session/new",
            json={"request_token": request_token},
        )
        response.raise_for_status()
        session_id = str(response.json()["session_id"])
        account_response = await self._request(
            context, "GET", "/3/account", params={"session_id": session_id}
        )
        account_response.raise_for_status()
        account = account_response.json()
        return {
            "session_id": session_id,
            "account_id": str(account["id"]),
            "username": str(account.get("username") or account.get("name") or ""),
        }

    async def mark(
        self, request: AnnotationRequest, context: PluginContext
    ) -> MarkerResult:
        session_id = context.get("session_id")
        if not session_id:
            return MarkerResult("tmdb", "failed", "模块已启用但尚未登录")
        try:
            actions: list[str] = []
            if request.status == "wishlist":
                account_id = context.get("account_id")
                if not account_id:
                    raise RuntimeError("TMDB 登录信息缺少 account_id，请重新登录")
                response = await self._request(
                    context,
                    "POST",
                    f"/3/account/{account_id}/watchlist",
                    params={"session_id": session_id},
                    json={
                        "media_type": (
                            "movie" if request.media.media_type == "movie" else "tv"
                        ),
                        "media_id": request.media.tmdb_id,
                        "watchlist": True,
                    },
                )
                response.raise_for_status()
                actions.append("想看状态已更新")
            if request.rating is not None:
                source_type = request.media.source_media_type
                if source_type == "season":
                    return MarkerResult(
                        "tmdb", "ignored", "TMDB 不支持单季评分"
                    )
                if source_type == "episode":
                    season = request.media.season_number
                    episode = request.media.episode_number
                    if season is None or episode is None:
                        raise RuntimeError("单集评分缺少季号或集号")
                    path = (
                        f"/3/tv/{request.media.tmdb_id}/season/{season}"
                        f"/episode/{episode}/rating"
                    )
                elif request.media.media_type == "movie":
                    path = f"/3/movie/{request.media.tmdb_id}/rating"
                else:
                    path = f"/3/tv/{request.media.tmdb_id}/rating"
                method = "DELETE" if request.rating <= 0 else "POST"
                kwargs = (
                    {} if request.rating <= 0 else {"json": {"value": request.rating}}
                )
                response = await self._request(
                    context,
                    method,
                    path,
                    params={"session_id": session_id},
                    **kwargs,
                )
                response.raise_for_status()
                actions.append(
                    "已删除评分"
                    if request.rating <= 0
                    else f"评分已更新为 {request.rating:g}"
                )
            return MarkerResult(
                "tmdb", "success" if actions else "ignored", "，".join(actions) or "无需处理"
            )
        except Exception as exc:
            return MarkerResult("tmdb", "failed", str(exc))


plugin = TMDBPlugin()
