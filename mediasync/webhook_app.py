from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from mediasync import db
from mediasync.config import settings
from mediasync.inbound.plex import PlexPayloadError, parse
from mediasync.synccore.service import process


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="MediaSync Webhook", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/plex")
async def plex_webhook(
    request: Request,
    x_webhook_secret: str | None = Header(default=None),
    secret: str | None = None,
) -> JSONResponse:
    if settings.webhook_secret and not (
        x_webhook_secret == settings.webhook_secret or secret == settings.webhook_secret
    ):
        raise HTTPException(status_code=401, detail="webhook secret 不正确")

    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        raw_text = str(form.get("payload") or "")
    else:
        raw_text = (await request.body()).decode("utf-8", errors="replace")
    if not raw_text:
        raise HTTPException(status_code=400, detail="缺少 Plex payload")
    try:
        event = parse(raw_text)
    except PlexPayloadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    success, message = await process(event, raw_text)
    return JSONResponse(
        status_code=200 if success else 422,
        content={"ok": success, "message": message, "event_key": event.idempotency_key},
    )
