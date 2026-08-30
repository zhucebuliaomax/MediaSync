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
