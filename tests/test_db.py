from types import SimpleNamespace

from mediasync import db


def test_delivery_history_keeps_only_latest_100(tmp_path, monkeypatch):
    monkeypatch.setattr(
        db, "settings", SimpleNamespace(database_path=str(tmp_path / "mediasync.db"))
    )
    db.init_db()
    for index in range(105):
        db.begin_delivery({
            "event_key": f"event-{index}",
            "source": "plex",
            "event_type": "media.play",
            "media_title": f"Title {index}",
            "media_type": "movie",
            "media_ids": {"tmdb": index},
            "plex_user": "tester",
            "request_body": "{}",
        })

    rows = db.recent_deliveries(200)
    assert len(rows) == 100
    assert rows[0]["event_key"] == "event-104"
    assert rows[-1]["event_key"] == "event-5"
