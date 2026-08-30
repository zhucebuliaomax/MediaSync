from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from mediasync import db
from mediasync.config import settings
from mediasync.inbound.plex import PlexPayloadError
from mediasync.inbound.registry import get_adapter, values_for
from mediasync.inbound.standard import StandardPayloadError, parse as parse_standard
from mediasync.synccore.service import process
from mediasync.synccore.plugin_loader import initialize_plugins


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    initialize_plugins()
    yield


app = FastAPI(title="MediaSync Webhook", docs_url=None, redoc_url=None, lifespan=lifespan)

MAX_WEBHOOK_BYTES = 64 * 1024


def _authenticate(x_webhook_secret: str | None, secret: str | None) -> None:
    if settings.webhook_secret and not (
        x_webhook_secret == settings.webhook_secret or secret == settings.webhook_secret
    ):
        raise HTTPException(status_code=401, detail="webhook secret 不正确")


async def _body(request: Request) -> bytes:
    body = await request.body()
    if len(body) > MAX_WEBHOOK_BYTES:
        raise HTTPException(status_code=413, detail="webhook 请求内容过大")
    return body


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/plex")
async def plex_webhook(
    request: Request,
    x_webhook_secret: str | None = Header(default=None),
    secret: str | None = None,
) -> JSONResponse:
    _authenticate(x_webhook_secret, secret)

    content_type = request.headers.get("content-type", "")
    await _body(request)
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        raw_text = str(form.get("payload") or "")
    else:
        raw_text = (await request.body()).decode("utf-8", errors="replace")
    if not raw_text:
        raise HTTPException(status_code=400, detail="缺少 Plex payload")
    try:
        plex = get_adapter("plex")
        if plex is None:
            raise RuntimeError("Plex 事件源不存在")
        result = plex.receive(raw_text, values_for(plex))
    except PlexPayloadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result.event is None:
        return JSONResponse(
            status_code=200,
            content={"ok": True, "ignored": True, "message": result.message},
        )

    success, message = await process(result.event, raw_text)
    return JSONResponse(
        status_code=200 if success else 422,
        content={
            "ok": success,
            "message": message,
            "event_key": result.event.idempotency_key,
        },
    )


@app.post("/webhooks/standard")
async def standard_webhook(
    request: Request,
    x_webhook_secret: str | None = Header(default=None),
    secret: str | None = None,
) -> JSONResponse:
    _authenticate(x_webhook_secret, secret)
    if "application/json" not in request.headers.get("content-type", "").lower():
        raise HTTPException(status_code=415, detail="标准 webhook 必须使用 application/json")
    raw_text = (await _body(request)).decode("utf-8", errors="replace")
    if not raw_text:
        raise HTTPException(status_code=400, detail="缺少标准 webhook 请求内容")
    try:
        event = parse_standard(raw_text)
    except StandardPayloadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    success, message = await process(event, raw_text)
    return JSONResponse(
        status_code=200 if success else 422,
        content={"ok": success, "message": message, "event_key": event.idempotency_key},
    )
