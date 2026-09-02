from __future__ import annotations

import asyncio
import os

import uvicorn

from mediasync.synccore.id_database import update_id_database


async def serve() -> None:
    await update_id_database()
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
