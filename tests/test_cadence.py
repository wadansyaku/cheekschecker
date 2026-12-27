from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest
import requests

import watch_cheeks as w
from scripts.ci import monitor_due as gate
from test_watch_monitor import make_settings

NOW = datetime(2026, 12, 28, 10, tzinfo=w.JST)
HOURS = w.DEFAULT_ROLLOVER_HOURS


def sample(minutes, failures=0, now=NOW):
    stamp = (now - timedelta(minutes=minutes)).isoformat()
    return {
        "last_fetched_at": stamp,
        "warning_throttle": {
            "monitor_fetch_failure": {
                "last_seen_at": stamp,
                "consecutive_runs": failures,
            }
        },
    }


@pytest.mark.parametrize(
    "minutes,failures,expected",
    [
        (0, 0, "recent_fetch"),
        (7.99, 0, "recent_fetch"),
        (8, 0, "due"),
        (29, 0, "due"),
        (3.99, 1, "recent_attempt"),
        (4, 3, "retry"),
        (8, 99, "retry"),
        (-1, 0, "unknown"),
    ],
)
def test_due_boundaries(minutes, failures, expected):
    assert gate.due_reason(sample(minutes, failures), NOW, HOURS) == expected


def test_rollover_never_skipped():
    for day, hour in [(28, 0), (29, 5)]:
        now = NOW.replace(day=day, hour=hour, minute=2)
        for streak in (0, 3):
            assert (
                gate.due_reason(sample(3, streak, now), now, HOURS)
                == "business_date_changed"
            )


@pytest.mark.parametrize("missing", [None, "", "2001-01-01T12:00:00", 42, "not-time"])
def test_no_fake_success_from_header_time(missing):
    state = sample(1)
    state["last_checked_at"] = NOW.isoformat()
    state["last_fetched_at"] = missing
    assert gate.due_reason(state, NOW, HOURS) == "unknown"


def test_gate_only_updates_step_outputs(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ROLLOVER_HOURS_JSON", json.dumps(HOURS))
    monkeypatch.setenv("GITHUB_OUTPUT", "outputs")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", "summary")
    clock = SimpleNamespace(now=lambda _: NOW, fromisoformat=datetime.fromisoformat)
    monkeypatch.setattr(gate, "datetime", clock)
    snapshot = tmp_path / "monitor_state.json"
    for age in (5, 10):
        snapshot.write_text(json.dumps(sample(age)))
        gate.main()
        assert json.loads(snapshot.read_text()) == sample(age)
    assert (tmp_path / "outputs").read_text() == "due=false\ndue=true\n"
    assert (tmp_path / "summary").read_text().count("省略") == 1


def test_ideal_day_with_five_minute_trigger():
    start = NOW.replace(hour=0)
    # Include one short delay in each cycle. No timestamp changes from skipped runs.
    observations = []
    state = {}
    for i in range(288):
        now = start + timedelta(minutes=4 + 5 * i, seconds=i % 3 * 20)
        if gate.due_reason(state, now, HOURS) not in ("recent_fetch", "recent_attempt"):
            observations.append(now)
            state = sample(0, now=now)
    assert len(observations) == 144


@pytest.mark.parametrize(
    "status,text,category",
    [
        (200, "User-agent: *\nDisallow: /yoyaku.shtml$", "policy_denied"),
        (200, "User-agent: *\nDisallow: /*/tboard1.cgi?year=*", "policy_denied"),
        (503, "", "policy_unavailable"),
        (None, "", "policy_unavailable"),
    ],
)
def test_inaccessible_policy_is_recorded_without_reading_calendar(
    monkeypatch, tmp_path, status, text, category
):
    monkeypatch.setattr(w, "MONITOR_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(w, "HISTORY_MASKED_PATH", tmp_path / "history.json")
    monkeypatch.setattr(w, "append_step_summary", lambda *a, **kw: None)
    requests_made = []

    def fake(url, **kw):
        assert url == "http://cheeks.nagoya/robots.txt"
        requests_made.append(url)
        if not status:
            raise requests.ConnectionError("not logged")
        return SimpleNamespace(status_code=status, text=text)

    monkeypatch.setattr(w.requests, "get", fake)
    monkeypatch.setattr(
        w,
        "should_skip_by_http_headers",
        lambda *a, **kw: pytest.fail("unpermitted HEAD"),
    )
    monkeypatch.setattr(
        w, "read_observation", lambda *a, **kw: pytest.fail("unpermitted body")
    )
    messages = []
    monkeypatch.setattr(
        w, "notify_slack", lambda body, *a, **kw: messages.append(body["text"])
    )
    settings = make_settings(
        target_url=w.DEFAULT_TARGET_URL, robots_enforce=True, allow_fetch_failure=True
    )
    for tick in [
        "2025-01-01T00:01:00Z",
        "2025-01-01T00:01:00Z",
        "2025-01-01T00:02:00Z",
    ]:
        w.monitor(settings, external_tick=tick)
    assert len(requests_made) == 2
    assert len(messages) == 1 and "アクセス規則" in messages[0]
    saved = json.loads(w.MONITOR_STATE_PATH.read_text())
    assert not saved["last_fetched_at"] and not saved["last_checked_at"]
    warning = saved["warning_throttle"]["monitor_fetch_failure"]
    assert (warning["consecutive_runs"], warning["last_category"]) == (2, category)
    assert not w.HISTORY_MASKED_PATH.exists()


def test_policy_matches_literal_query_and_end_marker():
    rules = "User-agent: *\nDisallow: /*/board?x=1$"
    assert w._robots_path_allowed(rules, target_url="https://example.test/a/board?x=12")
    assert w._robots_path_allowed(rules, target_url="https://example.test/a/boardXx=1")
    assert not w._robots_path_allowed(
        rules, target_url="https://example.test/a/board?x=1"
    )
