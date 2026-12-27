import sys
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.append(str(Path(__file__).resolve().parents[1]))

from watch_cheeks import (  # noqa: E402
    DEFAULT_ROLLOVER_HOURS,
    DailyEntry,
    Settings,
    evaluate_stage_transition,
    process_notifications,
)


def make_settings(**overrides):
    base = Settings(
        target_url="http://example.com",
        slack_webhook_url=None,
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


def make_entry(single, female, *, business_day=date(2024, 1, 10)):
    male = max(female - single, 0)
    total = male + female
    ratio = round(female / total, 3) if total else 0.0
    return DailyEntry(
        raw_date=business_day,
        business_day=business_day,
        day_of_month=business_day.day,
        dow_en="Wed",
        male=male,
        female=female,
        single_female=single,
        total=total,
        ratio=ratio,
        considered=True,
        meets=True,
        required_single=3,
    )


def test_process_notifications_mentions_channel_for_stage_notifications(monkeypatch, tmp_path):
    captured = []

    def fake_notify(payload, settings, **kwargs):
        captured.append(payload)

    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)
    monkeypatch.setattr("watch_cheeks.time", type("T", (), {"time": staticmethod(lambda: 2000)}))

    process_notifications(
        [make_entry(3, 4)],
        settings=make_settings(ping_channel=True),
        logical_today=date(2024, 1, 10),
    )

    rendered = json.dumps(captured[0], ensure_ascii=False)
    assert rendered.count("<!channel>") == 1
    assert "基準達成通知" in rendered


def test_process_notifications_does_not_mention_channel_for_count_update_only(
    monkeypatch,
    tmp_path,
):
    captured = []
    logical_today = date(2024, 1, 10)

    def fake_notify(payload, settings, **kwargs):
        captured.append(payload)

    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)
    monkeypatch.setattr("watch_cheeks.time", type("T", (), {"time": staticmethod(lambda: 2010)}))

    process_notifications(
        [make_entry(4, 6, business_day=logical_today)],
        settings=make_settings(ping_channel=True, notify_mode="changed"),
        logical_today=logical_today,
        state={
            "days": {
                logical_today.isoformat(): {
                    "met": True,
                    "stage": "bonus",
                    "last_notified_at": 2000,
                    "counts": {
                        "female": 4,
                        "single_female": 3,
                        "total": 4,
                    },
                }
            }
        },
    )

    rendered = json.dumps(captured[0], ensure_ascii=False)
    assert "人数更新" in rendered
    assert "<!channel>" not in rendered
    assert "@channel" not in rendered


def _transition(entry, previous, ts, *, cooldown=60):
    return evaluate_stage_transition(
        entry,
        previous,
        now_ts=ts,
        cooldown_seconds=cooldown,
        bonus_single_delta=2,
        bonus_ratio_threshold=0.5,
    )


@pytest.mark.parametrize(
    "strong",
    [
        replace(make_entry(3, 4), male=4, total=8, ratio=0.5),
        replace(make_entry(5, 5), male=7, total=12, ratio=0.4167),
    ],
    ids=["ratio-threshold", "single-threshold"],
)
def test_only_first_upward_crossing_triggers_bonus(strong):
    base = replace(make_entry(3, 4), male=6, total=10, ratio=0.4)
    assert _transition(base, None, 1000) == ("initial", "initial", 1000)
    previous = {"met": True, "stage": "initial", "last_notified_at": 1000}
    assert _transition(base, previous, 1005) == (None, "initial", 1000)
    assert _transition(strong, previous, 1010) == ("bonus", "bonus", 1010)
    previous.update(stage="bonus", last_notified_at=1010)
    assert _transition(base, previous, 1070) == (None, "bonus", 1010)
    assert _transition(strong, previous, 1080) == (None, "bonus", 1010)
    assert _transition(strong, None, 1000) == ("initial", "bonus", 1000)


@pytest.mark.parametrize("stage", ["initial", "bonus"])
def test_rearm_requires_two_misses_and_cooldown_since_delivery(stage):
    missed = replace(make_entry(1, 2), meets=False)
    previous = {"met": True, "stage": stage, "last_notified_at": 1000}
    assert _transition(missed, previous, 1200) == (None, stage, 1000)
    assert _transition(missed, previous, 1001, cooldown=0) == (None, stage, 1000)
    previous["met"] = False
    assert _transition(missed, previous, 1059) == (None, stage, 1000)
    assert _transition(missed, previous, 1060) == (None, "none", None)


@pytest.mark.parametrize("starts_strong", [True, False])
def test_144_identical_readings_send_one_alert_after_state_reload(
    monkeypatch, tmp_path, starts_strong
):
    path = tmp_path / "monitor_state.json"
    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", path)
    captured = []
    monkeypatch.setattr(
        "watch_cheeks.notify_slack", lambda payload, settings, **kwargs: captured.append(payload)
    )
    settings = make_settings(ping_channel=True, cooldown_minutes=180)
    entry = make_entry(3, 4)
    if not starts_strong:
        entry = replace(entry, male=6, total=10, ratio=0.4)
    start = 1_700_000_000
    monkeypatch.setattr("watch_cheeks.time", SimpleNamespace(time=lambda: start + index * 600))
    for index in range(144):
        process_notifications([entry], settings=settings, logical_today=entry.business_day)

    assert len(captured) == 1
    assert "初回" in captured[0]["text"]
    assert json.dumps(captured).count("<!channel>") == 1
    saved = json.loads(path.read_text())["days"][entry.business_day.isoformat()]
    assert saved == {
        "stage": "bonus" if starts_strong else "initial",
        "met": True,
        "last_notified_at": start,
    }


def test_single_miss_does_not_cause_newly_met_but_sustained_exit_rearms(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    captured = []
    monkeypatch.setattr(
        "watch_cheeks.notify_slack", lambda payload, settings, **kwargs: captured.append(payload)
    )
    settings = make_settings(cooldown_minutes=180)
    strong = make_entry(3, 4)
    miss = replace(make_entry(1, 2), meets=False)
    monkeypatch.setattr("watch_cheeks.time", SimpleNamespace(time=lambda: 1_700_000_000 + minute * 60))
    for minute, entry, count in [
        (0, strong, 1), (10, miss, 1), (20, strong, 1),
        (180, miss, 1), (190, strong, 1),
        (200, miss, 1), (210, miss, 1), (220, strong, 2),
    ]:
        process_notifications([entry], settings=settings, logical_today=entry.business_day)
        assert len(captured) == count
    assert all("初回" in payload["text"] for payload in captured)


def test_bonus_retry_preserves_accepted_initial_without_duplicate_after_success(
    monkeypatch, tmp_path
):
    path = tmp_path / "monitor_state.json"
    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", path)
    attempts = []

    def send(payload, settings, **kwargs):
        attempts.append(payload["text"])
        if len(attempts) == 2:
            raise RuntimeError("rejected")

    monkeypatch.setattr("watch_cheeks.notify_slack", send)
    strong = make_entry(3, 4)
    base = replace(strong, male=6, total=10, ratio=0.4)
    settings = make_settings()

    def deliver(entry):
        process_notifications([entry], settings=settings, logical_today=entry.business_day)

    deliver(base)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="rejected"):
        deliver(strong)
    assert path.read_bytes() == before
    deliver(strong)
    deliver(strong)
    assert len(attempts) == 3
    assert "初回" in attempts[0]
    assert all("追加" in text for text in attempts[1:])
    assert json.loads(path.read_text())["days"][strong.business_day.isoformat()]["stage"] == "bonus"


def test_process_notifications_filters_past(monkeypatch, tmp_path):
    captured = []

    def fake_notify(payload, settings, **kwargs):
        captured.append(payload)

    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)
    monkeypatch.setattr("watch_cheeks.time", type("T", (), {"time": staticmethod(lambda: 2000)}))

    settings = make_settings()
    logical_today = date(2024, 1, 10)

    past_entry = make_entry(3, 4, business_day=date(2024, 1, 9))
    today_entry = make_entry(3, 4, business_day=logical_today)

    process_notifications([past_entry, today_entry], settings=settings, logical_today=logical_today)

    assert len(captured) == 1
    assert "初回" in captured[0]["text"]
    assert logical_today.strftime("%d") in captured[0]["text"]
    saved = (tmp_path / "monitor_state.json").read_text(encoding="utf-8")
    assert "\"counts\"" not in saved
    assert "\"single_female\"" not in saved


def test_process_notifications_limits_to_today_and_tomorrow(monkeypatch, tmp_path):
    captured = []

    def fake_notify(payload, settings, **kwargs):
        captured.append(payload)

    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)
    monkeypatch.setattr("watch_cheeks.time", type("T", (), {"time": staticmethod(lambda: 2000)}))

    settings = make_settings()
    logical_today = date(2024, 1, 10)

    today_entry = make_entry(3, 4, business_day=logical_today)
    tomorrow_entry = make_entry(3, 4, business_day=logical_today + timedelta(days=1))
    future_entry = make_entry(3, 4, business_day=logical_today + timedelta(days=2))

    process_notifications(
        [today_entry, tomorrow_entry, future_entry],
        settings=settings,
        logical_today=logical_today,
    )

    assert len(captured) == 1
    text = captured[0]["text"]
    assert "明日" in text
    assert "2日後" not in text


def test_process_notifications_keeps_first_day_month_boundary_state_separate(
    monkeypatch,
    tmp_path,
):
    captured = []

    def fake_notify(payload, settings, **kwargs):
        captured.append(payload)

    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)
    monkeypatch.setattr("watch_cheeks.time", type("T", (), {"time": staticmethod(lambda: 2000)}))

    logical_today = date(2026, 5, 31)
    existing_may_first = {
        "met": True,
        "stage": "initial",
        "last_notified_at": 1000,
    }

    process_notifications(
        [make_entry(3, 4, business_day=date(2026, 6, 1))],
        settings=make_settings(),
        logical_today=logical_today,
        state={"days": {"2026-05-01": existing_may_first}},
    )

    assert len(captured) == 1
    assert "初回" in captured[0]["text"]
    assert "明日: 6/1(月)" in captured[0]["text"]
    assert "5/1" not in captured[0]["text"]

    saved = json.loads((tmp_path / "monitor_state.json").read_text(encoding="utf-8"))
    assert saved["days"]["2026-05-01"] == existing_may_first
    assert saved["days"]["2026-06-01"]["met"] is True


def test_process_notifications_filters_stale_previous_month_first_day(
    monkeypatch,
    tmp_path,
):
    captured = []

    def fake_notify(payload, settings, **kwargs):
        captured.append(payload)

    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", fake_notify)
    monkeypatch.setattr("watch_cheeks.time", type("T", (), {"time": staticmethod(lambda: 2000)}))

    process_notifications(
        [make_entry(3, 4, business_day=date(2026, 5, 1))],
        settings=make_settings(),
        logical_today=date(2026, 6, 1),
        state={"days": {}},
    )

    assert captured == []


def test_failed_delivery_keeps_state_and_retries_next_run(monkeypatch, tmp_path):
    import requests

    path = tmp_path / "monitor_state.json"
    original = {"days": {}}
    path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", path)
    calls = []

    def fail_post(*args, **kwargs):
        calls.append(kwargs["json"])
        raise requests.Timeout("timeout")

    monkeypatch.setattr("src.notifications.requests.post", fail_post)
    settings = make_settings(slack_webhook_url="https://hooks.slack.test/services/example")
    entry = make_entry(3, 4)
    with pytest.raises(RuntimeError, match="notification failed"):
        process_notifications([entry], settings=settings, logical_today=entry.business_day, state=original)
    assert original == {"days": {}}
    assert json.loads(path.read_text()) == original
    assert len(calls) == 1  # No ambiguous fallback re-send for monitor.

    class Accepted:
        def raise_for_status(self):
            pass

    def accept_post(*args, **kwargs):
        calls.append(kwargs["json"])
        assert json.loads(path.read_text()) == original  # Persist only after acceptance.
        return Accepted()

    monkeypatch.setattr("src.notifications.requests.post", accept_post)
    process_notifications([entry], settings=settings, logical_today=entry.business_day, state=original)
    assert len(calls) == 2
    saved = json.loads(path.read_text())
    assert saved["days"][entry.business_day.isoformat()]["stage"] == "bonus"
    assert saved["days"][entry.business_day.isoformat()]["last_notified_at"] is not None


def test_missing_webhook_does_not_mark_pending_notification_as_delivered(monkeypatch, tmp_path):
    path = tmp_path / "monitor_state.json"
    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", path)
    entry = make_entry(3, 4)
    with pytest.raises(RuntimeError, match="SLACK_WEBHOOK_URL is not set"):
        process_notifications([entry], settings=make_settings(), logical_today=entry.business_day, state={"days": {}})
    assert not path.exists()


def test_initial_notification_has_one_day_entry_and_accessible_context(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setattr("watch_cheeks.MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr("watch_cheeks.notify_slack", lambda payload, settings, **kwargs: captured.append(payload))
    entry = make_entry(3, 4)
    process_notifications(
        [entry], settings=make_settings(ping_channel=True), logical_today=entry.business_day,
        state={"days": {}, "last_fetched_at": "2024-01-10T12:00:00+09:00"},
    )
    payload = captured[0]
    assert payload["text"].count("今日: 1/10(水)") == 1
    assert "新規で条件を満たした日" not in payload["text"]
    assert "確認: 2024-01-10 12:00 JST" in payload["text"]
    assert payload["blocks"][0]["type"] == "header"
    assert "営業日: 2024-01-10" in json.dumps(payload["blocks"], ensure_ascii=False)
    assert payload["unfurl_links"] is False


def test_grid_notification_targets_next_shift_after_midnight(monkeypatch, tmp_path):
    import watch_cheeks as w
    from src.notifications import normalize_slack_payload

    previous_shift = date(2026, 12, 31)
    entry = replace(
        make_entry(5, 6, business_day=date(2027, 1, 1)),
        required_single=5, total=14, male=8, ratio=0.4286,
    )
    captured = []
    monkeypatch.setattr(w, "MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr(w, "notify_slack", lambda payload, *a, **kw: captured.append(payload))
    process_notifications(
        [entry],
        settings=make_settings(target_url=w.DEFAULT_TARGET_URL),
        logical_today=previous_shift,
        state={"days": {}, "last_fetched_at": "2026-12-31T17:30:00+00:00"},
    )
    payload, _ = normalize_slack_payload(captured[0], "")
    preview = payload["text"]
    assert preview.startswith("01/01（金）営業分｜通知条件が成立")
    assert "2027-01-01 02:30 JST" in preview
    assert "推計" in preview and w.DEFAULT_TARGET_URL in preview
    assert all(word not in preview for word in ("女性", "男性", "人", "%", "追加", "12/31"))
    assert payload["blocks"][0]["text"]["text"] == preview.splitlines()[0]
    content = json.dumps(payload["blocks"], ensure_ascii=False)
    assert "今日" not in content and "明日" not in content and "12/31" not in content
    assert "単独女性5人以上" in content and "女性比率40%以上" in content
    assert "全体 14人" in content and "42.9%" in content and "来店は未確認" in content
    assert payload["blocks"][-1]["elements"][0]["url"] == w.DEFAULT_TARGET_URL
    assert payload["blocks"][-1]["elements"][0]["style"] == "primary"
    assert not payload["unfurl_links"] and not payload["unfurl_media"]


@pytest.mark.parametrize(
    "single,female,expected,absent",
    [
        (3, 6, "女性比率50%以上", "単独女性5人以上"),
        (5, 5, "単独女性5人以上", "女性比率50%以上"),
        (5, 6, "単独女性5人以上・女性比率50%以上", "増加"),
    ],
)
def test_grid_update_reports_only_matching_bonus_conditions(single, female, expected, absent):
    import watch_cheeks as w

    entry = replace(
        make_entry(single, female),
        male=12-female, total=12, ratio=round(female / 12, 4),
    )
    settings = make_settings(target_url=w.DEFAULT_TARGET_URL)
    preview, blocks = w._grid_message([(entry, "bonus")], [], [], settings, "2024-01-10 11:00 JST")
    assert preview.startswith("01/10（水）営業分｜追加条件が成立")
    assert all(word not in preview for word in ("女性", "人", "増加", "%"))
    content = json.dumps(blocks, ensure_ascii=False)
    assert expected in content and absent not in content
    assert "増加" not in content and "<!channel>" not in content


def test_grid_two_dates_have_their_own_actions_in_preview_and_blocks():
    import watch_cheeks as w

    today = make_entry(3, 5)
    tomorrow = make_entry(5, 6, business_day=today.business_day + timedelta(days=1))
    settings = make_settings(target_url=w.DEFAULT_TARGET_URL)
    preview, blocks = w._grid_message(
        [(tomorrow, "bonus"), (today, "initial")], [], [today], settings, "2024-01-10 08:00 JST",
    )
    assert preview.splitlines()[:2] == [
        "01/10（水）営業分｜通知条件が成立",
        "01/11（木）営業分｜追加条件が成立",
    ]
    sections = [block["text"]["text"] for block in blocks if block["type"] == "section"]
    assert len(sections) == 2
    assert all(section.startswith(f"*{headline}*") for section, headline in zip(sections, preview.splitlines()))
    assert "追加条件" not in sections[0]
    assert "追加条件" in sections[1]
