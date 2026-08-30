import json

import pytest

from mediasync.inbound.standard import StandardPayloadError, parse


def payload(**overrides):
    value = {
        "schema_version": "1.0",
        "event_id": "library-event-42",
        "source": "custom.media-server",
        "event_type": "playback.completed",
        "occurred_at": "2026-08-30T12:30:00+08:00",
        "user": "max",
        "media": {
            "type": "episode",
            "title": "Example Show",
            "display_title": "Example Show S01E02",
            "season_number": 1,
            "episode_number": 2,
            "external_ids": [
                {"provider": "tmdb", "value": "12345"},
                {"provider": "tvdb", "value": "67890"},
            ],
        },
    }
    value.update(overrides)
    return value


def test_parse_standard_playback_event():
    event = parse(json.dumps(payload()))

    assert event.source == "custom.media-server"
    assert event.event_type == "playback.completed"
    assert event.media_type == "episode"
    assert event.display_title == "Example Show S01E02"
    assert event.season_number == 1
    assert event.episode_number == 2
    assert event.occurred_at.utcoffset() is not None
    assert event.idempotency_key.startswith("standard:")


@pytest.mark.parametrize("status", ["wishlist", "progress", "complete", "dropped"])
def test_parse_standard_statuses_not_available_from_plex(status):
    value = payload(
        event_type="status.changed",
        status=status,
        media={
            "type": "show",
            "title": "Example Show",
            "external_ids": [{"provider": "tmdb", "value": "12345"}],
        },
    )

    event = parse(json.dumps(value))

    assert event.requested_status == status


def test_parse_standard_rating_requires_canonical_scale():
    value = payload(event_type="rating.changed", rating=11)
    with pytest.raises(StandardPayloadError, match="0 到 10"):
        parse(json.dumps(value))


def test_standard_idempotency_depends_on_source_and_event_id():
    first = parse(json.dumps(payload()))
    repeated = parse(json.dumps(payload(media={**payload()["media"], "title": "Changed"})))
    other_source = parse(json.dumps(payload(source="another-server")))

    assert first.idempotency_key == repeated.idempotency_key
    assert first.idempotency_key != other_source.idempotency_key


def test_naive_occurred_at_is_rejected():
    with pytest.raises(StandardPayloadError, match="包含时区"):
        parse(json.dumps(payload(occurred_at="2026-08-30T12:30:00")))
