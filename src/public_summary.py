"""Public-safe summary assembly shared by CLI entry points."""

from __future__ import annotations

import json
import logging
import math
import os
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from zoneinfo import ZoneInfo

from src.masking import DEFAULT_MASKING_CONFIG, MaskingConfig, ratio_band_label


LOGGER = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")

DOW_JP = ["月", "火", "水", "木", "金", "土", "日"]
DOW_ORDER = [0, 1, 2, 3, 4, 5, 6]
SUMMARY_MODES = {"weekly": 7, "monthly": 30}


@dataclass(frozen=True)
class DailyRecord:
    business_day: date
    single_female: int
    female: int
    total: int
    ratio: Optional[float]

    @property
    def weekday(self) -> int:
        return self.business_day.weekday()


@dataclass(frozen=True)
class RawDataset:
    period_label: str
    window_days: int
    logical_today: Optional[date]
    current: List[DailyRecord]
    previous: List[DailyRecord]
    fetch_status: str = "ok"
    fetch_error: Optional[str] = None
    source_grid: bool = False


@dataclass(frozen=True)
class CoverageWindow:
    target_days: int
    observed_days: int
    raw_days: int
    masked_days: int
    missing_days: int


@dataclass(frozen=True)
class SummaryRecord:
    business_day: date
    single_value: float
    female_value: float
    total_value: float
    ratio_value: Optional[float]
    single_label: str
    female_label: str
    total_label: str
    ratio_label: str
    source: str

    @property
    def weekday(self) -> int:
        return self.business_day.weekday()


@dataclass(frozen=True)
class SummaryContext:
    period_key: str
    period_label: str
    period_start: date
    period_end: date
    current: List[SummaryRecord]
    previous: List[SummaryRecord]
    coverage_current: CoverageWindow
    coverage_previous: CoverageWindow
    stats: Dict[str, Dict[str, str]]
    top_days: List[SummaryRecord]
    weekday_profile: Dict[int, Dict[str, str]]
    trend: Dict[str, str]
    source_grid: bool = False

    @property
    def day_count(self) -> int:
        return len(self.current)


def _parse_iso_date(value: Any) -> Optional[date]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=JST)
    else:
        parsed = parsed.astimezone(JST)
    return parsed.date()


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _coerce_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_display_text(value: Any, *, fallback: str = "-", max_length: int = 1200) -> str:
    if value is None:
        return fallback
    text = str(value).strip()
    if not text:
        return fallback
    text = "".join(ch for ch in text if ch in {"\n", "\t"} or ord(ch) >= 32)
    if len(text) <= max_length:
        return text
    return text[: max_length - 3] + "..."


def _record_items(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _daily_records(value: Any) -> List[DailyRecord]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, DailyRecord)]


def _summary_records(value: Any) -> List[SummaryRecord]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, SummaryRecord)]


def _fetch_status(value: Any) -> str:
    text = str(value or "ok").strip().lower()
    return text or "ok"


def _record_from_dict(data: Dict[str, Any]) -> Optional[DailyRecord]:
    business_day = _parse_iso_date(data.get("date"))
    if business_day is None:
        return None
    # A missing/invalid measurement is not an observed zero.
    counts = []
    for key in ("single_female", "female", "total"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number) or number < 0 or not number.is_integer():
            return None
        counts.append(int(number))
    single, female, total = counts
    if not single <= female <= total:
        return None
    # Zero people is a valid observation for counts, but 0/0 has no ratio.
    ratio = female / total if total else None
    return DailyRecord(
        business_day=business_day,
        single_female=single,
        female=female,
        total=total,
        ratio=ratio,
    )


def raw_dataset_from_dict(raw: Dict[str, Any]) -> RawDataset:
    if not isinstance(raw, dict):
        return RawDataset(period_label="", window_days=0, logical_today=None, current=[], previous=[])
    current = [_record_from_dict(item) for item in _record_items(raw.get("days"))]
    previous = [
        _record_from_dict(item)
        for item in _record_items(raw.get("previous_days"))
    ]
    return RawDataset(
        period_label=str(raw.get("period_label") or "").strip(),
        window_days=max(0, _coerce_int(raw.get("window_days"), 0)),
        logical_today=_parse_iso_date(raw.get("logical_today")),
        current=[item for item in current if item is not None],
        previous=[item for item in previous if item is not None],
        fetch_status=_fetch_status(raw.get("fetch_status")),
        fetch_error=str(raw.get("fetch_error") or "").strip() or None,
        source_grid=raw.get("source_grid") is True,
    )


def load_raw_dataset(path: Optional[Path]) -> RawDataset:
    if not path or not path.exists():
        LOGGER.warning("Raw dataset is missing: %s", path)
        return RawDataset(period_label="", window_days=0, logical_today=None, current=[], previous=[])
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        LOGGER.error("Failed to decode raw dataset %s: %s", path, exc)
        return RawDataset(period_label="", window_days=0, logical_today=None, current=[], previous=[])
    if not isinstance(raw, dict):
        LOGGER.warning("Raw dataset did not contain a JSON object: %s", path)
        return RawDataset(period_label="", window_days=0, logical_today=None, current=[], previous=[])
    return raw_dataset_from_dict(raw)


def _bin_value(value: float, bands: Sequence[Tuple[int, Optional[int], str]]) -> str:
    rounded = int(round(value))
    for low, high, label in bands:
        if high is None and rounded >= low:
            return label
        if high is not None and low <= rounded <= high:
            return label
    return bands[-1][2]


def _bin_ratio(value: float, bands: Sequence[Tuple[float, Optional[float], str]]) -> str:
    return ratio_band_label(value, bands)


def _mask_labels_for_raw(record: DailyRecord, config: MaskingConfig) -> Dict[str, str]:
    return {
        "single": _bin_value(float(record.single_female), config.count_bands),
        "female": _bin_value(float(record.female), config.count_bands),
        "total": _bin_value(float(record.total), config.total_bands),
        "ratio": (
            _bin_ratio(record.ratio, config.ratio_bands)
            if record.total > 0 and record.ratio is not None else "-"
        ),
    }


def _band_midpoint(low: int | float, high: Optional[int | float]) -> float:
    if high is None:
        if isinstance(low, float):
            return min(1.0, float(low) + 0.05)
        return float(low + max(1, round(low * 0.2)))
    return (float(low) + float(high)) / 2.0


def _label_to_midpoint(
    label: str,
    bands: Sequence[Tuple[int | float, Optional[int | float], str]],
) -> Optional[float]:
    for low, high, candidate in bands:
        if candidate == label:
            return _band_midpoint(low, high)
    return None


def _summary_record_from_raw(record: DailyRecord, config: MaskingConfig) -> SummaryRecord:
    labels = _mask_labels_for_raw(record, config)
    return SummaryRecord(
        business_day=record.business_day,
        single_value=float(record.single_female),
        female_value=float(record.female),
        total_value=float(record.total),
        ratio_value=record.ratio if record.total > 0 else None,
        single_label=labels["single"],
        female_label=labels["female"],
        total_label=labels["total"],
        ratio_label=labels["ratio"],
        source="raw",
    )


def _summary_record_from_masked(
    target_day: date,
    masked: Dict[str, Any],
    config: MaskingConfig,
) -> Optional[SummaryRecord]:
    single_label = str(masked.get("single") or "")
    female_label = str(masked.get("female") or "")
    total_label = str(masked.get("total") or "")
    ratio_label = str(masked.get("ratio") or "")
    single_value = _label_to_midpoint(single_label, config.count_bands)
    female_value = _label_to_midpoint(female_label, config.count_bands)
    total_value = _label_to_midpoint(total_label, config.total_bands)
    ratio_value = _label_to_midpoint(ratio_label, config.ratio_bands)
    if None in {single_value, female_value, total_value, ratio_value}:
        return None
    return SummaryRecord(
        business_day=target_day,
        single_value=float(single_value),
        female_value=float(female_value),
        total_value=float(total_value),
        ratio_value=float(ratio_value),
        single_label=single_label,
        female_label=female_label,
        total_label=total_label,
        ratio_label=ratio_label,
        source="masked",
    )


def _build_window_records(
    target_days: Sequence[date],
    raw_records: Sequence[DailyRecord],
    history_days: Dict[str, Any],
    config: MaskingConfig,
) -> Tuple[List[SummaryRecord], CoverageWindow]:
    raw_map = {record.business_day: record for record in raw_records}
    summary_records: List[SummaryRecord] = []
    raw_days = 0
    masked_days = 0
    missing_days = 0

    for target_day in target_days:
        raw_record = raw_map.get(target_day)
        if raw_record is not None:
            summary_records.append(_summary_record_from_raw(raw_record, config))
            raw_days += 1
            continue

        masked_value = history_days.get(target_day.isoformat())
        if isinstance(masked_value, dict):
            masked_record = _summary_record_from_masked(target_day, masked_value, config)
            if masked_record is not None:
                summary_records.append(masked_record)
                masked_days += 1
                continue

        missing_days += 1

    return summary_records, CoverageWindow(
        target_days=len(target_days),
        observed_days=len(summary_records),
        raw_days=raw_days,
        masked_days=masked_days,
        missing_days=missing_days,
    )


def _target_days(logical_today: date, window_days: int) -> Tuple[List[date], List[date]]:
    current_start = logical_today - timedelta(days=window_days - 1)
    previous_start = current_start - timedelta(days=window_days)
    previous_end = current_start - timedelta(days=1)
    current_days = [
        current_start + timedelta(days=index)
        for index in range(window_days)
    ]
    previous_days = [
        previous_start + timedelta(days=index)
        for index in range((previous_end - previous_start).days + 1)
    ]
    return current_days, previous_days


def _safe_mean(values: Sequence[float]) -> Optional[float]:
    return statistics.mean(values) if values else None


def _safe_median(values: Sequence[float]) -> Optional[float]:
    return statistics.median(values) if values else None


def _safe_max(values: Sequence[float]) -> Optional[float]:
    return max(values) if values else None


def _label_stat_bundle(
    records: Sequence[SummaryRecord],
    value_getter: Callable[[SummaryRecord], Optional[float]],
    band_getter: Callable[[float], str],
) -> Dict[str, str]:
    values = [value for record in records if (value := value_getter(record)) is not None]
    average = _safe_mean(values)
    median = _safe_median(values)
    maximum = _safe_max(values)
    return {
        "average": "-" if average is None else band_getter(average),
        "median": "-" if median is None else band_getter(median),
        "max": "-" if maximum is None else band_getter(maximum),
    }


def _calc_stats(records: Sequence[SummaryRecord], config: MaskingConfig) -> Dict[str, Dict[str, str]]:
    return {
        "single": _label_stat_bundle(
            records,
            lambda record: record.single_value,
            lambda value: _bin_value(value, config.count_bands),
        ),
        "female": _label_stat_bundle(
            records,
            lambda record: record.female_value,
            lambda value: _bin_value(value, config.count_bands),
        ),
        "total": _label_stat_bundle(
            records,
            lambda record: record.total_value,
            lambda value: _bin_value(value, config.total_bands),
        ),
        "ratio": _label_stat_bundle(
            records,
            lambda record: record.ratio_value,
            lambda value: _bin_ratio(value, config.ratio_bands),
        ),
    }


def _calc_top_days(records: Sequence[SummaryRecord], limit: int = 3) -> List[SummaryRecord]:
    ordered = sorted(
        (record for record in records if record.ratio_value is not None),
        key=lambda record: (
            record.ratio_value or 0.0,
            record.single_value,
            record.female_value,
            record.total_value,
            record.business_day.toordinal(),
        ),
        reverse=True,
    )
    return ordered[:limit]


def _ratio_values(records: Sequence[SummaryRecord]) -> List[float]:
    return [record.ratio_value for record in records if record.ratio_value is not None]


def _calc_weekday_profile(
    records: Sequence[SummaryRecord],
    config: MaskingConfig,
) -> Dict[int, Dict[str, str]]:
    buckets: Dict[int, List[SummaryRecord]] = {}
    for record in records:
        buckets.setdefault(record.weekday, []).append(record)
    profile: Dict[int, Dict[str, str]] = {}
    for weekday, items in buckets.items():
        ratio = _safe_mean(_ratio_values(items))
        profile[weekday] = {
            "single": _bin_value(_safe_mean([item.single_value for item in items]) or 0, config.count_bands),
            "female": _bin_value(_safe_mean([item.female_value for item in items]) or 0, config.count_bands),
            "total": _bin_value(_safe_mean([item.total_value for item in items]) or 0, config.total_bands),
            "ratio": _bin_ratio(ratio, config.ratio_bands) if ratio is not None else "-",
        }
    return profile


def _trend_direction(current_avg: Optional[float], previous_avg: Optional[float], *, ratio: bool = False) -> str:
    if current_avg is None or previous_avg is None:
        return "unknown"
    threshold = 0.03 if ratio else 0.5
    diff = current_avg - previous_avg
    if diff > threshold:
        return "up"
    if diff < -threshold:
        return "down"
    return "flat"


def _calc_trend(
    current: Sequence[SummaryRecord],
    previous: Sequence[SummaryRecord],
) -> Dict[str, str]:
    current_single = _safe_mean([record.single_value for record in current])
    previous_single = _safe_mean([record.single_value for record in previous])
    current_female = _safe_mean([record.female_value for record in current])
    previous_female = _safe_mean([record.female_value for record in previous])
    current_ratio = _safe_mean(_ratio_values(current))
    previous_ratio = _safe_mean(_ratio_values(previous))
    return {
        "single": _trend_direction(current_single, previous_single),
        "female": _trend_direction(current_female, previous_female),
        "ratio": _trend_direction(current_ratio, previous_ratio, ratio=True),
    }


def build_summary_context(
    period_key: str,
    dataset: RawDataset,
    history_meta: Dict[str, Any],
    *,
    masking_config: MaskingConfig = DEFAULT_MASKING_CONFIG,
) -> Optional[SummaryContext]:
    if _fetch_status(dataset.fetch_status) != "ok":
        return None

    default_window_days = SUMMARY_MODES.get(period_key, 7)
    parsed_window_days = _coerce_int(dataset.window_days, default_window_days)
    window_days = parsed_window_days if parsed_window_days > 0 else default_window_days
    raw_days = _daily_records(dataset.current)
    logical_today = dataset.logical_today
    if logical_today is None and raw_days:
        logical_today = max(record.business_day for record in raw_days)
    if logical_today is None:
        return None

    current_days, previous_days = _target_days(logical_today, window_days)
    if not isinstance(history_meta, dict):
        history_meta = {}
    # Monthly source grids and the older history use different counting rules.
    # Missing dates must stay missing, even if the archive contains labels.
    history_days = {} if dataset.source_grid else history_meta.get("days", {})
    if not isinstance(history_days, dict):
        history_days = {}

    current_records, coverage_current = _build_window_records(
        current_days, raw_days, history_days, masking_config
    )
    previous_records, coverage_previous = _build_window_records(
        previous_days,
        _daily_records(dataset.previous),
        history_days,
        masking_config,
    )
    if not current_records:
        return None

    stats = _calc_stats(current_records, masking_config)
    top_days = _calc_top_days(current_records)
    weekday_profile = _calc_weekday_profile(current_records, masking_config)
    # Comparing an exact daily ratio to a band midpoint can invent a trend.
    # Compare only matching, complete windows of directly observed dates.
    if all(w.raw_days == w.target_days for w in (coverage_current, coverage_previous)):
        trend = _calc_trend(current_records, previous_records)
    else:
        trend = {metric: "unknown" for metric in ("single", "female", "ratio")}
    period_label = dataset.period_label or ("過去7日" if window_days == 7 else "過去30日")

    return SummaryContext(
        period_key=period_key,
        period_label=period_label,
        period_start=current_days[0],
        period_end=current_days[-1],
        current=current_records,
        previous=previous_records,
        coverage_current=coverage_current,
        coverage_previous=coverage_previous,
        stats=stats,
        top_days=top_days,
        weekday_profile=weekday_profile,
        trend=trend,
        source_grid=dataset.source_grid,
    )


def _weekday_label(weekday: int) -> str:
    if 0 <= weekday < len(DOW_JP):
        return DOW_JP[weekday]
    return "?"


def _format_date_range(start: date, end: date) -> str:
    start_label = f"{start.month:02d}/{start.day:02d}({_weekday_label(start.weekday())})"
    end_label = f"{end.month:02d}/{end.day:02d}({_weekday_label(end.weekday())})"
    return f"{start_label}〜{end_label}"


def _format_latest_field(latest: SummaryRecord) -> List[str]:
    latest_label = f"{latest.business_day.month:02d}/{latest.business_day.day:02d}({_weekday_label(latest.weekday)})"
    source_label = "今回の取得" if latest.source == "raw" else "保存履歴から補完"
    ratio = latest.ratio_label if latest.ratio_value is not None else "不明"
    return [
        latest_label,
        f"単女{latest.single_label} 女{latest.female_label}/全{latest.total_label}",
        f"比率{ratio} ({source_label})",
    ]


def _format_representation_field(stats: Dict[str, Dict[str, str]]) -> List[str]:
    if not isinstance(stats, dict):
        stats = {}

    def stat(metric: str, key: str) -> str:
        metric_stats = stats.get(metric)
        if not isinstance(metric_stats, dict):
            return "-"
        label = _safe_display_text(metric_stats.get(key), fallback="-", max_length=80)
        return "不明" if metric == "ratio" and label == "-" else label

    return [
        f"平均帯域 単女{stat('single', 'average')} 女{stat('female', 'average')} 比率{stat('ratio', 'average')}",
        f"中央値帯域 単女{stat('single', 'median')} 女{stat('female', 'median')} 比率{stat('ratio', 'median')}",
        f"最大帯域 単女{stat('single', 'max')} 女{stat('female', 'max')} 比率{stat('ratio', 'max')}",
    ]


def _format_day(record: SummaryRecord) -> str:
    return f"{record.business_day.month:02d}/{record.business_day.day:02d}({_weekday_label(record.weekday)})"


def _format_top_days_section(top_days: Sequence[SummaryRecord]) -> List[str]:
    if not top_days:
        return ["• 比率を計算できる日がありません。"]
    return [
        f"• {_format_day(record)} 単女{record.single_label} 女{record.female_label}/全{record.total_label} ({record.ratio_label})"
        for record in top_days
    ]


def _format_trend_value(direction: str) -> str:
    return {
        "up": "増加",
        "down": "減少",
        "flat": "横ばい",
        "unknown": "比較データ不足"
    }.get(direction, "比較データ不足")


def _format_weekday_profile_line(weekday_profile: Dict[int, Dict[str, str]]) -> str:
    if not isinstance(weekday_profile, dict):
        return "• 曜日: データ不足"
    parts: List[str] = []
    for weekday in DOW_ORDER:
        if weekday not in weekday_profile:
            continue
        profile = weekday_profile[weekday]
        if not isinstance(profile, dict):
            continue
        ratio = _safe_display_text(profile.get("ratio"), max_length=80)
        if ratio == "-":
            ratio = "比率不明"
        parts.append(
            f"{_weekday_label(weekday)} 単{_safe_display_text(profile.get('single'), max_length=80)} "
            f"女{_safe_display_text(profile.get('female'), max_length=80)} "
            f"({ratio})"
        )
    return "• 曜日: " + (" / ".join(parts) if parts else "データ不足")


def _coverage_line(current: CoverageWindow, previous: CoverageWindow) -> str:
    def count(window: Any, name: str) -> int:
        try:
            return max(0, int(getattr(window, name, 0)))
        except (TypeError, ValueError):
            return 0

    def describe(label: str, window: CoverageWindow) -> str:
        detail = []
        if count(window, "masked_days"):
            detail.append(f"履歴補完 {count(window, 'masked_days')}日")
        if count(window, "missing_days"):
            detail.append(f"未取得 {count(window, 'missing_days')}日")
        suffix = f"（{'・'.join(detail)}）" if detail else ""
        return f"{label} {count(window, 'observed_days')}/{count(window, 'target_days')}日{suffix}"

    return f"• データ充足: {describe('今回', current)} / {describe('前期', previous)}"


def _build_summary_actions_block() -> Dict[str, Any]:
    repo = os.getenv("GITHUB_REPOSITORY", "wadansyaku/cheekschecker")
    branch = os.getenv("GITHUB_REF_NAME", "main")
    base_url = f"https://raw.githubusercontent.com/{repo}/{branch}"
    return {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "カレンダーを開く"},
                "url": os.getenv("TARGET_URL", "http://cheeks.nagoya/yoyaku.shtml"),
                "style": "primary",
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "公開用の観測履歴を確認"},
                "url": f"{base_url}/history_masked.json",
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "公開用の集計結果を確認"},
                "url": f"{base_url}/summary_masked.json",
            },
        ],
    }


def build_slack_payload(
    context: SummaryContext,
    title: str,
    *,
    logical_today: Optional[date] = None,
) -> Tuple[Dict[str, Any], str, List[Tuple[str, List[str]]]]:
    full_title = title if title.startswith("Cheekschecker") else f"Cheekschecker {title}"
    current_records = _summary_records(context.current)
    if not current_records:
        return build_placeholder_summary_payload(
            full_title,
            "No data for this period / 集計対象なし",
        )
    logical_ref = logical_today or context.period_end
    today_entry = next((record for record in current_records if record.business_day == logical_ref), None)
    latest = today_entry or max(current_records, key=lambda record: record.business_day)
    latest_lines = _format_latest_field(latest)
    stats_lines = _format_representation_field(context.stats)
    top_records = _summary_records(context.top_days) or _calc_top_days(current_records)
    top_lines = _format_top_days_section(top_records)
    trend = context.trend if isinstance(context.trend, dict) else {}
    if any(trend.get(key) not in ("up", "down", "flat") for key in ("single", "female")):
        trend_line = "• 比較データ不足。両期間の全日分を取得できたときに傾向を表示します。"
    else:
        ratio_trend = trend.get("ratio", "unknown")
        ratio_label = "不明" if ratio_trend == "unknown" else _format_trend_value(ratio_trend)
        trend_line = (
            "• 前期比: "
            f"単女{_format_trend_value(trend['single'])} / "
            f"女{_format_trend_value(trend['female'])} / "
            f"比率{ratio_label}"
        )
    weekday_line = _format_weekday_profile_line(context.weekday_profile)
    coverage_line = _coverage_line(context.coverage_current, context.coverage_previous)
    ratio_days = len(_ratio_values(current_records))
    previous_ratio_days = len(_ratio_values(_summary_records(context.previous)))
    ratio_coverage = (
        f"比率の有効日数　今回 {ratio_days}日 / 前期 {previous_ratio_days}日"
        "（合計0人の日は比率の集計から除外）"
    )
    notes = []
    if context.source_grid:
        notes.append("掲示板の掲載内容から推計しました。「複数」は2人換算、複数のペアは2組換算です。来店実績は不明です。")
    notes.append("人数・比率は範囲で示した概算です。未取得日は0人として集計しません。単女=単独女性、女=女性、全=合計。")
    context_elements = [
        {"type": "mrkdwn", "text": f"対象期間: {_format_date_range(context.period_start, context.period_end)}"},
        *({"type": "plain_text", "text": note} for note in notes),
    ]

    slack_blocks: List[Dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": full_title, "emoji": False}},
        {"type": "context", "elements": context_elements},
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": "*最新観測*\n" + "\n".join(latest_lines)},
                {"type": "mrkdwn", "text": "*期間帯域*\n" + "\n".join(stats_lines)},
            ],
        },
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Top3 比率の高い観測日（概算）*\n" + "\n".join(top_lines)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": trend_line}},
        {"type": "section", "text": {"type": "mrkdwn", "text": weekday_line}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"{coverage_line}\n• {ratio_coverage}"}},
        _build_summary_actions_block(),
    ]

    fallback_lines = [
        full_title,
        f"期間: {_format_date_range(context.period_start, context.period_end)}",
        *notes,
        "",
        "【最新観測】",
        *latest_lines,
        "",
        "【期間帯域】",
        *stats_lines,
        "",
        "【Top3】",
        *top_lines,
        "",
        trend_line,
        weekday_line,
        coverage_line,
        ratio_coverage,
    ]
    fallback_text = "\n".join(fallback_lines)
    step_sections = [
        ("最新観測", latest_lines),
        ("期間帯域", stats_lines),
        ("Top3", top_lines),
        ("傾向・曜日・カバレッジ", [trend_line, weekday_line, coverage_line, ratio_coverage]),
    ]
    return {"text": fallback_text, "blocks": slack_blocks, "unfurl_links": False, "unfurl_media": False}, fallback_text, step_sections


def build_placeholder_summary_payload(
    title: str,
    message: str,
    *,
    source_unavailable: bool = False,
) -> Tuple[Dict[str, Any], str, List[Tuple[str, List[str]]]]:
    title = _safe_display_text(title, fallback="Cheekschecker Summary", max_length=145)
    if source_unavailable:
        # Do not forward transport details or URLs from the raw failure marker.
        state_label = "未取得"
        message = "外部サイト取得失敗"
    else:
        state_label = "観測なし"
        message = _safe_display_text(message, fallback="集計対象なし")
        if message == "No data for this period / 集計対象なし":
            message = "集計対象なし"
    explanation = "0人や条件未達を示すものではありません。最新状況はカレンダーで確認してください。"
    heading = f"{title}｜{state_label}"
    fallback = f"{heading}\n{message}。{explanation}"
    sections = [("最新観測", [state_label, message, explanation])]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": heading, "emoji": False}},
        {"type": "section", "text": {"type": "plain_text", "text": f"{message}。{explanation}"}},
        _build_summary_actions_block(),
    ]
    return {
        "text": fallback, "blocks": blocks, "unfurl_links": False, "unfurl_media": False,
    }, fallback, sections


def build_masked_summary(
    context: Optional[SummaryContext],
    *,
    history_meta: Dict[str, Any],
    status: str = "no-data",
) -> Dict[str, Any]:
    if not isinstance(history_meta, dict):
        history_meta = {}
    payload: Dict[str, Any] = {
        "generated_at": datetime.now(tz=JST).isoformat(),
        "mask_level": history_meta.get("mask_level", 1),
        "mode": "public-safe",
    }
    if context is None:
        if status not in {"no-data", "source-unavailable"}:
            status = "no-data"
        payload.update(
            {
                "status": status,
                "coverage": {
                    "current": {
                        "target_days": 0,
                        "observed_days": 0,
                        "raw_days": 0,
                        "masked_days": 0,
                        "missing_days": 0,
                    },
                    "previous": {
                        "target_days": 0,
                        "observed_days": 0,
                        "raw_days": 0,
                        "masked_days": 0,
                        "missing_days": 0,
                    },
                },
            }
        )
        return payload

    payload.update(
        {
            "status": "ok",
            "period_start": context.period_start.isoformat(),
            "period_end": context.period_end.isoformat(),
            "day_count": context.day_count,
            "stats": context.stats,
            "top_days": [
                {
                    "label": _format_day(record),
                    "single": record.single_label,
                    "female": record.female_label,
                    "total": record.total_label,
                    "ratio": record.ratio_label,
                    "source": record.source,
                }
                for record in context.top_days
            ],
            "trend": context.trend,
            "weekday_profile": {
                _weekday_label(weekday): profile
                for weekday, profile in sorted(context.weekday_profile.items())
            },
            "coverage": {
                "current": {
                    "target_days": context.coverage_current.target_days,
                    "observed_days": context.coverage_current.observed_days,
                    "raw_days": context.coverage_current.raw_days,
                    "masked_days": context.coverage_current.masked_days,
                    "missing_days": context.coverage_current.missing_days,
                },
                "previous": {
                    "target_days": context.coverage_previous.target_days,
                    "observed_days": context.coverage_previous.observed_days,
                    "raw_days": context.coverage_previous.raw_days,
                    "masked_days": context.coverage_previous.masked_days,
                    "missing_days": context.coverage_previous.missing_days,
                },
            },
        }
    )
    return payload


__all__ = [
    "CoverageWindow",
    "DailyRecord",
    "JST",
    "RawDataset",
    "SummaryContext",
    "build_masked_summary",
    "build_placeholder_summary_payload",
    "build_slack_payload",
    "build_summary_context",
    "load_raw_dataset",
    "raw_dataset_from_dict",
]
