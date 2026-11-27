from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import logging
import secrets
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from mediasync import db
from mediasync.errors import error_summary
from mediasync.config import settings
from mediasync.inbound.registry import (
    adapters as inbound_adapters,
    get_adapter,
    setting_key as inbound_setting_key,
    values_for as inbound_values_for,
)
from mediasync.synccore.plugin_loader import (
    context_for,
    discover,
    get_plugin,
    initialize_plugins,
    is_enabled,
    setting_key,
)
from mediasync.synccore.tmdb import TMDBClient


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    initialize_plugins()
    yield


app = FastAPI(title="MediaSync Admin", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    same_site="lax",
    https_only=False,
    max_age=86400,
)
app.mount("/static", StaticFiles(directory="mediasync/static"), name="static")
templates = Jinja2Templates(directory="mediasync/templates")


EVENT_STATUS_LABELS = {
    "processing": "处理中",
    "success": "成功",
    "logged": "已记录",
    "ignored": "忽略",
    "failed": "失败",
}
PLUGIN_STATUS_LABELS = {
    "success": "成功",
    "ignored": "忽略",
    "failed": "失败",
    None: "未生效",
}

IDENTITY_TIMEOUT_SECONDS = 4.0
_identity_cache: dict[str, tuple[str, Any]] = {}


def _pretty_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _parse_json(value: Any) -> Any:
    parsed = value
    for _ in range(2):
        if not isinstance(parsed, str):
            break
        try:
            parsed = json.loads(parsed)
        except (TypeError, ValueError):
            break
    return parsed


def _delivery_view(delivery: Any, plugins: list[Any]) -> dict[str, Any]:
    view = dict(delivery)
    result_data = _parse_json(delivery["result"])
    entries: list[dict[str, Any]] = []
    if isinstance(result_data, dict):
        raw_entries = result_data.get("plugins") or result_data.get("results") or []
        if isinstance(raw_entries, list):
            for raw in raw_entries:
                if not isinstance(raw, dict) or not raw.get("service"):
                    continue
                status = raw.get("status")
                if status not in PLUGIN_STATUS_LABELS:
                    legacy_success = raw.get("success")
                    status = (
                        "success" if legacy_success is True
                        else "failed" if legacy_success is False
                        else None
                    )
                entries.append(
                    {
                        "service": str(raw["service"]),
                        "name": str(raw.get("name") or raw["service"]),
                        "status": status,
                        "status_label": PLUGIN_STATUS_LABELS[status],
                        "content": _pretty_content(
                            raw.get("content", raw.get("message", ""))
                        ),
                    }
                )

    by_service = {entry["service"]: entry for entry in entries}
    ordered: list[dict[str, Any]] = []
    known: set[str] = set()
    for plugin in plugins:
        manifest = plugin.manifest
        known.add(manifest.plugin_id)
        entry = by_service.get(manifest.plugin_id)
        if entry is None:
            entry = {
                "service": manifest.plugin_id,
                "name": manifest.name,
                "status": None,
                "status_label": PLUGIN_STATUS_LABELS[None],
                "content": "本次事件未分发到该插件",
            }
        else:
            entry["name"] = manifest.name
        ordered.append(entry)
    ordered.extend(entry for entry in entries if entry["service"] not in known)
    view["plugins"] = ordered
    view["event_status_label"] = EVENT_STATUS_LABELS.get(
        delivery["status"], str(delivery["status"])
    )
    if isinstance(result_data, dict):
        view["event_content"] = str(result_data.get("message") or "")
    else:
        view["event_content"] = str(delivery["result"] or "")
    return view


def _delivery_views(deliveries: list[Any], plugins: list[Any]) -> list[dict[str, Any]]:
    return [_delivery_view(delivery, plugins) for delivery in deliveries]


def _formatted_request_body(raw: str) -> str:
    return json.dumps(_parse_json(raw), ensure_ascii=False, indent=2, default=str)


def authenticated(request: Request) -> bool:
    return bool(request.session.get("authenticated"))


def require_auth(request: Request) -> None:
    if not authenticated(request):
        raise HTTPException(status_code=401, detail="请先登录管理后台")


def csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        request.session["csrf"] = token
    return str(token)


def check_csrf(request: Request, supplied: str) -> None:
    expected = str(request.session.get("csrf") or "")
    if not expected or not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=403, detail="CSRF 校验失败")


def redirect(path: str) -> RedirectResponse:
    return RedirectResponse(path, status_code=303)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if authenticated(request):
        return redirect("/")
    return templates.TemplateResponse(
        request, "login.html", {"csrf": csrf_token(request), "error": None}
    )


@app.post("/login", response_class=HTMLResponse)
async def login(request: Request, password: str = Form(...), csrf: str = Form(...)):
    check_csrf(request, csrf)
    valid = bool(settings.admin_password) and hmac.compare_digest(password, settings.admin_password)
    if not valid:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"csrf": csrf_token(request), "error": "密码错误；请确认 ADMIN_PASSWORD 已设置。"},
            status_code=401,
        )
    request.session["authenticated"] = True
    return redirect("/")


@app.post("/logout")
async def logout(request: Request, csrf: str = Form(...)):
    require_auth(request)
    check_csrf(request, csrf)
    request.session.clear()
    return redirect("/login")


def _identity_signature(plugin: Any, context: Any) -> str:
    source = "\0".join(context.get(key) for key in plugin.manifest.credential_keys)
    return hashlib.sha256(source.encode()).hexdigest()


def _cached_identity(plugin: Any, context: Any) -> Any:
    cached = _identity_cache.get(plugin.manifest.plugin_id)
    signature = _identity_signature(plugin, context)
    if cached and cached[0] == signature:
        return cached[1]
    return None


def _remember_identity(plugin: Any, context: Any, identity: Any) -> None:
    _identity_cache[plugin.manifest.plugin_id] = (
        _identity_signature(plugin, context), identity
    )


async def _check_plugin_identity(plugin: Any, context: Any) -> Any:
    identity_method = getattr(plugin, "identity", None)
    if not callable(identity_method):
        return None
    try:
        identity = await asyncio.wait_for(
            identity_method(context), timeout=IDENTITY_TIMEOUT_SECONDS
        )
        if isinstance(identity, dict) and identity.get("invalid"):
            identity = {"username": error_summary(identity.get("username"), "账号验证失败，请检查凭据或连接"), "invalid": True}
    except TimeoutError:
        identity = {"username": "账号检查超时，可稍后重试", "invalid": True}
    except Exception as exc:
        identity = {"username": error_summary(exc, "插件检查失败"), "invalid": True}
    _remember_identity(plugin, context, identity)
    return identity


async def plugin_view(plugin: Any) -> dict[str, Any]:
    context = context_for(plugin)
    identity_method = getattr(plugin, "identity", None)
    identity = _cached_identity(plugin, context)
    auth_method = getattr(plugin, "auth_start", None)
    availability = getattr(plugin, "auth_available", None)
    auth_available = callable(auth_method) and (
        not callable(availability) or bool(availability(context))
    )
    required_settings = [field for field in plugin.manifest.settings if field.required]
    settings_configured = bool(required_settings) and all(
        context.get(field.key) for field in required_settings
    )
    return {
        "manifest": plugin.manifest,
        "enabled": is_enabled(plugin.manifest.plugin_id),
        "identity": identity,
        "identity_check_available": callable(identity_method),
        "auth_available": auth_available,
        "configured": any(context.get(key) for key in plugin.manifest.credential_keys),
        "settings_configured": settings_configured,
        "values": context.values,
    }


def inbound_adapter_view(adapter: Any) -> dict[str, Any]:
    values = inbound_values_for(adapter)
    required_settings = [field for field in adapter.manifest.settings if field.required]
    return {
        "manifest": adapter.manifest,
        "settings_configured": bool(required_settings) and all(
            values.get(field.key) for field in required_settings
        ),
        "values": values,
    }


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    if not authenticated(request):
        return redirect("/login")
    plugins, plugin_problems = discover()
    plugin_views = [await plugin_view(plugin) for plugin in plugins]
    adapter_views = [inbound_adapter_view(adapter) for adapter in inbound_adapters()]
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "csrf": csrf_token(request),
            "tmdb_api_configured": bool(db.get_setting("tmdb_api_token")),
            "plugins": plugin_views,
            "inbound_adapters": adapter_views,
            "plugin_problems": plugin_problems,
            "deliveries": _delivery_views(db.recent_deliveries(5), plugins),
            "log_source": "dashboard",
            "notice": request.query_params.get("notice"),
            "error": request.query_params.get("error"),
            "edit": request.query_params.get("edit"),
            "edit_adapter": request.query_params.get("edit_adapter"),
        },
    )


@app.post("/settings/tmdb/api-token")
async def save_tmdb_api_token(
    request: Request, token: str = Form(...), csrf: str = Form(...)
):
    require_auth(request)
    check_csrf(request, csrf)
    token = token.strip()
    try:
        await TMDBClient(token).validate()
    except Exception:
        return redirect(f"/?{urlencode({'error': 'TMDB API 读访问令牌验证失败', 'edit': 'tmdb_api'})}")
    if db.get_setting("tmdb_api_token") != token:
        db.delete_setting(setting_key("tmdb", "session_id"))
        db.delete_setting(setting_key("tmdb", "account_id"))
        db.delete_setting(setting_key("tmdb", "username"))
    db.set_setting("tmdb_api_token", token)
    _identity_cache.clear()
    return redirect("/?notice=TMDB+API+token+已验证并保存")


@app.get("/logs/{delivery_id}", response_class=HTMLResponse)
async def log_detail(request: Request, delivery_id: int):
    require_auth(request)
    delivery = db.delivery_by_id(delivery_id)
    if not delivery:
        raise HTTPException(status_code=404, detail="日志不存在")
    plugins, _ = discover()
    delivery_view = _delivery_view(delivery, plugins)
    request_body = _formatted_request_body(delivery["request_body"])
    return templates.TemplateResponse(request, "log_detail.html", {
        "delivery": delivery_view,
        "request_body": request_body,
        "csrf": csrf_token(request),
        "log_source": request.query_params.get("from"),
    })


@app.post("/inbound-adapters/{adapter_id}/settings")
async def save_inbound_adapter_settings(
    request: Request, adapter_id: str, csrf: str = Form(...)
):
    require_auth(request)
    check_csrf(request, csrf)
    adapter = get_adapter(adapter_id)
    if adapter is None:
        raise HTTPException(status_code=404, detail="事件源不存在")
    current = inbound_values_for(adapter)
    form = await request.form()
    updates: dict[str, str] = {}
    for field in adapter.manifest.settings:
        value = str(form.get(field.key) or "").strip()
        if field.secret and not value:
            value = current.get(field.key, "")
        if field.required and not value:
            return redirect(
                f"/?{urlencode({'error': f'{field.label}不能为空', 'edit_adapter': adapter_id})}"
            )
        updates[field.key] = value
    try:
        validator = getattr(adapter, "validate_settings", None)
        if callable(validator):
            validated = validator(updates)
            if inspect.isawaitable(validated):
                await validated
    except Exception as exc:
        logger.exception("事件源 %s 配置失败", adapter_id)
        message = str(exc) or f"{adapter.manifest.name} 配置失败"
        return redirect(
            f"/?{urlencode({'error': message, 'edit_adapter': adapter_id})}"
        )
    for key, value in updates.items():
        if value:
            db.set_setting(inbound_setting_key(adapter_id, key), value)
        else:
            db.delete_setting(inbound_setting_key(adapter_id, key))
    return redirect(f"/?notice={adapter.manifest.name}+设置已保存")


@app.get("/logs", response_class=HTMLResponse)
async def logs(request: Request):
    require_auth(request)
    plugins, _ = discover()
    return templates.TemplateResponse(request, "logs.html", {
        "deliveries": _delivery_views(db.recent_deliveries(100), plugins),
        "csrf": csrf_token(request),
        "log_source": "logs",
    })


@app.post("/plugins/{plugin_id}/settings")
async def save_plugin_settings(
    request: Request, plugin_id: str, csrf: str = Form(...)
):
    require_auth(request)
    check_csrf(request, csrf)
    plugin = get_plugin(plugin_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    current = context_for(plugin)
    connection_validated = False
    form = await request.form()
    updates: dict[str, str] = {}
    for field in plugin.manifest.settings:
        value = str(form.get(field.key) or "").strip()
        if field.secret and not value:
            bound_keys = getattr(field, "bound_to", ())
            if any(str(form.get(key) or "").strip() != current.get(key) for key in bound_keys):
                message = f"更改连接信息时请重新填写{field.label}"
                return redirect(f"/?{urlencode({'error': message, 'edit': plugin_id})}")
            value = current.get(field.key)
        if field.required and not value:
            return redirect(f"/?notice={plugin.manifest.name}+缺少必填配置")
        updates[field.key] = value
    try:
        validator = getattr(plugin, "validate_settings", None)
        if callable(validator):
            await validator(updates, context_for(plugin, updates))
            connection_validated = True
        configurator = getattr(plugin, "configure_settings", None)
        if callable(configurator):
            await configurator(updates, context_for(plugin, updates))
    except Exception as exc:
        message = error_summary(exc, f"{plugin.manifest.name} 配置失败，请检查凭据或连接")
        logger.warning("插件 %s: %s", plugin_id, message)
        return redirect(f"/?{urlencode({'error': message, 'edit': plugin_id})}")
    for key, value in updates.items():
        field = next(item for item in plugin.manifest.settings if item.key == key)
        if not field.persist:
            continue
        if value:
            db.set_setting(setting_key(plugin_id, key), value)
        else:
            db.delete_setting(setting_key(plugin_id, key))
    saved_context = context_for(plugin)
    if connection_validated and callable(getattr(plugin, "identity", None)):
        _remember_identity(
            plugin,
            saved_context,
            {"display_name": f"{plugin.manifest.name} 连接正常"},
        )
    else:
        _identity_cache.pop(plugin_id, None)
    return redirect(f"/?notice={plugin.manifest.name}+配置已验证并保存")


@app.post("/plugins/{plugin_id}/enabled")
async def set_plugin_enabled(
    request: Request,
    plugin_id: str,
    csrf: str = Form(...),
    enabled: str | None = Form(None),
):
    require_auth(request)
    check_csrf(request, csrf)
    plugin = get_plugin(plugin_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    active = enabled == "1"
    db.set_setting(setting_key(plugin_id, "enabled"), "1" if active else "0")
    state = "已启用" if active else "已断开"
    if request.headers.get("x-mediasync-request") == "json":
        return JSONResponse({"ok": True, "enabled": active, "message": f"{plugin.manifest.name} {state}"})
    return redirect(f"/?notice={plugin.manifest.name}+{state}")


@app.post("/plugins/{plugin_id}/check")
async def check_plugin_connection(
    request: Request, plugin_id: str, csrf: str = Form(...)
):
    require_auth(request)
    check_csrf(request, csrf)
    plugin = get_plugin(plugin_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    context = context_for(plugin)
    if not callable(getattr(plugin, "identity", None)):
        return JSONResponse({"ok": False, "message": "该插件不支持连接检查"}, status_code=400)
    identity = await _check_plugin_identity(plugin, context)
    if identity is None:
        return JSONResponse({"ok": False, "message": "请先配置或登录插件账号"}, status_code=400)
    invalid = bool(identity.get("invalid")) if isinstance(identity, dict) else False
    if isinstance(identity, dict):
        label = str(
            identity.get("display_name")
            or identity.get("username")
            or identity.get("name")
            or identity.get("handle")
            or plugin.manifest.name
        )
    else:
        label = plugin.manifest.name
    return JSONResponse(
        {
            "ok": not invalid,
            "invalid": invalid,
            "label": label,
            "message": label if invalid else f"{plugin.manifest.name} 连接正常",
        },
        status_code=422 if invalid else 200,
    )


@app.post("/plugins/{plugin_id}/disconnect")
async def disconnect_plugin(
    request: Request, plugin_id: str, csrf: str = Form(...)
):
    require_auth(request)
    check_csrf(request, csrf)
    plugin = get_plugin(plugin_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    for key in plugin.manifest.credential_keys:
        db.delete_setting(setting_key(plugin_id, key))
    _identity_cache.pop(plugin_id, None)
    db.set_setting(setting_key(plugin_id, "enabled"), "0")
    return redirect(f"/?notice=已断开+{plugin.manifest.name}+账号连接")


@app.get("/oauth/plugins/{plugin_id}/start")
async def plugin_oauth_start(request: Request, plugin_id: str):
    require_auth(request)
    plugin = get_plugin(plugin_id)
    if plugin is None or not callable(getattr(plugin, "auth_start", None)):
        raise HTTPException(status_code=404, detail="插件不支持 OAuth")
    state = secrets.token_urlsafe(24)
    callback_url = oauth_callback_url(request, plugin_id)
    try:
        target, state_data = await plugin.auth_start(
            context_for(plugin), callback_url, state
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=error_summary(exc, "无法开始插件授权")) from None
    request.session[f"plugin_oauth_{plugin_id}"] = {
        "state": state,
        "data": state_data,
    }
    return RedirectResponse(target)


@app.get("/oauth/plugins/{plugin_id}/callback")
async def plugin_oauth_callback(request: Request, plugin_id: str):
    require_auth(request)
    plugin = get_plugin(plugin_id)
    if plugin is None or not callable(getattr(plugin, "auth_callback", None)):
        raise HTTPException(status_code=404, detail="插件不支持 OAuth")
    saved = request.session.pop(f"plugin_oauth_{plugin_id}", {})
    expected = str(saved.get("state") or "")
    supplied = str(request.query_params.get("state") or "")
    uses_state = bool(getattr(plugin, "oauth_uses_state", True))
    invalid_state = not expected or (
        uses_state
        and (not supplied or not hmac.compare_digest(expected, supplied))
    )
    if invalid_state:
        raise HTTPException(status_code=400, detail="OAuth state 不匹配")
    callback_url = oauth_callback_url(request, plugin_id)
    try:
        values = await plugin.auth_callback(
            context_for(plugin),
            callback_url,
            dict(request.query_params),
            dict(saved.get("data") or {}),
        )
    except Exception:
        return redirect(f"/?notice={plugin.manifest.name}+登录失败或未授权")
    for key, value in values.items():
        if key not in plugin.manifest.credential_keys:
            continue
        db.set_setting(setting_key(plugin_id, key), str(value))
    identity = await _check_plugin_identity(plugin, context_for(plugin))
    invalid = isinstance(identity, dict) and bool(identity.get("invalid"))
    notice = f"{plugin.manifest.name} 登录成功"
    if invalid:
        notice += "，但连接检查失败"
    return redirect(f"/?{urlencode({'notice': notice})}")


def oauth_callback_url(request: Request, plugin_id: str) -> str:
    if settings.admin_public_url:
        return f"{settings.admin_public_url}/oauth/plugins/{plugin_id}/callback"
    return str(request.url_for("plugin_oauth_callback", plugin_id=plugin_id))
