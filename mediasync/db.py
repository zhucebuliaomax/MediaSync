from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from contextlib import asynccontextmanager, closing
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
            """
        )
        existing_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(deliveries)")
        }
        if existing_columns and "source_user" not in existing_columns:
            conn.execute("DROP TABLE deliveries")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL UNIQUE,
                received_at TEXT NOT NULL,
                source TEXT NOT NULL,
                event_type TEXT NOT NULL,
                media_title TEXT NOT NULL,
                media_type TEXT NOT NULL,
                media_ids TEXT NOT NULL,
                source_user TEXT NOT NULL,
                request_body TEXT NOT NULL,
                status TEXT NOT NULL,
                result TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS event_receipts (
                event_key TEXT PRIMARY KEY,
                delivery_id INTEGER NOT NULL UNIQUE,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS delivery_targets (
                event_key TEXT NOT NULL,
                service TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (event_key, service)
            );
            """
        )
        conn.execute("BEGIN IMMEDIATE")
        _import_receipts(conn)
        _prune_deliveries(conn)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_setting(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def get_settings(keys: list[str] | tuple[str, ...]) -> dict[str, str]:
    """Fetch several settings with one connection/query.

    Dashboard rendering used to open a new SQLite connection for every plugin
    field, which becomes surprisingly expensive on network-mounted volumes.
    """
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})", keys
        ).fetchall()
    return {str(row["key"]): str(row["value"]) for row in rows}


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


def _import_receipts(conn: sqlite3.Connection) -> None:
    # Recover checkpoints that are still present in pre-ledger delivery logs.
    rows = conn.execute(
        """SELECT d.* FROM deliveries d LEFT JOIN event_receipts r USING(event_key)
           WHERE r.event_key IS NULL"""
    ).fetchall()
    for row in rows:
        conn.execute(
            "INSERT INTO event_receipts VALUES (?,?,?)",
            (row["event_key"], row["id"], row["status"]),
        )
        if row["status"] != "failed":
            continue
        try:
            log = json.loads(row["result"])
        except ValueError:
            continue
        if not isinstance(log, dict):
            continue
        for item in log.get("results") or log.get("plugins") or []:
            if not isinstance(item, dict) or not item.get("service"):
                continue
            if item.get("status") in ("success", "ignored", "failed"):
                conn.execute(
                    "INSERT OR IGNORE INTO delivery_targets VALUES (?,?,?)",
                    (row["event_key"], item["service"], item["status"]),
                )


@asynccontextmanager
async def delivery_lock(event_key: str):
    # Hold a SQLite writer lock outside the application database while calling
    # remote plugins. Process exit releases it. Stripes bound the file count.
    path = Path(settings.database_path)
    directory = path.parent / (path.name + ".locks")
    directory.mkdir(parents=True, exist_ok=True)
    stripe = hashlib.sha256(event_key.encode()).hexdigest()[:2]
    with closing(sqlite3.connect(directory / stripe, timeout=0)) as lock:
        while True:
            try:
                lock.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                await asyncio.sleep(0.05)
        yield


def begin_delivery(data: dict[str, Any]) -> tuple[int, bool]:
    key = data["event_key"]
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        receipt = conn.execute(
            "SELECT delivery_id, status FROM event_receipts WHERE event_key=?", (key,)
        ).fetchone()
        if receipt and receipt["status"] not in ("processing", "failed"):
            return receipt["delivery_id"], False
        row = conn.execute(
            """INSERT INTO deliveries(
                event_key,received_at,source,event_type,media_title,media_type,
                media_ids,source_user,request_body,status,result
            ) VALUES(?,?,?,?,?,?,?,?,?,'processing','')
            ON CONFLICT(event_key) DO UPDATE SET received_at=excluded.received_at,
                status='processing', result=''
            RETURNING id""",
            (key, now(), data["source"], data["event_type"], data["media_title"],
             data["media_type"], json.dumps(data["media_ids"]), data["source_user"],
             data["request_body"]),
        ).fetchone()
        delivery_id = int(row["id"])
        conn.execute(
            """INSERT INTO event_receipts VALUES (?,?,'processing')
               ON CONFLICT(event_key) DO UPDATE SET delivery_id=excluded.delivery_id,
                   status='processing'""", (key, delivery_id)
        )
        _prune_deliveries(conn)
        return delivery_id, True


def delivery_targets(event_key: str, candidates: list[str]) -> dict[str, str]:
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT service,status FROM delivery_targets WHERE event_key=?", (event_key,)
        ).fetchall()
        if rows:
            return {row["service"]: row["status"] for row in rows}
        conn.executemany(
            "INSERT INTO delivery_targets VALUES (?,?,'pending')",
            ((event_key, service) for service in candidates),
        )
        return dict.fromkeys(candidates, "pending")


def record_target(event_key: str, service: str, status: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE delivery_targets SET status=? WHERE event_key=? AND service=?",
            (status, event_key, service),
        )


def _prune_deliveries(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM deliveries WHERE id NOT IN "
        "(SELECT id FROM deliveries ORDER BY id DESC LIMIT ?)",
        (DELIVERY_RETENTION,),
    )


def finish_delivery(delivery_id: int, status: str, result: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE event_receipts SET status=? WHERE delivery_id=?", (status, delivery_id))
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
