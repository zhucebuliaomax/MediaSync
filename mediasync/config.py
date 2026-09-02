from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_path: str = os.getenv("DATABASE_PATH", "/data/mediasync.db")
    id_database_path: str = os.getenv(
        "ID_DATABASE_PATH", "/data/mediasync_ids.sqlite3"
    )
    id_database_release_url: str = os.getenv(
        "ID_DATABASE_RELEASE_URL",
        "https://api.github.com/repos/zhucebuliaomax/MediaSyncIDData/releases/latest",
    )
    admin_password: str = os.getenv("ADMIN_PASSWORD", "")
    admin_public_url: str = os.getenv("ADMIN_PUBLIC_URL", "").rstrip("/")
    session_secret: str = os.getenv("SESSION_SECRET", "change-me-before-production")
    webhook_secret: str = os.getenv("WEBHOOK_SECRET", "")
    tmdb_api_base_url: str = "https://api.themoviedb.org"
    log_limit: int = int(os.getenv("LOG_LIMIT", "200"))
    plugin_dir: str = os.getenv("PLUGIN_DIR", "/plugins")


settings = Settings()
