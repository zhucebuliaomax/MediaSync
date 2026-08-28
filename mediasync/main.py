from __future__ import annotations

import asyncio
import os

import uvicorn


async def serve() -> None:
    webhook = uvicorn.Server(
        uvicorn.Config(
            "mediasync.webhook_app:app",
            host="0.0.0.0",
            port=int(os.getenv("WEBHOOK_PORT", "8080")),
            log_level="info",
        )
    )
    admin = uvicorn.Server(
        uvicorn.Config(
            "mediasync.admin_app:app",
            host="0.0.0.0",
            port=int(os.getenv("ADMIN_PORT", "8081")),
            log_level="info",
        )
    )
    await asyncio.gather(webhook.serve(), admin.serve())


if __name__ == "__main__":
    asyncio.run(serve())
