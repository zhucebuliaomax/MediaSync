import json

from mediasync.inbound.plex import parse


def test_parse_scrobble_extracts_ids():
    payload = {
        "event": "media.scrobble",
        "Account": {"title": "max"},
        "Metadata": {
            "type": "movie",
            "title": "Example",
            "ratingKey": "42",
            "Guid": [{"id": "imdb://tt1234567"}, {"id": "tmdb://987"}],
        },
    }
    event = parse(json.dumps(payload))
    assert event.event_type == "media.scrobble"
    assert [(item.provider, item.value) for item in event.external_ids] == [
        ("imdb", "tt1234567"),
        ("tmdb", "987"),
    ]


def test_parse_rating_and_episode_position():
    payload = {
        "event": "media.rate",
        "Metadata": {
            "type": "episode",
            "grandparentTitle": "末日地堡",
            "parentTitle": "第一季",
            "title": "第二集",
            "ratingKey": "7",
            "parentIndex": 2,
            "index": 8,
            "userRating": 9,
            "Guid": [
                {"id": "imdb://tt7654321"},
                {"id": "tvdb://12345"},
            ],
        },
    }
    event = parse(json.dumps(payload))
    assert event.rating == 9
    assert event.season_number == 2
    assert event.episode_number == 8
    assert event.display_title == "末日地堡第一季第二集"
    assert [(item.provider, item.value) for item in event.external_ids] == [
        ("imdb", "tt7654321"),
        ("tvdb", "12345"),
    ]


def test_parse_season_rating_uses_show_title_and_season_index():
    payload = {
        "event": "media.rate",
        "Metadata": {
            "type": "season",
            "title": "Season 1",
            "parentTitle": "Silo",
            "ratingKey": "8",
            "index": 1,
            "userRating": 8,
            "Guid": [{"id": "tmdb://196076"}, {"id": "tvdb://1928276"}],
        },
    }

    event = parse(json.dumps(payload))

    assert event.title == "Silo"
    assert event.display_title == "SiloSeason 1"
    assert event.season_number == 1
    assert event.episode_number is None
    assert [(item.provider, item.value) for item in event.external_ids] == [
        ("tmdb", "196076"),
        ("tvdb", "1928276"),
    ]
