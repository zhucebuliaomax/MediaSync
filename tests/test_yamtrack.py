from dataclasses import replace
from datetime import datetime, timezone
from html import escape
from urllib.parse import parse_qs

import httpx
import pytest

from mediasync.models import AnnotationRequest, StandardMedia
from mediasync.synccore.plugin_api import PluginContext
from plugins.yamtrack.plugin import YamtrackPlugin


CONTEXT = PluginContext("yamtrack", {
    "base_url": "https://yam.test/tracker", "username": "alice", "password": "test-secret",
}, {})
MOVIE = AnnotationRequest("1.0", "k", "standard", "status.changed", "u",
                          datetime.now(timezone.utc), StandardMedia("movie", 42, "Film"), "complete")


def inputs(values):
    return "".join(f'<input name="{key}" value="{escape(value)}">' for key, value in values.items())


def title_html(values):
    values = values.copy()
    notes, status = values.pop("notes"), values.pop("status")
    return (f'<form hx-post="/tracker/media_save?next=/">{inputs(values)}'
            f'<select name="status"><option value="Planning"></option>'
            f'<option selected value="{status}"></option></select>'
            f'<textarea name="notes">\n{escape(notes)}</textarea></form>')


def connect(monkeypatch, handler):
    factory = httpx.AsyncClient

    def dispatch(request):
        if request.url.path == "/tracker/settings/account":
            return httpx.Response(200, text='<input name="username" value="alice">')
        return handler(request)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(dispatch), **kw))
    return YamtrackPlugin()


@pytest.mark.asyncio
async def test_title_preserves_notes_dates_and_status_when_rating_changes(monkeypatch):
    state = dict(media_type="movie", source="tmdb", media_id="42", instance_id="15",
                 score="", status="Completed", notes="\nA & B", start_date="2026-02-21",
                 csrfmiddlewaretoken="test-csrf")
    writes = []

    def handler(request):
        if request.method == "GET":
            assert request.url.path == "/tracker/track_modal/tmdb/movie/42"
            return httpx.Response(200, text=title_html(state))
        assert request.url.path == "/tracker/media_save"
        fields = {k: v[0] for k, v in parse_qs(request.content.decode(), keep_blank_values=True).items()}
        assert fields["notes"] == "\nA & B" and fields["start_date"] == "2026-02-21"
        assert fields["status"] == "Completed" and fields["csrfmiddlewaretoken"] == "test-csrf"
        state.update(fields)
        writes.append(fields["score"])
        return httpx.Response(204)

    p = connect(monkeypatch, handler)
    for rating in (8.55, 8.6, 0, 0):
        result = await p.mark(replace(MOVIE, status="progress", rating=rating), CONTEXT)
        assert result.status == "success"
    assert writes == ["8.6", ""]


@pytest.mark.asyncio
@pytest.mark.parametrize(("overrides", "status", "expected"), [
    ({"instance_id": ""}, None, "ignored"), ({"media_id": "24"}, "complete", "failed"),
    ({"source": "manual"}, "complete", "failed"), ({"status": "Paused"}, "wishlist", "success"),
])
async def test_title_no_unsafe_writes(monkeypatch, overrides, status, expected):
    state = dict(media_type="movie", source="tmdb", media_id="42", instance_id="9", score="",
                 status="Planning", notes="", csrfmiddlewaretoken="csrf")
    state.update(overrides)

    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, text=title_html(state))

    p = connect(monkeypatch, handler)
    result = await p.mark(replace(MOVIE, status=status, rating=9 if status is None else None), CONTEXT)
    assert result.status == expected


@pytest.mark.asyncio
async def test_explicit_resume_from_dropped(monkeypatch):
    state = dict(media_type="movie", source="tmdb", media_id="42", instance_id="15", score="",
                 status="Dropped", notes="", csrfmiddlewaretoken="csrf")

    def handler(request):
        if request.method == "POST":
            state["status"] = parse_qs(request.content.decode())["status"][0]
            return httpx.Response(204)
        return httpx.Response(200, text=title_html(state))

    p = connect(monkeypatch, handler)
    result = await p.mark(replace(MOVIE, status="progress"), CONTEXT)
    assert result.status == "success" and state["status"] == "In progress"


def episode_modal(number, watched):
    fields = dict(episode_number=str(number), season_number="2", source="tmdb", media_id="42",
                  end_date="", csrfmiddlewaretoken="csrf")
    previous = ('<form hx-post="/tracker/media_delete?next=/"><input name="instance_id" value="7"></form>'
                if watched else "<p>Not watched yet</p>")
    return f'<div x-show="trackOpen">{previous}<form hx-post="/tracker/episode_save?next=/">{inputs(fields)}</form></div>'


@pytest.mark.asyncio
async def test_episode_replay_after_lost_response_does_not_append(monkeypatch):
    marked = []

    def handler(request):
        if request.method == "GET":
            assert request.url.path == "/tracker/details/tmdb/tv/42/show/season/2"
            return httpx.Response(200, text=episode_modal(1, True) + episode_modal(2, bool(marked)))
        assert request.url.path == "/tracker/episode_save"
        fields = parse_qs(request.content.decode())
        assert fields["episode_number"] == ["2"] and fields["season_number"] == ["2"]
        assert fields["end_date"] == [MOVIE.occurred_at.isoformat()]
        marked.append(2)
        raise httpx.ReadTimeout("response lost")

    p = connect(monkeypatch, handler)
    req = replace(MOVIE, source_event="playback.completed", status="progress",
                  media=StandardMedia("show", 42, "Test", source_media_type="episode",
                                      season_number=2, episode_number=2))
    assert (await p.mark(req, CONTEXT)).status == "failed"
    assert (await p.mark(req, CONTEXT)).status == "success"
    assert marked == [2]
    for status in ("dropped", "progress", "wishlist", None):
        assert (await p.mark(replace(req, source_event="status.changed", status=status, rating=8), CONTEXT)).status == "ignored"


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "expected"), [(404, "ignored"), (429, "failed"), (503, "failed")])
async def test_lookup_errors_hide_server_content(monkeypatch, code, expected):
    p = connect(monkeypatch, lambda _: httpx.Response(code, text="test-secret"))
    result = await p.mark(MOVIE, CONTEXT)
    assert result.status == expected and "test-secret" not in repr(result)


@pytest.mark.asyncio
async def test_readback_detects_a_rejected_form(monkeypatch):
    state = dict(media_type="movie", source="tmdb", media_id="42", instance_id="15", score="",
                 status="Planning", notes="", csrfmiddlewaretoken="csrf")
    p = connect(monkeypatch, lambda r: httpx.Response(204) if r.method == "POST"
                else httpx.Response(200, text=title_html(state)))
    result = await p.mark(MOVIE, CONTEXT)
    assert result.status == "failed" and "回读" in result.content


@pytest.mark.asyncio
async def test_authentication_failure_does_not_follow_redirect_or_echo_credentials(monkeypatch):
    seen = []

    def handler(request):
        assert request.url.host == "yam.test"
        seen.append(request.method)
        if request.url.path.endswith("/settings/account"):
            return httpx.Response(302, headers={"Location": "/tracker/accounts/login/"})
        if request.method == "GET":
            return httpx.Response(200, text='<form><input name="password"><input name="csrfmiddlewaretoken" value="x"></form>')
        assert "password=test-secret" in request.content.decode()
        return httpx.Response(200, text="rejected test-secret")

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handler), **kw))
    result = await YamtrackPlugin().identity(CONTEXT)
    assert result["invalid"] and "test-secret" not in str(result)
    assert seen == ["GET", "GET", "POST"]
