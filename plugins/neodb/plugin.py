from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from mediasync.models import AnnotationRequest, MarkerResult
from mediasync.synccore.plugin_api import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
    SettingField,
)


STATUS_PRIORITY = {None: 0, "wishlist": 1, "progress": 2, "complete": 3, "dropped": 4}
CREDENTIALS_PATH = Path(__file__).with_name("app_credentials.json")


def merge_status(current: str | None, incoming: str | None) -> str | None:
    if STATUS_PRIORITY.get(current, 0) >= STATUS_PRIORITY.get(incoming, 0):
        return current
    return incoming


class NeoDBPlugin:
    manifest = PluginManifest(
        plugin_api_version=PLUGIN_API_VERSION,
        plugin_id="neodb",
        name="NeoDB",
        description="电影按作品、电视剧按季标记状态和评分（不支持单集或整剧评分）。",
        capabilities=frozenset({"wishlist", "progress", "complete", "rating"}),
        settings=(
            SettingField(
                key="client_id",
                label="Client ID",
                required=True,
                placeholder="填写 NeoDB OAuth 应用的 Client ID",
                help_text=(
                    "按照 NeoDB 文档注册 OAuth 应用，填写返回的 Client ID 和 "
                    "Client Secret，点此前往。"
                ),
                persist=False,
            ),
            SettingField(
                key="client_secret",
                label="Client Secret",
                secret=True,
                required=True,
                placeholder="填写 NeoDB OAuth 应用的 Client Secret",
                persist=False,
            ),
        ),
        credential_keys=("token",),
    )

    def __init__(self) -> None:
        self.base_url = os.getenv("NEODB_BASE_URL", "https://neodb.social").rstrip("/")
        self.visibility = int(os.getenv("NEODB_VISIBILITY", "0"))

    @staticmethod
    def _app_credentials() -> dict[str, Any]:
        if not CREDENTIALS_PATH.is_file():
            return {}
        try:
            data = json.loads(CREDENTIALS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def settings_values(self, context: PluginContext) -> dict[str, str]:
        credentials = self._app_credentials()
        return {
            "client_id": str(credentials.get("client_id") or ""),
            "client_secret": str(credentials.get("client_secret") or ""),
        }

    @staticmethod
    def _save_app_credentials(data: dict[str, Any]) -> None:
        temporary = CREDENTIALS_PATH.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        directory_stat = CREDENTIALS_PATH.parent.stat()
        try:
            os.chown(temporary, directory_stat.st_uid, directory_stat.st_gid)
        except PermissionError:
            pass
        os.chmod(temporary, 0o600)
        temporary.replace(CREDENTIALS_PATH)

    async def configure_settings(
        self, values: dict[str, str], context: PluginContext
    ) -> None:
        public_url = context.get_core("admin_public_url").rstrip("/")
        if not public_url.startswith(("http://", "https://")):
            raise RuntimeError("请先设置有效的 ADMIN_PUBLIC_URL")
        callback_url = f"{public_url}/oauth/plugins/neodb/callback"
        client_id = values.get("client_id", "").strip()
        client_secret = values.get("client_secret", "").strip()
        if not client_id or not client_secret:
            raise RuntimeError("Client ID 与 Client Secret 均为必填项")
        self._save_app_credentials(
            {
                "website": public_url,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": callback_url,
                "redirect_uris": [callback_url],
            }
        )

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    async def _request(
        self, token: str, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        async with httpx.AsyncClient(
            base_url=self.base_url, timeout=20, follow_redirects=True
        ) as client:
            return await client.request(
                method, path, headers=self._headers(token), **kwargs
            )

    def auth_available(self, context: PluginContext) -> bool:
        credentials = self._app_credentials()
        return bool(credentials.get("client_id") and credentials.get("client_secret"))

    async def identity(self, context: PluginContext) -> dict[str, Any] | None:
        token = context.get("token")
        if not token:
            return None
        try:
            response = await self._request(token, "GET", "/api/me")
            response.raise_for_status()
            return response.json()
        except Exception:
            return {"username": "token 无效或 NeoDB 暂时不可用", "invalid": True}

    async def auth_start(
        self, context: PluginContext, callback_url: str, state: str
    ) -> tuple[str, dict[str, str]]:
        if not self.auth_available(context):
            raise RuntimeError("请先填写 Client ID 与 Client Secret 并保存")
        credentials = self._app_credentials()
        query = urlencode(
            {
                "response_type": "code",
                "client_id": credentials["client_id"],
                "redirect_uri": callback_url,
                "scope": "read write",
                "state": state,
            }
        )
        return f"{self.base_url}/oauth/authorize?{query}", {}

    async def auth_callback(
        self,
        context: PluginContext,
        callback_url: str,
        query: dict[str, str],
        state_data: dict[str, str],
    ) -> dict[str, str]:
        credentials = self._app_credentials()
        if not credentials.get("client_id") or not credentials.get("client_secret"):
            raise RuntimeError("NeoDB OAuth 应用凭据不存在，请重新保存 Client ID/Secret")
        async with httpx.AsyncClient(base_url=self.base_url, timeout=20) as client:
            response = await client.post(
                "/oauth/token",
                data={
                    "client_id": credentials["client_id"],
                    "client_secret": credentials["client_secret"],
                    "code": query.get("code", ""),
                    "redirect_uri": callback_url,
                    "grant_type": "authorization_code",
                },
            )
        response.raise_for_status()
        token = str(response.json().get("access_token") or "")
        if not token:
            raise RuntimeError("NeoDB OAuth 未返回 access token")
        return {"token": token}

    @staticmethod
    def _uuid(data: Any) -> str | None:
        if isinstance(data, dict):
            for key in ("uuid", "item_uuid"):
                if data.get(key):
                    return str(data[key])
            for key in ("item", "data", "result"):
                found = NeoDBPlugin._uuid(data.get(key))
                if found:
                    return found
            if data.get("url"):
                parts = urlparse(str(data["url"])).path.rstrip("/").split("/")
                if parts:
                    return parts[-1]
        return None

    async def find_item(self, token: str, request: AnnotationRequest) -> tuple[str, str]:
        kind = "movie" if request.media.media_type == "movie" else "tv"
        url = f"https://www.themoviedb.org/{kind}/{request.media.tmdb_id}"
        source_type = request.media.source_media_type or request.media.media_type
        if request.media.media_type == "show" and source_type in ("season", "episode"):
            season = request.media.season_number
            if season is None:
                raise RuntimeError("按季匹配 NeoDB 条目时缺少季号")
            url += f"/season/{season}"
        response = await self._request(
            token, "GET", "/api/catalog/fetch", params={"url": url}, follow_redirects=False
        )
        if response.status_code >= 400:
            response.raise_for_status()
        item_uuid = self._uuid(response.json())
        if not item_uuid:
            raise RuntimeError("NeoDB 条目尚未抓取完成，请稍后由 Plex 重试")
        matched_id = f"tmdb:{request.media.tmdb_id}"
        if request.media.media_type == "show" and source_type in ("season", "episode"):
            matched_id += f":season:{request.media.season_number}"
        return item_uuid, matched_id

    async def mark(
        self, request: AnnotationRequest, context: PluginContext
    ) -> MarkerResult:
        token = context.get("token")
        if not token:
            return MarkerResult("neodb", "failed", "模块已启用但尚未登录")
        source_type = request.media.source_media_type or request.media.media_type
        if request.media.media_type == "show" and source_type == "show":
            return MarkerResult("neodb", "ignored", "NeoDB 不支持整剧状态或评分")
        if source_type == "episode" and request.rating is not None:
            return MarkerResult("neodb", "ignored", "NeoDB 不支持单集评分")
        desired_status = request.status
        try:
            item_uuid, matched_id = await self.find_item(token, request)
            preserved: dict[str, Any] = {
                "rating_grade": 0,
                "comment_text": "",
                "tags": [],
                "visibility": self.visibility,
            }
            current_status: str | None = None
            current = await self._request(token, "GET", f"/api/me/shelf/item/{item_uuid}")
            if current.status_code == 200:
                body = current.json()
                for key in preserved:
                    if body.get(key) is not None:
                        preserved[key] = body[key]
                current_status = str(body.get("shelf_type") or "") or None
            elif current.status_code not in (404, 422):
                current.raise_for_status()

            target_status = merge_status(current_status, desired_status)
            target_rating = preserved["rating_grade"]
            if request.rating is not None:
                target_rating = (
                    0 if request.rating <= 0 else max(1, min(10, round(request.rating)))
                )

            status_changed = bool(target_status and target_status != current_status)
            rating_changed = (
                request.rating is not None and target_rating != preserved["rating_grade"]
            )
            if not status_changed and not rating_changed:
                return MarkerResult(
                    "neodb",
                    "ignored",
                    f"状态和评分无需更新（{matched_id}）",
                    item_uuid,
                )

            mark = {
                "shelf_type": target_status or current_status or "complete",
                **preserved,
                "rating_grade": target_rating,
                "post_to_fediverse": False,
            }
            response = await self._request(
                token, "POST", f"/api/me/shelf/item/{item_uuid}", json=mark
            )
            response.raise_for_status()
            parts = [f"状态 {mark['shelf_type']}"]
            if request.rating is not None:
                parts.append("清除评分" if target_rating == 0 else f"评分 {target_rating}")
            return MarkerResult(
                "neodb", "success", f"已更新{'，'.join(parts)}（{matched_id}）", item_uuid
            )
        except Exception as exc:
            return MarkerResult("neodb", "failed", str(exc))


plugin = NeoDBPlugin()
