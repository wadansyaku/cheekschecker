import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.ci.report_monitor_health import build_report, main

NOW = datetime(2026, 10, 15, 6, tzinfo=UTC)


def test_diagnostics_do_not_fill_scheduled_gaps_or_refresh_the_source():
    report = build_report(
        {
            "workflow_runs": [
                {
                    "event": "schedule",
                    "created_at": "2026-10-15T00:00:00Z",
                    "conclusion": "success",
                },
                {
                    "event": "workflow_dispatch",
                    "created_at": "2026-10-15T02:00:00Z",
                    "conclusion": "success",
                },
                {
                    "event": "schedule",
                    "created_at": "2026-10-15T05:00:00Z",
                    "conclusion": "success",
                },
            ]
        },
        {"last_fetched_at": "2026-10-15T00:00:00Z"},
        now=NOW,
    )
    assert report["scheduled_run_count"] == 2
    assert report["scheduled_gap_minutes"]["median"] == 300
    assert report["successful_fetch_age_minutes"] == 360
    assert report["current_check_status"] == "overdue"


def test_header_check_freshness_is_distinct_from_body_freshness():
    report = build_report(
        {},
        {
            "last_checked_at": "2026-10-15T05:58:00Z",
            "last_fetched_at": "2026-10-15T04:00:00Z",
        },
        now=NOW,
    )
    assert report["current_check_status"] == "recent"
    assert report["successful_check_age_minutes"] == 2
    assert report["successful_fetch_age_minutes"] == 120
    assert report["historical_schedule_status"] == "unknown"


def test_missing_invalid_and_future_measurements_are_unknown():
    cases: list[dict[str, str]] = [
        {},
        {"last_checked_at": "bad"},
        {"last_checked_at": "2026-10-16T00:00:00Z"},
    ]
    for state in cases:
        report = build_report({}, state, now=NOW)
        assert report["successful_check_age_minutes"] is None
        assert report["successful_fetch_age_minutes"] is None
        assert report["scheduled_gap_minutes"]["median"] is None
        assert report["current_check_status"] == "unknown"


def test_slow_outlier_and_pending_outage_are_visible():
    report = build_report(
        {
            "workflow_runs": [
                {"event": "schedule", "created_at": f"2026-10-15T{t}:00Z"}
                for t in ("00:00", "00:10", "00:20", "04:20")
            ]
        },
        {
            "last_fetched_at": "2026-10-15T05:55:00Z",
            "warning_throttle": {"monitor_fetch_failure": {"consecutive_runs": 1}},
        },
        now=NOW,
    )
    assert report["source_status"] == "failure_or_recovery_pending"
    assert report["historical_schedule_status"] == "delayed"


def test_distinct_successes_include_non_scheduled_reads_only_when_measured():
    runs = {
        "workflow_runs": [
            {"event": "schedule", "created_at": "2026-10-15T04:00:00Z"},
            {"event": "workflow_dispatch", "created_at": "2026-10-15T04:10:00Z"},
            {"event": "schedule", "created_at": "2026-10-15T05:00:00Z"},
        ]
    }
    state = {"last_fetched_at": "2026-10-15T05:00:00Z"}
    report = build_report(runs, state, now=NOW)
    assert report["successful_fetch_gap_minutes"] is None
    assert report["excluded_history_entries"] is None
    history = [
        {"last_fetched_at": "2026-10-15T04:10:00Z"},
        {"last_fetched_at": "2026-10-15T13:10:00+09:00", "days": "private"},
        {"last_fetched_at": "2026-10-15T04:00:00Z"},
        {"last_external_tick": "2026-10-15T04:30:00Z"},
        {"last_checked_at": "2026-10-15T04:31:00Z"},
        {"last_fetched_at": "2026-10-15T07:00:00Z"},
        state,
    ]
    report = build_report(runs, state, now=NOW, history=history)
    assert report["scheduled_gap_minutes"]["median"] == 60
    assert report["successful_fetch_count"] == 3
    assert report["successful_fetch_window"] == [
        "2026-10-15T04:00:00+00:00",
        "2026-10-15T05:00:00+00:00",
    ]
    assert report["successful_fetch_gap_minutes"] == {
        "interval_count": 2,
        "median": 30,
        "p95": 50,
        "maximum": 50,
        "over_15_minutes": 1,
        "over_30_minutes": 1,
    }
    assert report["excluded_history_entries"] == 3
    assert "private" not in str(report)


def test_exclude_invalid_and_not_yet_created_schedules():
    report = build_report(
        {
            "workflow_runs": [
                {"event": "schedule", "created_at": stamp}
                for stamp in ("2026-10-15T04:00:00Z", "2026-10-15T08:00:00Z", "bad")
            ]
        },
        {},
        now=NOW,
    )
    assert report["scheduled_run_count"] == 3
    assert report["scheduled_excluded_times"] == 2
    assert report["historical_schedule_status"] == "unknown"
    assert report["scheduled_gap_minutes"]["maximum"] is None


def test_fetch_clock_errors_do_not_become_freshness():
    for value, status in (
        (None, "missing"),
        ("2026-10-15T05:59:59", "invalid"),
        ("2026-10-15T06:00:01Z", "future"),
    ):
        report = build_report(
            {},
            {"last_fetched_at": value, "last_checked_at": "2026-10-15T05:59:59Z"},
            now=NOW,
            history=[{"last_fetched_at": "2026-10-15T05:30:00Z"}],
        )
        assert report["source_status"] == "unknown"
        assert report["fetch_time_status"] == status
        assert report["successful_fetch_gap_minutes"] is None
        assert report["current_check_status"] == "recent"


def test_outage_and_pending_recovery_post_are_separate():
    warning = {
        "monitor_fetch_failure": {
            "consecutive_runs": 2,
            "last_warned_at": "2026-10-15T05:30:00Z",
            "last_seen_at": "2026-10-15T05:40:00Z",
        }
    }
    for minute, status in (("35", "fetch_failed"), ("45", "recovery_notice_pending")):
        state = {
            "last_fetched_at": f"2026-10-15T05:{minute}:00Z",
            "warning_throttle": warning,
        }
        report = build_report({}, state, now=NOW)
        assert report["outage_status"] == status
        assert report["source_status"] == "failure_or_recovery_pending"
        assert report["check_time_status"] == "fetch_fallback"


def test_overdue_threshold_applies_before_rounding():
    state = {"last_fetched_at": "2026-10-15T05:29:59.999Z"}
    report = build_report({}, state, now=NOW)
    assert report["source_status"] == report["current_check_status"] == "overdue"


def test_history_cli_requires_an_array(monkeypatch, capsys):
    argv = ["health", "--runs", "runs", "--state", "state", "--now", NOW.isoformat()]
    files: dict[str, object] = {
        "runs": {},
        "state": {"last_fetched_at": NOW.isoformat()},
        "history": {},
    }
    monkeypatch.setattr(
        Path, "read_text", lambda path, **kwargs: json.dumps(files[path.name])
    )
    monkeypatch.setattr("sys.argv", argv)
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["successful_fetch_gap_minutes"] is None
    argv.extend(["--history", "history"])
    with pytest.raises(SystemExit) as invalid:
        main()
    assert invalid.value.code == 2
    assert "JSON array" in capsys.readouterr().err
    files["history"] = [{"last_fetched_at": "2026-10-15T05:50:00Z"}]
    assert main() == 0
    assert (
        json.loads(capsys.readouterr().out)["successful_fetch_gap_minutes"]["median"]
        == 10
    )
