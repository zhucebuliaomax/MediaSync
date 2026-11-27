from __future__ import annotations

import asyncio
import hashlib
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from mediasync.models import AnnotationRequest, MarkerResult
from mediasync.synccore.plugin_api import (
    PLUGIN_API_VERSION, PluginContext, PluginManifest, SettingField,
)


STATES = {"wishlist": "Planning", "progress": "In progress", "complete": "Completed", "dropped": "Dropped"}


class YamtrackError(ValueError):
    """Safe to display in the admin and delivery logs."""


class MissingItem(YamtrackError):
    pass


def checked(response, expected=200):
    if response.status_code != expected:
        raise YamtrackError(f"Yamtrack 返回 HTTP {response.status_code}，请检查连接、账号或版本")
    return response


def form_values(form):
    values = {}
    for field in form.select("input[name], select[name], textarea[name]"):
        name = field["name"]
        if field.name == "select":
            selected = field.select_one("option[selected]") or field.select_one("option")
            values[name] = selected["value"] if selected else ""
        elif field.name == "textarea":
            values[name] = field.get_text().removeprefix("\n")
        else:
            values[name] = field.get("value", "")
    if not values.get("csrfmiddlewaretoken"):
        raise YamtrackError("Yamtrack 表单缺少 CSRF 令牌")
    return values


def matches(fields, expected):
    return all(fields.get(key) == value for key, value in expected.items())


def score_value(raw):
    try:
        score = Decimal(raw) if raw else None
        if score is not None and (not score.is_finite() or not 0 <= score <= 10):
            raise YamtrackError("Yamtrack 返回的评分不在 0–10 范围内")
        return score
    except InvalidOperation:
        raise YamtrackError("无法识别 Yamtrack 的评分字段") from None


def form_selector(client, action):
    path = client.base_url.join(action).path
    return f'form[hx-post^="{path}?"]'


async def page(client, path, **kwargs):
    response = await client.get(path, **kwargs)
    if response.status_code == 404:
        raise MissingItem("Yamtrack 未找到对应的 TMDB 条目")
    return BeautifulSoup(checked(response).content, "html.parser")


async def tracking_form(client, target):
    kind = target["media_type"]
    path = f"track_modal/tmdb/{kind}/{target['media_id']}"
    if kind == "season":
        path += "/" + target["season_number"]
    document = await page(client, path, params={"return_url": "/"})
    forms = document.select(form_selector(client, "media_save"))
    if len(forms) != 1:
        raise YamtrackError("无法识别 Yamtrack 标注表单")
    values = form_values(forms[0])
    if not matches(values, target) or not {"status", "score", "instance_id", "notes"} <= values.keys():
        raise YamtrackError("Yamtrack 返回的条目或表单字段不匹配")
    return values


async def episode_form(client, target):
    path = f"details/tmdb/tv/{target['media_id']}/show/season/{target['season_number']}"
    document = await page(client, path)
    forms = document.select(form_selector(client, "episode_save"))
    if not forms:
        raise YamtrackError("未识别到 Yamtrack 分集表单，请检查季号和实例版本")
    found = []
    for form in forms:
        values = form_values(form)
        if matches(values, target):
            modal = form.find_parent(attrs={"x-show": "trackOpen"})
            if modal is None or "end_date" not in values:
                raise YamtrackError("无法确认 Yamtrack 单集观看记录")
            watched = modal.select_one(form_selector(client, "media_delete") + ' input[name="instance_id"]')
            if watched is None and modal.find(string=lambda s: s and s.strip() == "Not watched yet") is None:
                raise YamtrackError("无法确认该集是否已看")
            found.append((values, bool(watched)))
    if len(found) != 1:
        raise MissingItem("Yamtrack 找不到唯一匹配的单集")
    return found[0]


async def submit(client, path, fields):
    response = await client.post(path, params={"next": "/"}, data=fields, headers={"HX-Request": "true"})
    checked(response, 204)


class YamtrackPlugin:
    manifest = PluginManifest(
        plugin_api_version=PLUGIN_API_VERSION,
        plugin_id="yamtrack",
        name="Yamtrack",
        description="按 TMDB 同步电影、整剧、季的状态和评分，以及指定单集的已看记录。",
        capabilities=frozenset({*STATES, "rating"}),
        settings=(
            SettingField("base_url", "实例地址", required=True, placeholder="https://yamtrack.example.com"),
            SettingField("username", "Yamtrack 用户名", required=True),
            SettingField("password", "Yamtrack 密码", secret=True, required=True,
                         help_text="使用可在该实例用密码登录的本地账号。", bound_to=("base_url", "username")),
        ),
        credential_keys=("password",),
    )

    def __init__(self):
        self._lock = asyncio.Lock()
        self._session_key = None
        self._cookies = None

    @asynccontextmanager
    async def session(self, context):
        url = context.get("base_url").rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise YamtrackError("请填写 Yamtrack 实例的 HTTP(S) 地址")
        username, password = context.get("username"), context.get("password")
        if not username or not password:
            raise YamtrackError("请填写 Yamtrack 用户名和密码")
        key = (url, username, hashlib.sha256(password.encode()).digest())
        cookies = self._cookies if key == self._session_key else None
        async with httpx.AsyncClient(base_url=url + "/", cookies=cookies, timeout=25,
                                     follow_redirects=False, headers={"Referer": url + "/"}) as client:
            account = await client.get("settings/account")
            if account.is_redirect:
                login_page = checked(await client.get("accounts/login/"))
                login = BeautifulSoup(login_page.content, "html.parser")
                field = login.select_one('form input[name="password"]')
                if field is None:
                    raise YamtrackError("此 Yamtrack 实例未提供本地密码登录")
                fields = form_values(field.find_parent("form"))
                response = await client.post("accounts/login/", data={
                    "csrfmiddlewaretoken": fields["csrfmiddlewaretoken"],
                    "login": username, "password": password,
                })
                if response.status_code != 302:
                    raise YamtrackError(f"Yamtrack 登录未成功（HTTP {response.status_code}）")
                account = await client.get("settings/account")
            document = BeautifulSoup(checked(account).content, "html.parser")
            field = document.select_one('input[name="username"]')
            if not field or field.get("value", "").casefold() != username.casefold():
                raise YamtrackError("无法确认已登录的 Yamtrack 账号")
            self._session_key, self._cookies = key, httpx.Cookies(client.cookies)
            yield client

    async def validate_settings(self, values, context):
        try:
            async with self.session(context):
                pass
        except httpx.HTTPError:
            raise YamtrackError("无法连接 Yamtrack 实例") from None

    async def identity(self, context):
        if not context.get("password"):
            return None
        try:
            await self.validate_settings(context.values, context)
        except ValueError as exc:
            return {"invalid": True, "display_name": str(exc) if isinstance(exc, YamtrackError) else "实例地址无效"}
        return {"username": context.get("username")}

    async def mark(self, request: AnnotationRequest, context: PluginContext):
        media = request.media
        level = media.source_media_type or media.media_type
        if request.schema_version.split(".")[0] != "1":
            return MarkerResult("yamtrack", "failed", "不兼容的标注请求版本")
        if level not in {"movie", "show", "season", "episode"} or media.tmdb_id <= 0 or (
            media.media_type != ("movie" if level == "movie" else "show")
        ):
            return MarkerResult("yamtrack", "ignored", "媒体类型或 TMDB ID 无效")
        target = {"source": "tmdb", "media_id": str(media.tmdb_id)}
        item = f"{'movie' if level == 'movie' else 'tv'}/tmdb/{media.tmdb_id}"
        if level in {"season", "episode"}:
            if media.season_number is None or media.season_number < 0:
                return MarkerResult("yamtrack", "ignored", "缺少有效季号")
            target["season_number"] = str(media.season_number)
            item += "/" + target["season_number"]
        if level == "episode":
            if media.episode_number is None or media.episode_number < 1:
                return MarkerResult("yamtrack", "ignored", "缺少有效集号")
            if request.source_event != "playback.completed" and request.status != "complete":
                return MarkerResult("yamtrack", "ignored", "单集只支持标记已看")
            target["episode_number"] = str(media.episode_number)
            item += "/" + target["episode_number"]
        else:
            target["media_type"] = "tv" if level == "show" else level
        try:
            # Synchronize read/modify/verify across concurrent events in this service.
            async with self._lock, self.session(context) as client:
                if level == "episode":
                    fields, watched = await episode_form(client, target)
                    if not watched:
                        fields["end_date"] = request.occurred_at.isoformat()
                        await submit(client, "episode_save", fields)
                        try:
                            _, watched = await episode_form(client, target)
                        except MissingItem:
                            raise YamtrackError("写入后无法回读该集") from None
                        if not watched:
                            raise YamtrackError("回读未确认该集已看")
                    message = "单集已看" + ("；单集评分已忽略" if request.rating is not None else "")
                else:
                    message = await self.mark_title(client, target, request)
        except MissingItem as exc:
            return MarkerResult("yamtrack", "ignored", str(exc), item)
        except YamtrackError as exc:
            return MarkerResult("yamtrack", "failed", str(exc), item)
        except (httpx.HTTPError, ValueError):
            return MarkerResult("yamtrack", "failed", "Yamtrack 请求失败，请检查实例连接", item)
        return MarkerResult("yamtrack", "success", message, item)

    async def mark_title(self, client, target, request):
        fields = await tracking_form(client, target)
        exists = bool(fields["instance_id"])
        if not exists and request.status not in STATES:
            raise MissingItem("作品尚未标记，单独评分会隐式创建观看状态，已忽略")
        desired = STATES.get(request.status)
        current = fields["status"]
        if exists and current not in {*STATES.values(), "Paused"}:
            raise YamtrackError("无法识别 Yamtrack 当前状态")
        changes = {}
        resume = (
            request.source_event == "status.changed"
            and current in {"Paused", "Dropped"}
            and desired == "In progress"
        )
        can_change = not exists or desired in {"Completed", "Dropped"} or current == "Planning" or resume
        if desired and can_change and (not exists or desired != current):
            changes["status"] = desired
        if request.rating is not None:
            score = Decimal(str(request.rating))
            value = None
            if score > 0:
                value = max(Decimal("0.1"), score.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
            if score_value(fields["score"]) != value:
                changes["score"] = str(value) if value is not None else ""
        if not changes:
            return "已核对，保留现有标注"
        submitted = {**fields, **changes}
        if target["media_type"] == "movie" and request.source_event == "playback.completed" and (
            changes.get("status") == "Completed" and not fields.get("end_date")
        ):
            submitted["end_date"] = request.occurred_at.isoformat()
        await submit(client, "media_save", submitted)
        try:
            saved = await tracking_form(client, target)
        except MissingItem:
            raise YamtrackError("写入后无法回读标注") from None
        if not saved["instance_id"] or (exists and fields["instance_id"] != saved["instance_id"]):
            raise YamtrackError("未能回读同一条 Yamtrack 标注")
        if saved["status"] != submitted["status"] or score_value(saved["score"]) != score_value(submitted["score"]):
            raise YamtrackError("Yamtrack 回读的状态或评分与本次标注不一致")
        return "已确认 Yamtrack 状态和评分"


plugin = YamtrackPlugin()
