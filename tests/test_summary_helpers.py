from datetime import date

from src.public_summary import (
    CoverageWindow,
    RawDataset,
    SummaryContext,
    SummaryRecord,
    build_placeholder_summary_payload,
    build_slack_payload,
    build_summary_context,
    raw_dataset_from_dict,
)
from summarize import DailyRecord


def test_build_placeholder_summary_payload() -> None:
    payload, fallback, sections = build_placeholder_summary_payload(
        "Cheekschecker 週次サマリー",
        "No data for this period / 集計対象なし",
    )
    assert "blocks" in payload
    assert "Cheekschecker 週次サマリー" in fallback
    assert sections[0][0] == "最新観測"
    assert "0人や条件未達を示すものではありません" in payload["blocks"][1]["text"]["text"]


def test_build_slack_payload_includes_coverage_line() -> None:
    dataset = RawDataset(
        period_label="latest 7 days",
        window_days=7,
        logical_today=date(2025, 1, 21),
        current=[
            DailyRecord(
                business_day=date(2025, 1, 21),
                single_female=3,
                female=5,
                total=10,
                ratio=0.5,
            )
        ],
        previous=[],
    )
    history_meta = {
        "mask_level": 1,
        "days": {
            "2025-01-15": {"single": "3-4", "female": "5-6", "total": "10-19", "ratio": "50±"},
            "2025-01-16": {"single": "3-4", "female": "5-6", "total": "10-19", "ratio": "50±"},
            "2025-01-17": {"single": "3-4", "female": "5-6", "total": "10-19", "ratio": "50±"},
            "2025-01-18": {"single": "3-4", "female": "5-6", "total": "10-19", "ratio": "50±"},
            "2025-01-19": {"single": "3-4", "female": "5-6", "total": "10-19", "ratio": "50±"},
            "2025-01-20": {"single": "3-4", "female": "5-6", "total": "10-19", "ratio": "50±"},
        },
    }
    context = build_summary_context("weekly", dataset, history_meta)
    assert context is not None

    payload, fallback, sections = build_slack_payload(context, "週次サマリー")
    assert "データ充足" in fallback
    assert any(section[0] == "傾向・曜日・カバレッジ" for section in sections)
    assert "Top3 比率の高い観測日（概算）" in payload["blocks"][3]["text"]["text"]


def test_build_slack_payload_uses_june_first_not_stale_may_first() -> None:
    dataset = RawDataset(
        period_label="過去30日",
        window_days=30,
        logical_today=date(2026, 6, 1),
        current=[
            DailyRecord(
                business_day=date(2026, 5, 1),
                single_female=8,
                female=10,
                total=12,
                ratio=0.83,
            ),
            DailyRecord(
                business_day=date(2026, 6, 1),
                single_female=3,
                female=5,
                total=10,
                ratio=0.5,
            ),
        ],
        previous=[],
    )
    history_meta = {
        "mask_level": 1,
        "days": {
            "2026-05-01": {"single": "9+", "female": "9+", "total": "10-19", "ratio": "80+%"}
        },
    }

    context = build_summary_context("monthly", dataset, history_meta)
    assert context is not None
    assert context.period_start == date(2026, 5, 3)
    assert context.period_end == date(2026, 6, 1)
    assert all(record.business_day != date(2026, 5, 1) for record in context.current)

    payload, fallback, _ = build_slack_payload(
        context,
        "月次サマリー",
        logical_today=date(2026, 6, 1),
    )

    rendered = fallback + "\n" + str(payload["blocks"])
    assert "06/01(月)" in rendered
    assert "05/01(金)" not in rendered
    assert "1日(月)" not in rendered


def test_raw_dataset_from_dict_tolerates_missing_record_lists() -> None:
    dataset = raw_dataset_from_dict(
        {
            "period_label": "broken",
            "window_days": "bad",
            "logical_today": "2025-01-21",
            "days": None,
            "previous_days": {"not": "a-list"},
            "fetch_status": "Partial",
            "fetch_error": 42,
        }
    )

    assert dataset.current == []
    assert dataset.previous == []
    assert dataset.window_days == 0
    assert dataset.fetch_status == "partial"
    assert dataset.fetch_error == "42"


def test_build_summary_context_ignores_unavailable_source_even_with_rows() -> None:
    dataset = RawDataset(
        period_label="latest 7 days",
        window_days=7,
        logical_today=date(2025, 1, 21),
        current=[
            DailyRecord(
                business_day=date(2025, 1, 21),
                single_female=3,
                female=5,
                total=10,
                ratio=0.5,
            )
        ],
        previous=[],
        fetch_status="partial",
    )

    assert build_summary_context("weekly", dataset, {"mask_level": 1, "days": {}}) is None


def test_build_summary_context_tolerates_missing_history_meta() -> None:
    dataset = RawDataset(
        period_label="latest 7 days",
        window_days=7,
        logical_today=date(2025, 1, 21),
        current=[
            DailyRecord(
                business_day=date(2025, 1, 21),
                single_female=3,
                female=5,
                total=10,
                ratio=0.5,
            )
        ],
        previous=[],
    )

    context = build_summary_context("weekly", dataset, None)  # type: ignore[arg-type]

    assert context is not None
    assert context.coverage_current.raw_days == 1


def test_build_slack_payload_tolerates_partial_context_fields() -> None:
    target_day = date(2025, 1, 21)
    record = SummaryRecord(
        business_day=target_day,
        single_value=3.0,
        female_value=5.0,
        total_value=10.0,
        ratio_value=0.5,
        single_label="3-4",
        female_label="5-6",
        total_label="10-19",
        ratio_label="50±",
        source="raw",
    )
    context = SummaryContext(
        period_key="weekly",
        period_label="latest 7 days",
        period_start=target_day,
        period_end=target_day,
        current=[record],
        previous=[],
        coverage_current=CoverageWindow(
            target_days=7,
            observed_days=1,
            raw_days=1,
            masked_days=0,
            missing_days=6,
        ),
        coverage_previous=CoverageWindow(
            target_days=7,
            observed_days=0,
            raw_days=0,
            masked_days=0,
            missing_days=7,
        ),
        stats={},
        top_days=[record],
        weekday_profile={target_day.weekday(): {"single": "3-4"}},
        trend={"single": "sideways"},
    )

    payload, fallback, sections = build_slack_payload(context, "週次サマリー")

    assert payload["text"] == fallback
    assert "単女-" in fallback
    assert fallback.count("比較データ不足") == 1
    assert any(section[0] == "傾向・曜日・カバレッジ" for section in sections)


def test_build_slack_payload_uses_placeholder_for_empty_context() -> None:
    target_day = date(2025, 1, 21)
    context = SummaryContext(
        period_key="weekly",
        period_label="latest 7 days",
        period_start=target_day,
        period_end=target_day,
        current=[],
        previous=[],
        coverage_current=CoverageWindow(7, 0, 0, 0, 7),
        coverage_previous=CoverageWindow(7, 0, 0, 0, 7),
        stats={},
        top_days=[],
        weekday_profile={},
        trend={},
    )

    payload, fallback, sections = build_slack_payload(context, "週次サマリー")

    assert "集計対象なし" in fallback
    assert payload["blocks"][0]["type"] == "header"
    assert sections[0][0] == "最新観測"


def test_summary_actions_prioritize_calendar_and_explain_abbreviations(monkeypatch):
    from src.public_summary import _build_summary_actions_block

    monkeypatch.setenv("TARGET_URL", "https://example.com/calendar")
    actions = _build_summary_actions_block()["elements"]
    assert actions[0]["text"]["text"] == "カレンダーを開く"
    assert actions[0]["style"] == "primary"
    assert actions[0]["url"] == "https://example.com/calendar"
    assert len(actions) == 3


def test_source_grid_requires_explicit_boolean_true() -> None:
    for value in (None, 0, 1, "true", "false", False):
        assert raw_dataset_from_dict({"source_grid": value}).source_grid is False
    assert raw_dataset_from_dict({"source_grid": True}).source_grid is True


def test_unavailable_summary_has_one_explanation_without_raw_transport_details():
    payload, fallback, sections = build_placeholder_summary_payload(
        "Cheekschecker 週次サマリー",
        "source unavailable / 外部サイト取得失敗 (timeout at https://example.invalid/private)",
        source_unavailable=True,
    )
    assert payload["text"] == fallback
    assert len(payload["blocks"]) == 3
    assert payload["blocks"][-1]["type"] == "actions"
    for surface in (fallback, str(payload["blocks"]), str(sections)):
        assert surface.count("外部サイト取得失敗") == 1
        assert surface.count("未取得") == 1
        assert "0人や条件未達" in surface
        assert "timeout" not in surface
        assert "example.invalid/private" not in surface
        assert "Top3" not in surface
