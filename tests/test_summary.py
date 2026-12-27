import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from src.public_summary import raw_dataset_from_dict
from summarize import (
    DailyRecord,
    RawDataset,
    build_masked_summary,
    build_summary_context,
    build_slack_payload,
    load_raw_dataset,
)


def make_raw_entry(day: date, single: int, female: int, male: int) -> dict:
    total = female + male
    ratio = female / total if total else 0
    return {
        "date": day.isoformat(),
        "single_female": single,
        "female": female,
        "male": male,
        "total": total,
        "ratio": ratio,
    }


def test_load_and_build_summary(tmp_path: Path) -> None:
    logical_today = date(2024, 1, 14)
    start_day = date(2024, 1, 8)
    days = [
        make_raw_entry(start_day + timedelta(days=i), single=3 + (i % 2), female=8 + i, male=4)
        for i in range(5)
    ]
    prev_days = [make_raw_entry(date(2024, 1, 7), single=2, female=6, male=5)]
    raw_payload = {
        "period_label": "latest 7 days",
        "window_days": 7,
        "logical_today": logical_today.isoformat(),
        "days": days,
        "previous_days": prev_days,
    }
    raw_path = tmp_path / "weekly_raw.json"
    raw_path.write_text(json.dumps(raw_payload), encoding="utf-8")

    dataset = load_raw_dataset(raw_path)
    history_meta = {
        "mask_level": 1,
        "days": {
            "2024-01-13": {"single": "3-4", "female": "7-8", "total": "10-19", "ratio": "50±"},
            "2024-01-14": {"single": "5-6", "female": "9+", "total": "20-29", "ratio": "50±"},
            "2024-01-01": {"single": "1", "female": "3-4", "total": "10-19", "ratio": "40±"},
            "2024-01-02": {"single": "2", "female": "5-6", "total": "10-19", "ratio": "40±"},
            "2024-01-03": {"single": "2", "female": "5-6", "total": "10-19", "ratio": "40±"},
            "2024-01-04": {"single": "3-4", "female": "7-8", "total": "20-29", "ratio": "40±"},
            "2024-01-05": {"single": "3-4", "female": "7-8", "total": "20-29", "ratio": "40±"},
            "2024-01-06": {"single": "3-4", "female": "7-8", "total": "20-29", "ratio": "50±"},
        },
    }
    context = build_summary_context("weekly", dataset, history_meta)
    assert context is not None
    assert context.day_count == 7
    assert context.coverage_current.raw_days == 5
    assert context.coverage_current.masked_days == 2
    assert context.coverage_previous.raw_days == 1
    assert context.coverage_previous.masked_days == 6
    assert context.top_days[0].single_value >= context.top_days[-1].single_value

    masked = build_masked_summary(context, history_meta={"mask_level": 1})
    assert masked["status"] == "ok"
    assert masked["mode"] == "public-safe"
    assert masked["stats"]["single"]["average"] in {"3-4", "5-6", "7-8"}
    assert masked["top_days"][0]["ratio"] in {"40±", "50±", "60±", "70±", "80+%"}
    assert "月" in masked["weekday_profile"] or "火" in masked["weekday_profile"]
    assert masked["coverage"]["current"]["masked_days"] == 2

    payload, fallback, step_sections = build_slack_payload(context, "週次サマリー")
    assert "blocks" in payload and payload["blocks"]
    assert "Top3 比率の高い観測日（概算）" in payload["blocks"][3]["text"]["text"]
    assert "概算" in fallback
    assert "Cheekschecker 週次サマリー" in fallback
    assert len(step_sections) == 4


def test_build_summary_context_no_data() -> None:
    dataset = RawDataset(
        period_label="",
        window_days=7,
        logical_today=date(2024, 1, 7),
        current=[],
        previous=[],
    )
    context = build_summary_context("weekly", dataset, {"mask_level": 1, "days": {}})
    assert context is None

    masked = build_masked_summary(context, history_meta={"mask_level": 1})
    assert masked["status"] == "no-data"
    assert masked["mode"] == "public-safe"


def test_top_days_prefers_latest_when_tied() -> None:
    base_day = date(2024, 2, 1)
    records = [
        DailyRecord(
            business_day=base_day,
            single_female=5,
            female=10,
            total=20,
            ratio=0.5,
        ),
        DailyRecord(
            business_day=base_day + timedelta(days=1),
            single_female=5,
            female=10,
            total=20,
            ratio=0.5,
        ),
        DailyRecord(
            business_day=base_day - timedelta(days=1),
            single_female=4,
            female=8,
            total=18,
            ratio=0.4444,
        ),
    ]
    dataset = RawDataset(
        period_label="tie-case",
        window_days=3,
        logical_today=base_day + timedelta(days=1),
        current=records,
        previous=[],
    )

    context = build_summary_context("weekly", dataset, {"mask_level": 1, "days": {}})
    assert context is not None
    top_days = context.top_days

    assert top_days[0].business_day == base_day + timedelta(days=1)
    assert top_days[1].business_day == base_day


def test_invalid_measurements_are_missing_and_real_zero_is_observed():
    payload = {
        "logical_today": "2026-10-15",
        "window_days": 7,
        "days": [
            {"date": "2026-10-15"},
            {"date": "2026-10-14", "single_female": 0, "female": 0, "total": 0},
            {"date": "2026-10-13", "single_female": "NaN", "female": 4, "total": 10},
            {"date": "2026-10-12", "single_female": 5, "female": 4, "total": 10},
            {"date": "2026-10-11", "single_female": 1, "female": 4, "total": 3},
            {"date": "2026-10-10", "single_female": 1, "female": None, "total": 3},
            {"date": "2026-10-09", "single_female": 1.5, "female": 4, "total": 10},
        ],
    }
    dataset = raw_dataset_from_dict(payload)
    context = build_summary_context("weekly", dataset, {"days": {}})
    assert context is not None
    assert context.day_count == 1
    assert context.current[0].business_day == date(2026, 10, 14)
    assert context.current[0].female_value == 0
    assert context.coverage_current.raw_days == 1
    assert context.coverage_current.missing_days == 6
    _, fallback, _ = build_slack_payload(context, "週次サマリー")
    assert "未取得 6日" in fallback
    assert "比較データ不足" in fallback
    assert "未取得日は0人として集計しません" in fallback


def _paired_source_data(window=7):
    today = date(2027, 1, 1)
    days = [make_raw_entry(today - timedelta(days=i), 3, 3, 5) for i in range(2 * window)]
    return {
        "source_grid": True,
        "logical_today": today.isoformat(),
        "window_days": window,
        "days": days[:window],
        "previous_days": days[window:],
    }


@pytest.mark.parametrize("period,window", [("weekly", 7), ("monthly", 30)])
def test_source_grid_uses_direct_measurements_only_across_year_boundary(period, window):
    raw = _paired_source_data(window)
    missing = [raw[key].pop() for key in ("days", "previous_days")]
    history = {"days": {
        item["date"]: {"single": "9+", "female": "9+", "total": "20-29", "ratio": "80+%"}
        for item in missing
    }}
    dataset = raw_dataset_from_dict(raw)
    context = build_summary_context(period, dataset, history)
    assert context is not None and context.source_grid
    for coverage in (context.coverage_current, context.coverage_previous):
        assert coverage.raw_days == window - 1
        assert coverage.masked_days == 0
        assert coverage.missing_days == 1
    assert set(context.trend.values()) == {"unknown"}
    payload, fallback, _ = build_slack_payload(context, "サマリー")
    for text in (fallback, json.dumps(payload["blocks"], ensure_ascii=False)):
        assert "掲示板" in text and "「複数」は2人換算" in text and "来店実績" in text
        assert "複数のペアは2組換算" in text
        assert "履歴補完" not in text
        assert text.count("比較データ不足") == 1
    assert "source_grid" not in build_masked_summary(context, history_meta=history)
    raw["days"] = []
    assert build_summary_context(period, raw_dataset_from_dict(raw), history) is None


@pytest.mark.parametrize("window", ["days", "previous_days"])
@pytest.mark.parametrize("fill_history", [False, True])
def test_legacy_history_midpoints_and_missing_dates_cannot_drive_trends(window, fill_history):
    raw = _paired_source_data()
    del raw["source_grid"]
    removed = raw[window]
    raw[window] = removed[:1]
    # All days have the same underlying 37.5% ratio. Replacing one side with
    # the <40% midpoint would incorrectly manufacture a rise or decline.
    history = {"days": {
        item["date"]: {"single": "3-4", "female": "3-4", "total": "<10", "ratio": "<40%"}
        for item in removed[1:] if fill_history
    }}
    context = build_summary_context("weekly", raw_dataset_from_dict(raw), history)
    assert context is not None and not context.source_grid
    coverage = context.coverage_current if window == "days" else context.coverage_previous
    assert coverage.masked_days == (6 if fill_history else 0)
    assert coverage.missing_days == (0 if fill_history else 6)
    assert context.trend == {"female": "unknown", "ratio": "unknown", "single": "unknown"}
    assert build_masked_summary(context, history_meta=history)["trend"] == context.trend
    payload, fallback, _ = build_slack_payload(context, "週次サマリー")
    assert fallback.count("比較データ不足") == 1
    assert ("履歴補完 6日" in fallback) == fill_history
    assert "掲示板" not in payload["text"]


@pytest.mark.parametrize("source_grid", [False, True])
def test_complete_direct_windows_still_show_real_trends(source_grid):
    raw = _paired_source_data()
    raw["source_grid"] = source_grid
    same = build_summary_context("weekly", raw_dataset_from_dict(raw), {})
    assert same is not None and set(same.trend.values()) == {"flat"}
    for item in raw["days"]:
        item.update(female=4, single_female=2, male=4)
    context = build_summary_context("weekly", raw_dataset_from_dict(raw), {})
    assert context is not None
    assert context.trend == {"single": "down", "female": "up", "ratio": "up"}
    _, fallback, _ = build_slack_payload(context, "週次サマリー")
    assert "比較データ不足" not in fallback
    assert "単女減少 / 女増加 / 比率増加" in fallback


@pytest.mark.parametrize("period,window", [("weekly", 7), ("monthly", 30)])
@pytest.mark.parametrize("empty", ["days", "previous_days", "both"])
def test_empty_denominator_does_not_fabricate_ratio_or_hide_count_trends(period, window, empty):
    raw = _paired_source_data(window)
    for key in ("days", "previous_days"):
        if empty in (key, "both"):
            for item in raw[key]:
                item.update(single_female=0, female=0, male=0, total=0, ratio=0)
    dataset = raw_dataset_from_dict(raw)
    context = build_summary_context(period, dataset, {})
    assert context is not None
    assert context.coverage_current.observed_days == context.coverage_previous.observed_days == window
    assert context.coverage_current.missing_days == context.coverage_previous.missing_days == 0
    change = {"days": "down", "previous_days": "up", "both": "flat"}[empty]
    assert context.trend == {"single": change, "female": change, "ratio": "unknown"}
    current_days = window if empty == "previous_days" else 0
    previous_days = window if empty == "days" else 0
    masked = build_masked_summary(context, history_meta={})
    assert masked["status"] == "ok" and masked["day_count"] == window
    if not current_days:
        assert all(row.ratio is None for row in dataset.current)
        assert all(row.ratio_value is None for row in context.current)
        assert set(masked["stats"]["female"].values()) == {"0"}
        assert set(masked["stats"]["ratio"].values()) == {"-"}
        assert all(item["ratio"] == "-" for item in context.weekday_profile.values())
        assert context.top_days == masked["top_days"] == []
    payload, fallback, sections = build_slack_payload(context, "サマリー")
    for text in (fallback, json.dumps(payload["blocks"], ensure_ascii=False), json.dumps(sections, ensure_ascii=False)):
        assert f"比率の有効日数　今回 {current_days}日 / 前期 {previous_days}日" in text
        assert "比率不明" in text and "比較データ不足" not in text
        if not current_days:
            assert "比率を計算できる日がありません" in text
            assert "<40%" not in text


@pytest.mark.parametrize("period,window", [("weekly", 7), ("monthly", 30)])
def test_only_positive_denominators_contribute_to_ratio_including_real_zero_percent(period, window):
    raw = _paired_source_data(window)
    for item in raw["days"]:
        item.update(single_female=0, female=0, male=0, total=0)
    raw["days"][1].update(single_female=1, female=1, total=1)
    raw["days"][2].update(male=1, total=1)
    for item in raw["previous_days"]:
        item.update(single_female=1, female=1, male=1, total=2)
    context = build_summary_context(period, raw_dataset_from_dict(raw), {})
    assert context is not None
    assert context.stats["ratio"] == {"average": "50±", "median": "50±", "max": "80+%"}
    assert context.trend["ratio"] == "flat"
    assert [record.ratio_value for record in context.top_days] == [1.0, 0.0]
    assert context.weekday_profile[context.top_days[0].weekday]["ratio"] == "80+%"
    assert context.weekday_profile[context.top_days[1].weekday]["ratio"] == "<40%"
    assert context.weekday_profile[context.period_end.weekday()]["ratio"] == "-"
    payload, fallback, sections = build_slack_payload(context, "サマリー")
    for text in (fallback, json.dumps(payload["blocks"], ensure_ascii=False), json.dumps(sections, ensure_ascii=False)):
        assert f"比率の有効日数　今回 2日 / 前期 {window}日" in text
        assert "比率横ばい" in text and "比率不明" in text
