import json

from fastapi.testclient import TestClient

from mediasync import webhook_app


def standard_payload():
    return {
        "schema_version": "1.0",
        "event_id": "wish-1",
        "source": "test-client",
        "event_type": "status.changed",
        "occurred_at": "2026-08-30T12:30:00+08:00",
        "user": "max",
        "media": {
            "type": "movie",
            "title": "Example",
            "external_ids": [{"provider": "tmdb", "value": "550"}],
        },
        "status": "wishlist",
    }


def test_standard_webhook_dispatches_normalized_event(monkeypatch):
    received = {}

    async def process(event, raw_text):
        received["event"] = event
        received["raw"] = json.loads(raw_text)
        return True, "ok"

    monkeypatch.setattr(webhook_app.db, "init_db", lambda: None)
    monkeypatch.setattr(webhook_app, "process", process)
    with TestClient(webhook_app.app) as client:
        response = client.post("/webhooks/standard", json=standard_payload())

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert received["event"].event_type == "status.changed"
    assert received["event"].requested_status == "wishlist"
    assert received["raw"] == standard_payload()


def test_standard_webhook_requires_json_content_type(monkeypatch):
    monkeypatch.setattr(webhook_app.db, "init_db", lambda: None)
    with TestClient(webhook_app.app) as client:
        response = client.post("/webhooks/standard", content="{}")

    assert response.status_code == 415


def test_plex_webhook_filtered_account_never_reaches_synccore(monkeypatch):
    called = False

    async def process(event, raw_text):
        nonlocal called
        called = True
        return True, "unexpected"

    monkeypatch.setattr(webhook_app.db, "init_db", lambda: None)
    monkeypatch.setattr(webhook_app, "process", process)
    monkeypatch.setattr(webhook_app, "values_for", lambda _: {"account_id": "42"})
    payload = {
        "event": "media.scrobble",
        "Account": {"id": 99, "title": "other"},
        "Metadata": {"type": "movie", "title": "Example"},
    }
    with TestClient(webhook_app.app) as client:
        response = client.post("/webhooks/plex", json=payload)

    assert response.status_code == 200
    assert response.json()["ignored"] is True
    assert not called


def test_plex_webhook_allowed_account_reaches_synccore(monkeypatch):
    received = {}

    async def process(event, raw_text):
        received["event"] = event
        return True, "ok"

    monkeypatch.setattr(webhook_app.db, "init_db", lambda: None)
    monkeypatch.setattr(webhook_app, "process", process)
    monkeypatch.setattr(webhook_app, "values_for", lambda _: {"account_id": "42"})
    payload = {
        "event": "media.scrobble",
        "Account": {"id": 42, "title": "max"},
        "Metadata": {
            "type": "movie",
            "title": "Example",
            "ratingKey": "7",
            "Guid": [{"id": "tmdb://550"}],
        },
    }
    with TestClient(webhook_app.app) as client:
        response = client.post("/webhooks/plex", json=payload)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert received["event"].source == "plex"
