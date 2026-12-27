"""Exercise production transport, validation and checkpointing without a network."""

from datetime import date, datetime
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

import watch_cheeks as w
from src import calendar_source as source
from test_calendar_grid import month_html
from test_watch_monitor import make_settings

PARENT = b'<iframe src="/tboard/tboard1.cgi"></iframe>'
URL = w.DEFAULT_TARGET_URL
DEC = date(2026, 12, 1)
JAN = date(2027, 1, 1)


class Response:
    def __init__(self, data, status=200):
        self.data = data
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def iter_content(self, chunk_size):
        yield from self.data


def test_window_rollover():
    assert source.month_starts(date(2026, 12, 31)) == [DEC, JAN]
    assert source.month_starts(JAN, 7) == [DEC, JAN]
    assert source.month_starts(JAN, 30) == [date(2026, 11, 1), DEC, JAN]
    with pytest.raises(ValueError):
        source.month_starts(JAN, 8)


def test_transport_stops_at_split_form_and_follows_only_calendar(monkeypatch):
    urls = []

    def chunks(year, month):
        yield month_html(year, month).encode() + b"<fo"
        yield b'rm action="unset">SYNTHETIC_PRIVATE'
        pytest.fail("read beyond the calendar")

    def get(url, **kwargs):
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        urls.append(url)
        if url == URL:
            return Response([PARENT])
        query = parse_qs(urlsplit(url).query)
        return Response(chunks(int(query["year"][0]), int(query["month"][0])))

    monkeypatch.setattr(requests, "get", get)
    html = source.fetch_grid(URL, date(2026, 12, 31), "test")
    assert urls == [
        URL,
        "http://cheeks.nagoya/tboard/tboard1.cgi?year=2026&month=12",
        "http://cheeks.nagoya/tboard/tboard1.cgi?year=2027&month=1",
    ]
    assert "SYNTHETIC_PRIVATE" not in html and html.count("<section>") == 2


@pytest.mark.parametrize(
    "parent,body",
    [
        (PARENT * 2, b""),
        (b'<iframe src="//example.invalid/tboard/tboard1.cgi"></iframe>', b""),
        (PARENT, month_html(2025, 12).encode() + b"<form>"),
        (PARENT, month_html().encode()),
        (PARENT, b"X" * (source.LIMIT + 1)),
        (PARENT, b"\xff<form>"),
        (PARENT, b"<form>"),
    ],
    # Keep the 256 KiB size-limit fixture and HTML out of verbose runner logs.
    ids=[
        "duplicate-frame",
        "foreign-frame",
        "wrong-month",
        "truncated",
        "over-limit",
        "encoding",
        "empty-grid",
    ],
)
def test_reject_mismatches(monkeypatch, parent, body):
    monkeypatch.setattr(source.time, "sleep", lambda seconds: None)
    responses = iter([Response([parent]), Response([body]), Response([body])])
    monkeypatch.setattr(requests, "get", lambda *a, **kw: next(responses))
    with pytest.raises(source.GridError):
        source.fetch_grid(URL, DEC, "test")


def test_http_error(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **kw: Response([], 503))
    with pytest.raises(requests.HTTPError):
        source.fetch_grid(URL, DEC, "test")


@pytest.fixture
def monitor_env(monkeypatch, tmp_path):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 27, 15, tzinfo=w.JST)

    monkeypatch.setattr(w, "datetime", Clock)
    monkeypatch.setattr(w, "MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr(w, "HISTORY_MASKED_PATH", tmp_path / "history_masked.json")
    monkeypatch.setattr(w, "append_step_summary", lambda *a, **kw: None)
    settings = make_settings(
        target_url=URL, allow_fetch_failure=True, warning_throttle_minutes=180
    )
    monkeypatch.setattr(w, "load_settings", lambda: settings)
    monkeypatch.setattr(w, "check_robots_allow", lambda s: True)
    sent = []
    monkeypatch.setattr(
        w, "notify_slack", lambda payload, *a, **kw: sent.append(payload["text"])
    )
    return settings, sent


def test_outage_recovery_and_duplicate_tick(monkeypatch, monitor_env, tmp_path):
    settings, sent = monitor_env
    good = month_html(posts={27: [("f", "♀SYNTHETIC_PRIVATE")]})
    attempts = iter([None, good, None, good, good, good])
    calls = []

    def fetch(*a, **kw):
        calls.append(1)
        page = next(attempts)
        if not page:
            raise source.GridError("invalid")
        return page

    monkeypatch.setattr(w, "fetch_grid", fetch)
    tick = "2026-12-27T14:00:00+09:00"
    w.monitor(settings, external_tick=tick)
    w.monitor(settings, external_tick=tick)
    assert len(calls) == len(sent) == 1
    w.monitor(settings)
    assert len(calls) == 3 and len(sent) == 1 and not w.HISTORY_MASKED_PATH.exists()
    assert (
        w.load_state(DEC)["warning_throttle"]["monitor_fetch_failure"][
            "consecutive_runs"
        ]
        == 2
    )
    w.monitor(settings, output_sanitized=tmp_path / "safe.html")
    w.monitor(settings)
    assert len(calls) == 6 and len(sent) == 2 and "復旧" in sent[-1]
    assert (
        w.load_state(DEC)["warning_throttle"]["monitor_fetch_failure"][
            "consecutive_runs"
        ]
        == 0
    )
    assert w.HISTORY_MASKED_PATH.exists()
    for path in tmp_path.iterdir():
        assert "SYNTHETIC_PRIVATE" not in path.read_text()


def test_probe_no_side_effects(monkeypatch, monitor_env, tmp_path):
    _, sent = monitor_env
    calls = []
    monkeypatch.setattr(
        w, "fetch_grid", lambda *a, **kw: calls.append(1) or month_html()
    )
    w.main(["monitor-probe"])
    assert len(calls) == 2 and not sent and not list(tmp_path.iterdir())


def test_stale_grid_is_not_a_success(monkeypatch, monitor_env):
    settings, sent = monitor_env
    monkeypatch.setattr(w, "fetch_grid", lambda *a, **kw: month_html(2026, 11))
    with pytest.raises(w.CalendarValidationError):
        w.read_observation(settings)
    with pytest.raises(w.CalendarValidationError):
        w.read_observation(settings, summary_days=7)
    assert not sent


def test_repeat_warning_daytime_only():
    state = {}

    def record(day, hour):
        return w._record_warning_event(
            state,
            key=w.MONITOR_FETCH_FAILURE_WARNING_KEY,
            category="calendar_invalid",
            now=datetime(2026, 12, day, hour, tzinfo=w.JST),
            throttle_minutes=180,
            daytime_only=True,
        )[0]

    assert [
        record(25, 0),
        record(25, 14),
        record(26, 8),
        record(26, 9),
        record(26, 21),
    ] == [True, False, False, True, False]


def test_short_read_retries_once_and_discards_partial_body(monkeypatch):
    sleeps = []
    monkeypatch.setattr(source.time, "sleep", sleeps.append)
    responses = iter(
        [
            Response([PARENT]),
            Response([b"partial"]),
            Response([month_html().encode() + b"<form>"]),
        ]
    )
    monkeypatch.setattr(requests, "get", lambda *a, **kw: next(responses))
    html = source.fetch_grid(URL, DEC, "test")
    assert "partial" not in html and "calendar" in html and sleeps == [1]
