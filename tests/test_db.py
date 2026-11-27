from types import SimpleNamespace

from mediasync import db


def test_unreleased_plex_log_schema_is_replaced(tmp_path, monkeypatch):
    database_path = tmp_path / "mediasync.db"
    monkeypatch.setattr(db, "settings", SimpleNamespace(database_path=str(database_path)))
    with db.connect() as conn:
        conn.execute("CREATE TABLE deliveries (id INTEGER, plex_user TEXT)")
        conn.execute("INSERT INTO deliveries VALUES (1, 'old-user')")

    db.init_db()

    with db.connect() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(deliveries)")}
        count = conn.execute("SELECT COUNT(*) AS count FROM deliveries").fetchone()["count"]
    assert "source_user" in columns
    assert "plex_user" not in columns
    assert count == 0


def test_delivery_history_keeps_only_latest_100(tmp_path, monkeypatch):
    monkeypatch.setattr(
        db, "settings", SimpleNamespace(database_path=str(tmp_path / "mediasync.db"))
    )
    db.init_db()
    for index in range(105):
        db.begin_delivery({
            "event_key": f"event-{index}",
            "source": "plex",
            "event_type": "unsupported",
            "media_title": f"Title {index}",
            "media_type": "movie",
            "media_ids": {"tmdb": index},
            "source_user": "tester",
            "request_body": "{}",
        })

    rows = db.recent_deliveries(200)
    assert len(rows) == 100
    assert rows[0]["event_key"] == "event-104"
    assert rows[-1]["event_key"] == "event-5"


def test_legacy_receipts_survive_migration_pruning_and_restart(tmp_path, monkeypatch):
    import json

    monkeypatch.setattr(db, "settings", SimpleNamespace(database_path=str(tmp_path / "old.db")))
    db.init_db()
    event = {"event_key": "old-success", "source": "standard", "event_type": "rating.changed",
             "media_title": "Test", "media_type": "movie", "media_ids": [],
             "source_user": "user", "request_body": "{}"}
    completed, _ = db.begin_delivery(event)
    db.finish_delivery(completed, "success", "{}")
    failed_event = dict(event, event_key="old-failed")
    failed, _ = db.begin_delivery(failed_event)
    db.finish_delivery(failed, "failed", json.dumps({"results": [
        {"service": "one", "status": "success"}, {"service": "two", "status": "failed"}
    ]}))
    with db.connect() as conn:
        conn.execute("DROP TABLE delivery_targets")
        conn.execute("DROP TABLE event_receipts")
    db.init_db()
    monkeypatch.setattr(db, "DELIVERY_RETENTION", 1)
    db.begin_delivery(dict(event, event_key="recent"))
    assert db.delivery_by_id(failed) is None
    db.init_db()
    assert db.begin_delivery(event) == (completed, False)
    new_log, retry = db.begin_delivery(failed_event)
    assert retry and new_log != failed
    assert db.delivery_targets("old-failed", ["extra"]) == {"one": "success", "two": "failed"}
