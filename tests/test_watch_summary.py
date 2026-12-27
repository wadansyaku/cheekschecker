import json
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from watch_cheeks import (  # noqa: E402
    CalendarFetchError,
    DEFAULT_ROLLOVER_HOURS,
    DailyEntry,
    Settings,
    SummaryBundle,
    summary,
)


def make_settings(**overrides) -> Settings:
    base = Settings(
        target_url="http://example.com",
        slack_webhook_url="http://hooks.slack.test",
        female_min=3,
        female_ratio_min=0.3,
        min_total=None,
        exclude_keywords=(),
        include_dow=(),
        notify_mode="newly",
        ping_channel=False,
        cooldown_minutes=1,
        bonus_single_delta=2,
        bonus_ratio_threshold=0.5,
        ignore_older_than=1,
        notify_from_today=1,
        rollover_hours=dict(DEFAULT_ROLLOVER_HOURS),
        mask_level=1,
        robots_enforce=False,
        ua_contact=None,
        allow_fetch_failure=False,
        head_skip_max_age_minutes=180,
    )
    return replace(base, **overrides) if overrides else base


def make_bundle() -> SummaryBundle:
    entry = DailyEntry(
        raw_date=date(2024, 1, 8),
        business_day=date(2024, 1, 8),
        day_of_month=8,
        dow_en="Mon",
        male=3,
        female=5,
        single_female=2,
        total=8,
        ratio=0.625,
        considered=True,
        meets=True,
        required_single=2,
    )
    return SummaryBundle(period_label="latest 7 days", period_days=[entry], previous_days=[entry])


def stub_summary_dependencies(monkeypatch: pytest.MonkeyPatch, bundle: SummaryBundle, payload: dict) -> None:
    async def fake_fetch_calendar_html(settings):
        return "<html />", {}

    monkeypatch.setattr("watch_cheeks.check_robots_allow", lambda settings, **kwargs: True)
    monkeypatch.setattr("watch_cheeks.fetch_calendar_html", fake_fetch_calendar_html)
    monkeypatch.setattr("watch_cheeks.parse_day_entries", lambda html, settings, reference_date: bundle.period_days)
    monkeypatch.setattr("watch_cheeks.update_masked_history", lambda entries, settings: None)
    monkeypatch.setattr(
        "watch_cheeks.select_summary_bundle",
        lambda entries, logical_today, days: bundle,
    )
    monkeypatch.setattr(
        "watch_cheeks.load_masked_history",
        lambda: {"mask_level": 1, "days": {}},
    )
    monkeypatch.setattr(
        "watch_cheeks.public_summary.build_summary_context",
        lambda period_key, dataset, history_meta, masking_config=None: object(),
    )
    monkeypatch.setattr(
        "watch_cheeks.public_summary.build_slack_payload",
        lambda context, title, logical_today=None: (payload, "fallback", [("sec", ["line"])]),
    )


def test_summary_notifies_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = make_bundle()
    payload = {"text": "ok"}
    stub_summary_dependencies(monkeypatch, bundle, payload)

    captured = []

    def fake_notify(body, settings) -> None:
        captured.append(body)

    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)

    summary(make_settings(), days=7)

    assert captured == [payload]


def test_summary_skips_notify_with_raw_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundle = make_bundle()
    payload = {"text": "ok"}
    stub_summary_dependencies(monkeypatch, bundle, payload)

    captured = []

    def fake_notify(body, settings) -> None:
        captured.append(body)

    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)

    raw_path = tmp_path / "raw.json"
    summary(make_settings(), days=7, raw_output=raw_path, notify=False)

    assert raw_path.exists()
    assert captured == []


def test_summary_skips_notify_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = make_bundle()
    payload = {"text": "ok"}
    stub_summary_dependencies(monkeypatch, bundle, payload)

    captured = []

    def fake_notify(body, settings) -> None:
        captured.append(body)

    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)

    summary(make_settings(), days=7, notify=False)

    assert captured == []


def test_summary_writes_nested_raw_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bundle = make_bundle()
    payload = {"text": "ok"}
    stub_summary_dependencies(monkeypatch, bundle, payload)

    nested_path = tmp_path / "subdir/output.json"

    summary(make_settings(), days=7, raw_output=nested_path, notify=False)

    assert nested_path.exists()
    content = json.loads(nested_path.read_text(encoding="utf-8"))
    assert content["period_label"] == bundle.period_label
    assert content["window_days"] == 7
    assert "logical_today" in content


def test_summary_uses_placeholder_when_context_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = make_bundle()
    stub_summary_dependencies(monkeypatch, bundle, {"text": "ignored"})
    monkeypatch.setattr(
        "watch_cheeks.public_summary.build_summary_context",
        lambda period_key, dataset, history_meta, masking_config=None: None,
    )
    monkeypatch.setattr(
        "watch_cheeks.public_summary.build_placeholder_summary_payload",
        lambda title, message: ({"text": "placeholder"}, "placeholder", [("sec", ["line"])]),
    )

    captured = []

    def fake_notify(body, settings) -> None:
        captured.append(body)

    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)

    summary(make_settings(), days=7)

    assert captured == [{"text": "placeholder"}]


def test_summary_uses_placeholder_when_context_builder_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = make_bundle()
    stub_summary_dependencies(monkeypatch, bundle, {"text": "ignored"})

    def raise_context(*args, **kwargs):
        raise RuntimeError("stale history")

    monkeypatch.setattr("watch_cheeks.public_summary.build_summary_context", raise_context)

    captured = []

    def fake_notify(body, settings) -> None:
        captured.append(body)

    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)

    summary(make_settings(), days=7)

    assert len(captured) == 1
    assert "集計対象なし" in captured[0]["text"]


def test_summary_uses_placeholder_when_slack_payload_builder_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle = make_bundle()
    stub_summary_dependencies(monkeypatch, bundle, {"text": "ignored"})

    def raise_payload(*args, **kwargs):
        raise RuntimeError("unexpected context")

    monkeypatch.setattr("watch_cheeks.public_summary.build_slack_payload", raise_payload)

    captured = []

    def fake_notify(body, settings) -> None:
        captured.append(body)

    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)

    summary(make_settings(), days=7)

    assert len(captured) == 1
    assert "could not be built" in captured[0]["text"]


def test_summary_writes_fetch_failure_marker_when_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def failing_fetch_calendar_html(settings):
        raise CalendarFetchError("connect timeout")

    captured = []

    monkeypatch.setattr("watch_cheeks.check_robots_allow", lambda settings, **kwargs: True)
    monkeypatch.setattr("watch_cheeks.fetch_calendar_html", failing_fetch_calendar_html)
    monkeypatch.setattr("watch_cheeks.notify_slack", lambda body, settings: captured.append(body))

    raw_path = tmp_path / "weekly_summary_raw.json"
    summary(
        make_settings(allow_fetch_failure=True),
        days=7,
        raw_output=raw_path,
        notify=False,
    )

    payload = json.loads(raw_path.read_text(encoding="utf-8"))
    assert payload["fetch_status"] == "unavailable"
    assert "connect timeout" in payload["fetch_error"]
    assert captured == []


def test_summary_writes_robots_failure_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured = []
    monkeypatch.setattr("watch_cheeks.check_robots_allow", lambda settings, **kwargs: False)
    monkeypatch.setattr("watch_cheeks.notify_slack", lambda body, settings: captured.append(body))

    raw_path = tmp_path / "weekly_summary_raw.json"
    summary(
        make_settings(),
        days=7,
        raw_output=raw_path,
        notify=False,
    )

    payload = json.loads(raw_path.read_text(encoding="utf-8"))
    assert payload["fetch_status"] == "unavailable"
    assert "robots.txt" in payload["fetch_error"]
    assert captured == []


def test_summary_raises_fetch_failure_when_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failing_fetch_calendar_html(settings):
        raise CalendarFetchError("connect timeout")

    monkeypatch.setattr("watch_cheeks.check_robots_allow", lambda settings, **kwargs: True)
    monkeypatch.setattr("watch_cheeks.fetch_calendar_html", failing_fetch_calendar_html)

    with pytest.raises(CalendarFetchError):
        summary(make_settings(), days=7, notify=False)


def test_empty_calendar_writes_unavailable_marker_instead_of_zero(monkeypatch, tmp_path):
    bundle = make_bundle()
    stub_summary_dependencies(monkeypatch, bundle, {})
    monkeypatch.setattr("watch_cheeks.parse_day_entries", lambda *args, **kwargs: [])
    monkeypatch.setattr("watch_cheeks.update_masked_history", lambda *args, **kwargs: pytest.fail("must not update history"))
    raw = tmp_path / "raw.json"
    summary(make_settings(allow_fetch_failure=True), days=7, raw_output=raw, notify=False)
    assert json.loads(raw.read_text())["fetch_status"] == "unavailable"
