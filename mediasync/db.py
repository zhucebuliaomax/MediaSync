from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mediasync.config import settings


DELIVERY_RETENTION = 100


def connect() -> sqlite3.Connection:
    path = Path(settings.database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL UNIQUE,
                received_at TEXT NOT NULL,
                source TEXT NOT NULL,
                event_type TEXT NOT NULL,
                media_title TEXT NOT NULL,
                media_type TEXT NOT NULL,
                media_ids TEXT NOT NULL,
                plex_user TEXT NOT NULL,
                request_body TEXT NOT NULL,
                status TEXT NOT NULL,
                result TEXT NOT NULL
            );
            """
        )
        _prune_deliveries(conn)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_setting(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, now()),
        )


def delete_setting(key: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM settings WHERE key = ?", (key,))


def begin_delivery(data: dict[str, Any]) -> tuple[int, bool]:
    with connect() as conn:
        try:
            cursor = conn.execute(
                """INSERT INTO deliveries(
                    event_key,received_at,source,event_type,media_title,media_type,
                    media_ids,plex_user,request_body,status,result
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    data["event_key"], now(), data["source"], data["event_type"],
                    data["media_title"], data["media_type"], json.dumps(data["media_ids"]),
                    data["plex_user"], data["request_body"], "processing", "",
                ),
            )
            _prune_deliveries(conn)
            return int(cursor.lastrowid), True
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM deliveries WHERE event_key = ?", (data["event_key"],)
            ).fetchone()
            return int(row["id"]), False


def _prune_deliveries(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM deliveries WHERE id NOT IN "
        "(SELECT id FROM deliveries ORDER BY id DESC LIMIT ?)",
        (DELIVERY_RETENTION,),
    )


def finish_delivery(delivery_id: int, status: str, result: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE deliveries SET status = ?, result = ? WHERE id = ?",
            (status, result[:4000], delivery_id),
        )


def recent_deliveries(limit: int) -> list[sqlite3.Row]:
    with connect() as conn:
        return list(
            conn.execute("SELECT * FROM deliveries ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        )


def delivery_by_id(delivery_id: int) -> sqlite3.Row | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
