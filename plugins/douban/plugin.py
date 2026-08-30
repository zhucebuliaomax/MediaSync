from __future__ import annotations

import asyncio
import html
import json
import os
import re
import time
from html.parser import HTMLParser
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from mediasync.models import AnnotationRequest, MarkerResult
from mediasync.synccore.plugin_api import (
    PLUGIN_API_VERSION,
    PluginContext,
    PluginManifest,
    SettingField,
)


DOUBANINFO_URL = "https://doubaninfo.com/api/v1_douban.php"
DOUBAN_BASE_URL = "https://movie.douban.com"
CACHE_PATH = Path(__file__).with_name("subject_cache.json")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

STATUS_TO_INTEREST = {
    "wishlist": "wish",
    "progress": "do",
    "complete": "collect",
}
INTEREST_PRIORITY = {None: 0, "wish": 1, "do": 2, "collect": 3}
DOUBAN_SUBJECT_RE = re.compile(
    r"https?://movie\.douban\.com/subject/(?P<subject_id>\d+)(?:/|\b)"
)
IMDB_RE = re.compile(r"tt\d{5,}", re.IGNORECASE)


class InterestFormParser(HTMLParser):
    """Extract fields that must survive an interest/rating update."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, str] = {}
        self.checked: set[str] = set()
        self._textarea_name: str | None = None
        self._textarea_parts: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        attributes = {key: value for key, value in attrs}
        if tag == "input":
            name = attributes.get("name")
            if not name:
                return
            self.values[name] = attributes.get("value") or ""
            if "checked" in attributes:
                self.checked.add(name)
        elif tag == "textarea":
            self._textarea_name = attributes.get("name")
            self._textarea_parts = []

    def handle_data(self, data: str) -> None:
        if self._textarea_name:
            self._textarea_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea" and self._textarea_name:
            self.values[self._textarea_name] = "".join(self._textarea_parts)
            self._textarea_name = None
            self._textarea_parts = []


def parse_cookie(cookie_header: str) -> dict[str, str]:
    parsed = SimpleCookie()
    try:
        parsed.load(cookie_header.strip())
    except Exception as exc:
        raise RuntimeError("豆瓣 Cookie 格式无法解析") from exc
    cookies = {key: morsel.value for key, morsel in parsed.items()}
    if not cookies:
        raise RuntimeError("豆瓣 Cookie 为空或格式无法解析")
    if not cookies.get("dbcl2"):
        raise RuntimeError("豆瓣 Cookie 缺少登录凭据 dbcl2")
    if not cookies.get("ck"):
        raise RuntimeError("豆瓣 Cookie 缺少表单校验值 ck")
    return cookies


def imdb_id(request: AnnotationRequest) -> str:
    for external_id in request.media.external_ids:
        if external_id.provider.lower() == "imdb":
            return external_id.value.strip()
    return ""


def extract_subject_id(body: str) -> str | None:
    match = DOUBAN_SUBJECT_RE.search(html.unescape(body).replace("\\/", "/"))
    return match.group("subject_id") if match else None


def merge_interest(current: str | None, incoming: str | None) -> str | None:
    if INTEREST_PRIORITY.get(current, 0) >= INTEREST_PRIORITY.get(incoming, 0):
        return current
    return incoming


def douban_rating(rating: float) -> int:
    """Convert SyncCore's 0-10 score to Douban's 1-5 stars."""

    if rating <= 0:
        return 0
    return max(1, min(5, int(rating / 2 + 0.5)))


class DoubanPlugin:
    manifest = PluginManifest(
        plugin_api_version=PLUGIN_API_VERSION,
        plugin_id="douban",
        name="豆瓣",
        description=(
            "可标记想看、在看、看过和评分。"
        ),
        capabilities=frozenset({"wishlist", "progress", "complete", "rating"}),
        settings=(
            SettingField(
                key="cookie",
                label="豆瓣 Cookie",
                secret=True,
                required=True,
                placeholder="粘贴 Cookie",
                help_text="点击前往豆瓣。",
            ),
            SettingField(
                key="api_key",
                label="豆影 API Key",
                secret=True,
                required=True,
                placeholder="粘贴 API Key",
                help_text=(
                    "豆影 API 用于查询豆瓣条目，点此获取。"
                    "插件会缓存转换结果以降低请求频率。"
                ),
            ),
        ),
        credential_keys=("cookie", "api_key"),
    )

    def __init__(self) -> None:
        self.cache_path = CACHE_PATH
        self._resolver_lock = asyncio.Lock()

    async def validate_settings(
        self, values: dict[str, str], context: PluginContext
    ) -> None:
        api_key = values.get("api_key", "").strip()
        if not api_key:
            raise RuntimeError("豆影 API 出错：API Key 不能为空")

        # Validation deliberately bypasses the persistent conversion cache. The
        # fixed IMDb item is only a health check and must never be saved there.
        try:
            query = urlencode({"url": "tt0111161", "key": api_key})
            resolver_url = f"{DOUBANINFO_URL}?{query}&format&douban"
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                response = await client.get(
                    resolver_url,
                    headers={"Accept": "text/plain", "User-Agent": USER_AGENT},
                )
            response.raise_for_status()
            subject_id = extract_subject_id(response.text)
            if not subject_id:
                raise RuntimeError("未返回豆瓣条目链接")
        except Exception as exc:
            raise RuntimeError(f"豆影 API 出错：{exc}") from exc

        try:
            cookies = parse_cookie(values.get("cookie", ""))
            async with self._douban_client(cookies) as client:
                await self._interest_form(client, subject_id)
        except Exception as exc:
            raise RuntimeError(f"豆瓣 Cookie 出错：{exc}") from exc

    async def identity(self, context: PluginContext) -> dict[str, Any] | None:
        cookie = context.get("cookie").strip()
        api_key = context.get("api_key").strip()
        if not cookie or not api_key:
            return None
        try:
            await self.validate_settings(
                {"cookie": cookie, "api_key": api_key}, context
            )
            return {"display_name": "豆瓣 Cookie 与豆影 API 连接正常"}
        except Exception as exc:
            return {"username": str(exc), "invalid": True}

    def _load_cache(self) -> dict[str, Any]:
        if not self.cache_path.is_file():
            return {"subjects": {}, "requests": []}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"subjects": {}, "requests": []}
        if not isinstance(data, dict):
            return {"subjects": {}, "requests": []}
        subjects = data.get("subjects")
        requests = data.get("requests")
        return {
            "subjects": subjects if isinstance(subjects, dict) else {},
            "requests": requests if isinstance(requests, list) else [],
        }

    def _save_cache(self, data: dict[str, Any]) -> None:
        temporary = self.cache_path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.cache_path)

    async def _resolve_subject_id(
        self, cache_key: str, api_key: str, lookup: str | None = None
    ) -> str:
        # Keep the whole quota check/request/cache update serialized. This avoids
        # duplicate resolver calls when multiple webhooks for one title arrive.
        async with self._resolver_lock:
            cache = self._load_cache()
            cached = str(cache["subjects"].get(cache_key) or "")
            if cached:
                return cached

            now = time.time()
            calls = [
                float(item)
                for item in cache["requests"]
                if isinstance(item, (int, float)) and now - float(item) < 86400
            ]
            if len(calls) >= 200:
                raise RuntimeError("IMDb 转换服务已达到本地保护上限（200 次/24小时）")
            if sum(1 for called_at in calls if now - called_at < 60) >= 10:
                raise RuntimeError("IMDb 转换服务已达到本地保护上限（10 次/分钟）")

            # Count the attempt before sending it; failed HTTP calls may still count
            # against the provider's quota.
            calls.append(now)
            cache["requests"] = calls
            self._save_cache(cache)

            # The provider expects two bare query flags: &format&douban. This
            # client intentionally has no Douban cookies, so account credentials
            # can never be exposed to the third-party resolver.
            query = urlencode({"url": lookup or cache_key, "key": api_key})
            resolver_url = f"{DOUBANINFO_URL}?{query}&format&douban"
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                response = await client.get(
                    resolver_url,
                    headers={"Accept": "text/plain", "User-Agent": USER_AGENT},
                )
            response.raise_for_status()
            subject_id = extract_subject_id(response.text)
            if not subject_id:
                raise RuntimeError("IMDb 转换服务未返回豆瓣条目链接")
            cache["subjects"][cache_key] = subject_id
            self._save_cache(cache)
            return subject_id

    @staticmethod
    def _douban_client(cookies: dict[str, str]) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=DOUBAN_BASE_URL,
            cookies=cookies,
            timeout=20,
            follow_redirects=True,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "User-Agent": USER_AGENT,
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    @staticmethod
    async def _interest_form(
        client: httpx.AsyncClient, subject_id: str
    ) -> tuple[str | None, InterestFormParser]:
        response = await client.get(
            f"/j/subject/{subject_id}/interest",
            headers={"Referer": f"{DOUBAN_BASE_URL}/subject/{subject_id}/"},
        )
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as exc:
            raise RuntimeError("豆瓣 Cookie 已失效或收藏表单响应异常") from exc
        if not isinstance(body, dict) or not isinstance(body.get("html"), str):
            raise RuntimeError("豆瓣收藏表单响应缺少 HTML")
        parser = InterestFormParser()
        parser.feed(body["html"])
        current = str(body.get("interest_status") or "") or None
        if current not in INTEREST_PRIORITY:
            current = None
        return current, parser

    @staticmethod
    def _payload(
        cookies: dict[str, str],
        parser: InterestFormParser,
        interest: str,
        incoming_rating: float | None,
    ) -> dict[str, str]:
        if incoming_rating is None:
            rating = parser.values.get("rating", "")
        else:
            converted = douban_rating(incoming_rating)
            rating = "" if converted == 0 else str(converted)
        payload = {
            "ck": cookies["ck"],
            "interest": interest,
            "rating": rating,
            "foldcollect": parser.values.get("foldcollect", "F"),
            "tags": parser.values.get("tags", ""),
            "comment": parser.values.get("comment", ""),
        }
        if "private" in parser.checked:
            payload["private"] = "on"
        return payload

    @staticmethod
    async def _post_interest(
        client: httpx.AsyncClient, subject_id: str, payload: dict[str, str]
    ) -> None:
        response = await client.post(
            f"/j/subject/{subject_id}/interest",
            data=payload,
            headers={
                "Origin": DOUBAN_BASE_URL,
                "Referer": f"{DOUBAN_BASE_URL}/subject/{subject_id}/",
            },
        )
        response.raise_for_status()
        try:
            result: Any = response.json().get("r")
        except (AttributeError, ValueError) as exc:
            raise RuntimeError("豆瓣标注响应无法解析") from exc
        if isinstance(result, bool) or result != 0:
            raise RuntimeError("豆瓣拒绝了本次标注请求")

    async def mark(
        self, request: AnnotationRequest, context: PluginContext
    ) -> MarkerResult:
        if request.schema_version.split(".", 1)[0] != "1":
            return MarkerResult("douban", "failed", "不兼容的 AnnotationRequest 版本")

        external_imdb_id = imdb_id(request)
        source_type = request.media.source_media_type
        season = request.media.season_number
        if source_type == "season":
            if season is None:
                return MarkerResult("douban", "failed", "单季评分缺少季号")
            resolver_key = f"tmdb:{request.media.tmdb_id}:season:{season}"
            resolver_lookup = f"{request.media.title} Season {season}"
            matched_id = resolver_key
        else:
            if not external_imdb_id:
                return MarkerResult(
                    "douban",
                    "ignored",
                    "该 webhook 未触发豆瓣操作：SyncCore 未提供 IMDb 编号",
                )
            if not IMDB_RE.fullmatch(external_imdb_id):
                return MarkerResult(
                    "douban", "failed", "SyncCore 提供的 IMDb 编号格式无效"
                )
            resolver_key = external_imdb_id.lower()
            resolver_lookup = None
            matched_id = f"imdb:{resolver_key}"

        try:
            cookies = parse_cookie(context.get("cookie"))
            api_key = context.get("api_key").strip()
            if not api_key:
                raise RuntimeError("尚未配置 DoubanInfo API Key")
            if resolver_lookup is None:
                subject_id = await self._resolve_subject_id(resolver_key, api_key)
            else:
                subject_id = await self._resolve_subject_id(
                    resolver_key, api_key, resolver_lookup
                )
            desired_interest = STATUS_TO_INTEREST.get(request.status)

            async with self._douban_client(cookies) as client:
                current_interest, parser = await self._interest_form(client, subject_id)
                target_interest = merge_interest(current_interest, desired_interest)
                if target_interest is None:
                    # SyncCore keeps rating and status independent. Douban requires an
                    # interest state for ratings, so this module treats one as watched.
                    target_interest = "collect"

                current_rating = parser.values.get("rating", "")
                requested_rating = (
                    current_rating
                    if request.rating is None
                    else (str(douban_rating(request.rating)) if request.rating > 0 else "")
                )
                if (
                    target_interest == current_interest
                    and requested_rating == current_rating
                ):
                    return MarkerResult(
                        "douban",
                        "ignored",
                        f"状态和评分无需更新（{matched_id}）",
                        subject_id,
                    )

                payload = self._payload(
                    cookies, parser, target_interest, request.rating
                )
                await self._post_interest(client, subject_id, payload)

            actions: list[str] = []
            if target_interest != current_interest:
                label = {"wish": "想看", "do": "在看", "collect": "看过"}
                actions.append(f"状态 {label[target_interest]}")
            if request.rating is not None:
                converted = douban_rating(request.rating)
                actions.append("清除评分" if converted == 0 else f"评分 {converted} 星")
            return MarkerResult(
                "douban",
                "success",
                f"已更新{'，'.join(actions)}（{matched_id}）",
                subject_id,
            )
        except Exception as exc:
            return MarkerResult("douban", "failed", str(exc))


plugin = DoubanPlugin()
