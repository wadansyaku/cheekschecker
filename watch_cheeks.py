#!/usr/bin/env python3
"""Cheeks calendar monitor with privacy-aware summaries and Slack notifications.

This module provides two entry points:

* ``monitor`` (default) fetches the reservation calendar, detects qualifying days
  for the current and future business days, and sends Slack notifications while
  persisting state for stage transitions.
* ``summary`` aggregates trailing statistics (weekly/monthly) and posts masked
  history information plus trend analysis to Slack.

Public operation requirements are addressed via masking levels, robots.txt
compliance, and privacy-conscious artifact generation.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from copy import deepcopy
from fnmatch import fnmatchcase
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests
from playwright.async_api import async_playwright

from src.calendar_parser import (
    business_dow_label as _business_dow_label,
    infer_entry_date,
    parse_day_entries as _parse_day_entries,
)
from src.calendar_grid import GridError, parse_grid
from src.calendar_source import FRAME, fetch_grid, is_grid_source, month_starts
from src.domain import DOW_EN, DOW_JP, DailyEntry, JST
from src.logging_config import configure_logging, get_logger
from src.masking import (
    DEFAULT_MASKING_CONFIG,
    CountBand,
    MaskingConfig,
    RatioBand,
    load_masking_config,
    ratio_band_label,
)
from src.notifications import (
    append_step_summary as _append_step_summary,
    send_slack_message as _send_slack_message,
)
from src.notification_state import evaluate_stage_transition
from src import public_state
from src import public_summary

# Initialize structured logging
configure_logging(debug=bool(int(os.getenv("DEBUG_LOG", "0"))))
LOGGER = get_logger(__name__)

MONITOR_STATE_PATH = public_state.MONITOR_STATE_PATH
LEGACY_STATE_PATH = public_state.LEGACY_STATE_PATH
HISTORY_MASKED_PATH = public_state.HISTORY_MASKED_PATH

STEP_SUMMARY_TITLE_MONITOR = "Cheeks Monitor"
STEP_SUMMARY_TITLES = {
    7: "Cheeks Weekly Summary",
    30: "Cheeks Monthly Summary",
}

DEFAULT_ROLLOVER_HOURS = {"Sun": 2, "Mon": 0, "Tue": 5, "Wed": 5, "Thu": 5, "Fri": 6, "Sat": 6}
DEFAULT_COOLDOWN_MINUTES = 180
DEFAULT_BONUS_SINGLE_DELTA = 2
DEFAULT_BONUS_RATIO_THRESHOLD = 0.50
DEFAULT_NOTIFY_FROM_TODAY = 1
DEFAULT_MASK_LEVEL = 1
DEFAULT_HEAD_SKIP_MAX_AGE_MINUTES = 180
DEFAULT_WARNING_THROTTLE_MINUTES = 180
MONITOR_FETCH_FAILURE_WARNING_KEY = "monitor_fetch_failure"
FETCH_UNAVAILABLE_WARNING_CATEGORY = "fetch_unavailable"

DEFAULT_TARGET_URL = "http://cheeks.nagoya/yoyaku.shtml"
DEFAULT_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
DEFAULT_USER_AGENT_ID = "CheekscheckerBot/1.0"

MASK_COUNT_BANDS: list[CountBand] = list(DEFAULT_MASKING_CONFIG.count_bands)
MASK_TOTAL_BANDS: list[CountBand] = list(DEFAULT_MASKING_CONFIG.total_bands)
MASK_RATIO_BANDS: list[RatioBand] = list(DEFAULT_MASKING_CONFIG.ratio_bands)
MASK_LEVEL2_WORDS = {
    key: list(words) for key, words in DEFAULT_MASKING_CONFIG.level2_words.items()
}


@dataclass(frozen=True)
class Settings:
    target_url: str
    slack_webhook_url: Optional[str]
    female_min: int
    female_ratio_min: float
    min_total: Optional[int]
    exclude_keywords: Tuple[str, ...]
    include_dow: Tuple[str, ...]
    notify_mode: str
    ping_channel: bool
    cooldown_minutes: int
    bonus_single_delta: int
    bonus_ratio_threshold: float
    ignore_older_than: int
    notify_from_today: int
    rollover_hours: Dict[str, int]
    mask_level: int
    robots_enforce: bool
    ua_contact: Optional[str]
    allow_fetch_failure: bool
    head_skip_max_age_minutes: int
    warning_throttle_minutes: int = DEFAULT_WARNING_THROTTLE_MINUTES
    masking_config: MaskingConfig = field(default=DEFAULT_MASKING_CONFIG)


class CalendarFetchError(RuntimeError):
    """A fetch or validation failed. Do not advance the observation clock."""

    category = FETCH_UNAVAILABLE_WARNING_CATEGORY


class CalendarPolicyUnavailable(CalendarFetchError):
    category = "policy_unavailable"


class CalendarPolicyDenied(CalendarFetchError):
    category = "policy_denied"


class CalendarValidationError(CalendarFetchError):
    category = "calendar_invalid"


@dataclass
class SummaryBundle:
    period_label: str
    period_days: List[DailyEntry]
    previous_days: List[DailyEntry]




def append_step_summary(title: str, sections: Sequence[Tuple[str, Sequence[str]]], fallback: str) -> None:
    _append_step_summary(
        title,
        sections,
        fallback,
        empty_fallback="該当なし",
        logger=LOGGER,
    )


def _parse_keywords(raw: str) -> Tuple[str, ...]:
    return tuple(part.strip().lower() for part in raw.split(",") if part.strip())


def _normalise_dow(values: Iterable[str]) -> Tuple[str, ...]:
    mapping = {d.lower(): d for d in DOW_EN}
    normalised: List[str] = []
    for value in values:
        lowered = value.strip().lower()
        if not lowered:
            continue
        if lowered not in mapping:
            LOGGER.warning("Unknown INCLUDE_DOW value: %s", value)
            continue
        normalised.append(mapping[lowered])
    return tuple(normalised)


def _parse_int(value: Optional[str], default: int, *, floor: int = 0) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
        return max(floor, parsed)
    except (TypeError, ValueError):
        LOGGER.warning("Failed to parse integer env=%s; using default=%s", value, default)
        return default


def _parse_float(value: Optional[str], default: float) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        LOGGER.warning("Failed to parse float env=%s; using default=%s", value, default)
        return default


def _parse_min_total(value: Optional[str]) -> Optional[int]:
    if value is None or value.strip() == "":
        return None
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else None
    except ValueError:
        LOGGER.warning("Invalid MIN_TOTAL value=%s", value)
        return None


def _parse_rollover_hours(raw: Optional[str]) -> Dict[str, int]:
    if not raw:
        return dict(DEFAULT_ROLLOVER_HOURS)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        LOGGER.warning("Failed to parse ROLLOVER_HOURS_JSON=%s (%s)", raw, exc)
        return dict(DEFAULT_ROLLOVER_HOURS)
    merged = dict(DEFAULT_ROLLOVER_HOURS)
    for key, value in data.items():
        if key not in DOW_EN:
            LOGGER.warning("Unknown rollover key=%s", key)
            continue
        try:
            merged[key] = max(0, int(value))
        except (TypeError, ValueError):
            LOGGER.warning("Invalid rollover hour for %s: %s", key, value)
    return merged


def _settings_for_log(settings: Settings) -> Dict[str, Any]:
    payload: Dict[str, Any] = {}
    for item in fields(settings):
        value = getattr(settings, item.name)
        if item.name == "slack_webhook_url":
            payload[item.name] = "<set>" if value else None
        elif item.name == "masking_config":
            payload[item.name] = "<custom>" if value != DEFAULT_MASKING_CONFIG else "<default>"
        else:
            payload[item.name] = value
    return payload


def load_settings() -> Settings:
    target_url = os.getenv("TARGET_URL", DEFAULT_TARGET_URL)
    slack_webhook = os.getenv("SLACK_WEBHOOK_URL")
    female_min = _parse_int(os.getenv("FEMALE_MIN"), 3)
    female_ratio_min = _parse_float(os.getenv("FEMALE_RATIO_MIN"), 0.3)
    min_total = _parse_min_total(os.getenv("MIN_TOTAL"))
    exclude_keywords = _parse_keywords(os.getenv("EXCLUDE_KEYWORDS", ""))
    include_dow = _normalise_dow(os.getenv("INCLUDE_DOW", "").split(","))
    notify_mode = os.getenv("NOTIFY_MODE", "newly").strip().lower()
    if notify_mode not in {"newly", "changed"}:
        LOGGER.warning("Unsupported NOTIFY_MODE=%s; falling back to newly", notify_mode)
        notify_mode = "newly"
    if notify_mode == "changed":
        LOGGER.warning(
            "NOTIFY_MODE=changed is not guaranteed in public-safe persisted state; scheduled workflows should use newly"
        )
    ping_channel = os.getenv("PING_CHANNEL", "1").strip() not in {"0", "false", "False"}
    cooldown_minutes = _parse_int(os.getenv("COOLDOWN_MINUTES"), DEFAULT_COOLDOWN_MINUTES)
    bonus_single_delta = _parse_int(os.getenv("BONUS_SINGLE_DELTA"), DEFAULT_BONUS_SINGLE_DELTA)
    bonus_ratio_threshold = _parse_float(os.getenv("BONUS_RATIO_THRESHOLD"), DEFAULT_BONUS_RATIO_THRESHOLD)
    ignore_older_than = _parse_int(os.getenv("IGNORE_OLDER_THAN"), 1)
    notify_from_today = _parse_int(os.getenv("NOTIFY_FROM_TODAY"), DEFAULT_NOTIFY_FROM_TODAY)
    rollover_hours = _parse_rollover_hours(os.getenv("ROLLOVER_HOURS_JSON"))
    mask_level = _parse_int(os.getenv("MASK_LEVEL"), DEFAULT_MASK_LEVEL)
    robots_enforce = os.getenv("ROBOTS_ENFORCE", "0") in {"1", "true", "True"}
    ua_contact = os.getenv("UA_CONTACT")
    allow_fetch_failure = os.getenv("ALLOW_FETCH_FAILURE", "0") in {"1", "true", "True"}
    head_skip_max_age_minutes = _parse_int(
        os.getenv("HEAD_SKIP_MAX_AGE_MINUTES"),
        DEFAULT_HEAD_SKIP_MAX_AGE_MINUTES,
    )
    warning_throttle_minutes = _parse_int(
        os.getenv("WARNING_THROTTLE_MINUTES"),
        DEFAULT_WARNING_THROTTLE_MINUTES,
    )
    mask_config_path = os.getenv("MASK_CONFIG_PATH")
    masking_config = load_masking_config(mask_config_path)

    settings = Settings(
        target_url=target_url,
        slack_webhook_url=slack_webhook,
        female_min=female_min,
        female_ratio_min=female_ratio_min,
        min_total=min_total,
        exclude_keywords=exclude_keywords,
        include_dow=include_dow,
        notify_mode=notify_mode,
        ping_channel=ping_channel,
        cooldown_minutes=cooldown_minutes,
        bonus_single_delta=bonus_single_delta,
        bonus_ratio_threshold=bonus_ratio_threshold,
        ignore_older_than=ignore_older_than,
        notify_from_today=notify_from_today,
        rollover_hours=rollover_hours,
        mask_level=mask_level,
        robots_enforce=robots_enforce,
        ua_contact=ua_contact,
        allow_fetch_failure=allow_fetch_failure,
        head_skip_max_age_minutes=head_skip_max_age_minutes,
        warning_throttle_minutes=warning_throttle_minutes,
        masking_config=masking_config,
    )
    LOGGER.debug("Loaded settings: %s", _settings_for_log(settings))
    return settings


def derive_business_day(now: datetime, rollover_hours: Dict[str, int]) -> date:
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    else:
        now = now.astimezone(JST)
    dow_label = DOW_EN[(now.weekday() + 1) % 7]
    cutoff = rollover_hours.get(dow_label, 0)
    if now.hour < cutoff:
        business_day = (now - timedelta(days=1)).date()
    else:
        business_day = now.date()
    LOGGER.info("Derived business day=%s from now=%s cutoff=%s", business_day, now.isoformat(), cutoff)
    return business_day


def parse_day_entries(
    html: str,
    *,
    settings: Optional[Settings] = None,
    reference_date: Optional[date] = None,
) -> List[DailyEntry]:
    cfg = settings or load_settings()
    if is_grid_source(cfg.target_url) or "calnav" in html:
        try:
            return parse_grid(html, cfg, reference_date or datetime.now(tz=JST).date())
        except GridError as exc:
            raise CalendarValidationError(str(exc)) from None
    return _parse_day_entries(html, settings=cfg, reference_date=reference_date)


def log_parsing_snapshot(entries: Sequence[DailyEntry], logical_today: date) -> None:
    LOGGER.info("Calendar checked business_day=%s calendar_days=%d", logical_today, len(entries))


def _format_business_label(target: date, logical_today: date) -> str:
    label = f"{target.month}/{target.day}({DOW_JP[_business_dow_label(target)]})"
    if target == logical_today:
        return f"今日: {label}"
    if target == logical_today + timedelta(days=1):
        return f"明日: {label}"
    if target > logical_today + timedelta(days=1):
        days_ahead = (target - logical_today).days
        return f"{days_ahead}日後: {label}"
    return label


def _format_stage_notification(entry: DailyEntry, notification_type: str, logical_today: date) -> str:
    percent = int(round(entry.ratio * 100))
    label_map = {"initial": "初回", "bonus": "追加"}
    prefix = label_map.get(notification_type, "状態更新")
    label = _format_business_label(entry.business_day, logical_today)
    return (
        f"[{prefix}] {label}: 単独女性 {entry.single_female}人 · 女性 {entry.female}人 "
        f"/ 合計 {entry.total}人 · 女性比率 {percent}%"
    )


def _format_entry(entry: DailyEntry, logical_today: date, include_male: bool = False) -> str:
    parts = [f"単独女性 {entry.single_female}人", f"女性 {entry.female}人"]
    if include_male:
        parts.append(f"男性 {entry.male}人")
    parts.append(f"合計 {entry.total}人")
    percent = int(round(entry.ratio * 100))
    label = _format_business_label(entry.business_day, logical_today)
    return f"{label}: {' · '.join(parts)} · 女性比率 {percent}%"


def build_fallback_text(
    stage_notifications: Sequence[Tuple[DailyEntry, str]],
    newly_met: Sequence[DailyEntry],
    changed_counts: Sequence[DailyEntry],
    logical_today: date,
) -> str:
    lines: List[str] = []
    if stage_notifications:
        lines.append("【基準達成通知】")
        lines.extend(
            f"- {_format_stage_notification(entry, action, logical_today)}"
            for entry, action in stage_notifications
        )
    if newly_met:
        lines.append("【新規で条件を満たした日】")
        lines.extend(f"- {_format_entry(entry, logical_today)}" for entry in newly_met)
    if changed_counts:
        lines.append("【人数が更新された日】")
        lines.extend(
            f"- {_format_entry(entry, logical_today, include_male=True)}"
            for entry in changed_counts
        )
    return "\n".join(lines) if lines else "該当なし"


def _format_public_safe_entry(
    entry: DailyEntry,
    logical_today: date,
    settings: Settings,
    include_male: bool = False,
) -> str:
    masked = mask_entry(entry, settings.mask_level, settings.masking_config)
    parts = [f"単女{masked['single']}", f"女{masked['female']}"]
    if include_male:
        parts.append("男非公開")
    parts.append(f"全{masked['total']}")
    label = _format_business_label(entry.business_day, logical_today)
    return f"{label}: {' '.join(parts)} ({masked['ratio']})"


def _format_public_safe_stage_notification(
    entry: DailyEntry,
    notification_type: str,
    logical_today: date,
    settings: Settings,
) -> str:
    label_map = {"initial": "初回", "bonus": "追加"}
    prefix = label_map.get(notification_type, "状態更新")
    entry_text = _format_public_safe_entry(entry, logical_today, settings)
    return f"[{prefix}] {entry_text}"


def build_public_safe_fallback_text(
    stage_notifications: Sequence[Tuple[DailyEntry, str]],
    newly_met: Sequence[DailyEntry],
    changed_counts: Sequence[DailyEntry],
    logical_today: date,
    settings: Settings,
) -> str:
    lines: List[str] = []
    if stage_notifications:
        lines.append("【基準達成通知】")
        lines.extend(
            f"- {_format_public_safe_stage_notification(entry, action, logical_today, settings)}"
            for entry, action in stage_notifications
        )
    if newly_met:
        lines.append("【新規で条件を満たした日】")
        lines.extend(
            f"- {_format_public_safe_entry(entry, logical_today, settings)}"
            for entry in newly_met
        )
    if changed_counts:
        lines.append("【人数が更新された日】")
        lines.extend(
            f"- {_format_public_safe_entry(entry, logical_today, settings, include_male=True)}"
            for entry in changed_counts
        )
    return "\n".join(lines) if lines else "該当なし"


def _build_public_safe_notification_sections(
    stage_notifications: List[Tuple[DailyEntry, str]],
    newly_met: List[DailyEntry],
    changed_counts: List[DailyEntry],
    logical_today: date,
    settings: Settings,
) -> List[Tuple[str, List[str]]]:
    sections: List[Tuple[str, List[str]]] = []

    if stage_notifications:
        sections.append(
            (
                "基準達成通知",
                [
                    _format_public_safe_stage_notification(entry, action, logical_today, settings)
                    for entry, action in stage_notifications
                ],
            )
        )

    if newly_met:
        sections.append(
            (
                "新規成立日",
                [_format_public_safe_entry(entry, logical_today, settings) for entry in newly_met],
            )
        )

    if changed_counts:
        sections.append(
            (
                "人数更新",
                [
                    _format_public_safe_entry(entry, logical_today, settings, include_male=True)
                    for entry in changed_counts
                ],
            )
        )

    return sections


def _grid_headline(entry: DailyEntry, action: str) -> str:
    day = entry.business_day
    weekday = DOW_JP[_business_dow_label(day)]
    event = {"initial": "通知条件が成立", "bonus": "追加条件が成立"}.get(action, "掲載内容が変化")
    return f"{day:%m/%d}（{weekday}）営業分｜{event}"


def _grid_day_text(entry: DailyEntry, action: str, settings: Settings) -> str:
    percent = f"{entry.ratio * 100:.1f}".removesuffix(".0")
    lines = [
        f"全体 {entry.total}人のうち *女性 {entry.female}人*（{percent}%）",
        f"女性のうち *単独女性 {entry.single_female}人*",
    ]
    if action == "bonus":
        # Report thresholds met now. Prior counts are not stored, so an
        # increased share cannot be described as an increase in headcount.
        reasons = []
        single_min = entry.required_single + settings.bonus_single_delta
        if entry.single_female >= single_min:
            reasons.append(f"単独女性{single_min}人以上")
        if entry.ratio >= settings.bonus_ratio_threshold:
            reasons.append(f"女性比率{settings.bonus_ratio_threshold * 100:g}%以上")
        if reasons:
            lines.append("該当する追加条件　" + "・".join(reasons))
    elif action == "initial":
        criteria = [f"単独女性{entry.required_single}人以上", f"女性比率{max(0.40, settings.female_ratio_min) * 100:g}%以上"]
        if settings.female_min > entry.required_single:
            criteria.append(f"女性{settings.female_min}人以上")
        if settings.min_total:
            criteria.append(f"全体{settings.min_total}人以上")
        lines.append("通知条件　" + "・".join(criteria))
    return "\n".join(lines)


def _grid_message(
    stage_notifications: Sequence[Tuple[DailyEntry, str]],
    newly_met: Sequence[DailyEntry],
    changed_counts: Sequence[DailyEntry],
    settings: Settings,
    observed: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    # Use absolute business dates throughout, including after midnight.
    days = {e.business_day: (e, "changed") for e in changed_counts}
    days.update((e.business_day, (e, "initial")) for e in newly_met)
    days.update((e.business_day, (e, action)) for e, action in stage_notifications)
    rows = [days[day] for day in sorted(days)]
    headlines = [_grid_headline(entry, action) for entry, action in rows]
    # Lock-screen previews include events, not participant details.
    preview = "\n".join([*headlines, f"確認　{observed}（掲示板からの推計）", settings.target_url])
    title = headlines[0] if len(rows) == 1 else "・".join(f"{day:%m/%d}" for day in sorted(days)) + " 営業分のお知らせ"
    blocks: List[Dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": title}},
        {"type": "context", "elements": [
            {"type": "plain_text", "text": f"確認　{observed}（掲示板からの推計）"},
        ]},
    ]
    if settings.ping_channel and stage_notifications:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "<!channel>"}})
    for headline, (entry, action) in zip(headlines, rows):
        text = _grid_day_text(entry, action, settings)
        if len(rows) > 1:
            text = f"*{headline}*\n{text}"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
    blocks.append({"type": "context", "elements": [{"type": "plain_text",
        "text": "「複数」は2人、複数のペアは2組で計算。実際の来店は未確認です。"}]})
    blocks.append({"type": "actions", "elements": [{
        "type": "button", "style": "primary",
        "text": {"type": "plain_text", "text": "カレンダーで最新状況を確認"},
        "url": settings.target_url,
    }]})
    return preview, blocks


def _build_slack_blocks(
    stage_notifications: Sequence[Tuple[DailyEntry, str]],
    newly_met: Sequence[DailyEntry],
    changed_counts: Sequence[DailyEntry],
    logical_today: date,
    settings: Settings,
    *,
    observed_at: str | None = None,
) -> List[Dict[str, Any]]:
    if not (stage_notifications or newly_met or changed_counts):
        return []
    observed = _format_public_state_datetime(observed_at or datetime.now(tz=JST).isoformat())
    if is_grid_source(settings.target_url):
        return _grid_message(stage_notifications, newly_met, changed_counts, settings, observed)[1]
    blocks: List[Dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": "Cheekschecker 予約状況の更新", "emoji": False}},
        {"type": "context", "elements": [
            {"type": "plain_text", "text": f"確認: {observed} / 営業日: {logical_today.isoformat()}"},
            {"type": "plain_text", "text": "日付は曜日別の締め時刻で区切る営業日です。最新状況はカレンダーで確認してください。"},
        ]},
    ]
    if settings.ping_channel and stage_notifications:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "<!channel>"}})
    if stage_notifications:
        lines = "\n".join(
            f"• {_format_stage_notification(entry, action, logical_today)}"
            for entry, action in stage_notifications
        )
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*基準達成通知*"}})
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": lines}})
    if newly_met:
        lines = "\n".join(
            f"• {_format_entry(entry, logical_today)}" for entry in newly_met
        )
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*新規成立日*"}})
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": lines}})
    if changed_counts:
        lines = "\n".join(
            f"• {_format_entry(entry, logical_today, include_male=True)}" for entry in changed_counts
        )
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*人数更新*"}})
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": lines}})
    if blocks:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "カレンダーを開く"},
                        "url": settings.target_url,
                    }
                ],
            }
        )
    return blocks


def notify_slack(
    payload: Dict[str, Any],
    settings: Settings,
    *,
    strict: bool = True,
    fallback_text: Optional[str] = None,
) -> None:
    safe_fallback = str(
        fallback_text if fallback_text is not None else payload.get("text") or "Cheekschecker notification"
    )
    _send_slack_message(
        settings.slack_webhook_url,
        payload,
        safe_fallback,
        logger=LOGGER,
        retry_fallback=False,
        raise_on_failure=strict,
    )


def _bin_value(value: int, bands: Sequence[Tuple[int, Optional[int], str]]) -> str:
    for low, high, label in bands:
        if high is None and value >= low:
            return label
        if high is not None and low <= value <= high:
            return label
    return bands[-1][2]


def _bin_ratio(value: float, bands: Sequence[Tuple[float, Optional[float], str]]) -> str:
    return ratio_band_label(value, bands)


def mask_entry(
    entry: DailyEntry,
    mask_level: int,
    masking_config: MaskingConfig = DEFAULT_MASKING_CONFIG,
) -> Dict[str, str]:
    if mask_level <= 1:
        return {
            "single": _bin_value(entry.single_female, masking_config.count_bands),
            "female": _bin_value(entry.female, masking_config.count_bands),
            "total": _bin_value(entry.total, masking_config.total_bands),
            "ratio": _bin_ratio(entry.ratio, masking_config.ratio_bands),
        }

    level2_words = masking_config.level2_words
    level2_divisors = masking_config.level2_divisors

    single_words = level2_words.get("single", ("静", "穏", "賑"))
    female_words = level2_words.get("female", ("薄", "適", "厚"))
    ratio_words = level2_words.get("ratio", ("低", "中", "高"))
    total_words = level2_words.get("total", ("少", "並", "盛"))

    single_divisor = max(1, level2_divisors.get("single", 3))
    female_divisor = max(1, level2_divisors.get("female", 4))
    total_divisor = max(1, level2_divisors.get("total", 15))

    single_index = min(len(single_words) - 1, entry.single_female // single_divisor)
    female_index = min(len(female_words) - 1, entry.female // female_divisor)
    total_index = min(len(total_words) - 1, entry.total // total_divisor)

    thresholds = masking_config.level2_ratio_thresholds
    ratio_index = 0
    while ratio_index < len(thresholds) and entry.ratio >= thresholds[ratio_index]:
        ratio_index += 1
    ratio_index = min(len(ratio_words) - 1, ratio_index)

    return {
        "single": single_words[single_index],
        "female": female_words[female_index],
        "ratio": ratio_words[ratio_index],
        "total": total_words[total_index],
    }


def load_state(reference_date: date) -> Dict[str, Any]:
    return public_state.load_monitor_state(
        reference_date=reference_date,
        legacy_day_resolver=infer_entry_date,
        path=MONITOR_STATE_PATH,
        legacy_path=LEGACY_STATE_PATH,
    )


def upgrade_state_keys(state: Dict[str, Any], reference_date: date) -> Dict[str, Any]:
    return public_state.migrate_legacy_state(
        state,
        reference_date=reference_date,
        legacy_day_resolver=infer_entry_date,
    )


def save_state(state: Dict[str, Any]) -> None:
    public_state.save_monitor_state(state, path=MONITOR_STATE_PATH)
    LOGGER.debug("Monitor state saved to %s", MONITOR_STATE_PATH)


def load_masked_history() -> Dict[str, Any]:
    return public_state.load_masked_history(
        HISTORY_MASKED_PATH,
        default_mask_level=DEFAULT_MASK_LEVEL,
    )


def save_masked_history(data: Dict[str, Any]) -> None:
    public_state.save_masked_history(data, HISTORY_MASKED_PATH)
    LOGGER.debug("history_masked.json updated")


def _robots_agent_matches(agent: str, user_agent: str) -> bool:
    normalized_agent = agent.strip().lower()
    normalized_user_agent = user_agent.strip().lower()
    product_token = normalized_user_agent.split("/", 1)[0]
    return (
        normalized_agent == "*"
        or normalized_agent == normalized_user_agent
        or normalized_agent == product_token
    )


def _parse_matching_robots_rules(
    robots_text: str,
    *,
    user_agent: str,
) -> List[Tuple[str, str]]:
    groups: List[Tuple[Tuple[str, ...], List[Tuple[str, str]]]] = []
    current_agents: List[str] = []
    current_rules: List[Tuple[str, str]] = []
    seen_rule = False

    def flush_group() -> None:
        if current_agents:
            groups.append((tuple(current_agents), list(current_rules)))

    for raw_line in robots_text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field, value = line.split(":", 1)
        field = field.strip().lower()
        value = value.strip()
        if field == "user-agent":
            if seen_rule:
                flush_group()
                current_agents = []
                current_rules = []
                seen_rule = False
            current_agents.append(value)
            continue
        if field in {"allow", "disallow"} and current_agents:
            current_rules.append((field, value))
            seen_rule = True

    flush_group()

    matching: List[Tuple[int, List[Tuple[str, str]]]] = []
    for agents, group_rules in groups:
        matching_agents = [
            agent for agent in agents if _robots_agent_matches(agent, user_agent)
        ]
        if not matching_agents:
            continue
        specificity = max(0 if agent == "*" else len(agent) for agent in matching_agents)
        matching.append((specificity, group_rules))

    if not matching:
        return []

    best_specificity = max(specificity for specificity, _ in matching)
    selected_rules: List[Tuple[str, str]] = []
    for specificity, group_rules in matching:
        if specificity == best_specificity:
            selected_rules.extend(group_rules)
    return selected_rules


def _robots_path_allowed(
    robots_text: str,
    *,
    target_url: str,
    user_agent: str = DEFAULT_USER_AGENT_ID,
) -> bool:
    parsed = urlparse(target_url)
    target_path = parsed.path or "/"
    if parsed.query:
        target_path += "?" + parsed.query
    rules = _parse_matching_robots_rules(robots_text, user_agent=user_agent)
    best_match: Optional[Tuple[int, str]] = None

    for directive, rule_path in rules:
        if directive == "disallow" and not rule_path:
            continue
        if directive == "allow" and not rule_path:
            continue
        # Only * and the trailing $ have special meaning here. A query
        # delimiter is literal, not fnmatch's single-character wildcard.
        pattern = rule_path[:-1] if rule_path.endswith("$") else rule_path + "*"
        pattern = pattern.replace("[", "[[]").replace("?", "[?]")
        if not fnmatchcase(target_path, pattern):
            continue
        candidate = (len(rule_path), directive)
        if best_match is None:
            best_match = candidate
            continue
        if candidate[0] > best_match[0]:
            best_match = candidate
            continue
        if candidate[0] == best_match[0] and candidate[1] == "allow":
            best_match = candidate

    if best_match is None:
        return True
    return best_match[1] == "allow"


def _require_access(settings: Settings, *, summary_days: int = 0) -> None:
    if not settings.robots_enforce:
        return
    parsed = urlparse(settings.target_url)
    robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
    try:
        response = requests.get(robots_url, timeout=10)
    except requests.RequestException:
        raise CalendarPolicyUnavailable("robots.txt request failed") from None
    if response.status_code in (404, 410):
        return
    if response.status_code != 200:
        raise CalendarPolicyUnavailable(f"robots.txt status {response.status_code}")
    targets = [settings.target_url]
    if is_grid_source(settings.target_url):
        endpoint = urljoin(settings.target_url, FRAME)
        day = derive_business_day(datetime.now(tz=JST), settings.rollover_hours)
        targets.extend(
            f"{endpoint}?year={month.year}&month={month.month}"
            for month in month_starts(day, summary_days)
        )
    if not all(_robots_path_allowed(response.text, target_url=url) for url in targets):
        raise CalendarPolicyDenied("robots.txt disallows a required path")


def check_robots_allow(settings: Settings, *, summary_days: int = 0) -> bool:
    try:
        _require_access(settings, summary_days=summary_days)
        return True
    except (CalendarPolicyDenied, CalendarPolicyUnavailable) as exc:
        LOGGER.warning("Observation unavailable: %s", exc.category)
        return False


async def fetch_calendar_html(settings: Settings, *, summary_days: int = 0) -> Tuple[str, str]:
    if is_grid_source(settings.target_url):
        day = derive_business_day(datetime.now(tz=JST), settings.rollover_hours)
        try:
            html = fetch_grid(settings.target_url, day, _build_user_agent(settings), summary_days=summary_days)
        except GridError as exc:
            raise CalendarValidationError(str(exc)) from None
        except requests.RequestException as exc:
            raise CalendarFetchError(f"Calendar transport failed ({type(exc).__name__})") from None
        return html, urljoin(settings.target_url, FRAME)
    LOGGER.info("Fetching calendar HTML from %s", settings.target_url)
    try:
        return await _fetch_calendar_html_playwright(settings)
    except Exception as exc:  # pragma: no cover - fallback path is difficult to trigger in unit tests without Playwright
        LOGGER.warning("Playwright fetch failed (%s); falling back to requests", exc)
        try:
            return _fetch_calendar_html_requests(settings)
        except Exception as fallback_exc:
            raise CalendarFetchError(
                f"calendar fetch failed via playwright and requests: {fallback_exc}"
            ) from fallback_exc


def _build_user_agent(settings: Settings) -> str:
    user_agent = DEFAULT_USER_AGENT_ID if is_grid_source(settings.target_url) else DEFAULT_UA
    if settings.ua_contact:
        user_agent = f"{user_agent} (+{settings.ua_contact})"
    return user_agent


async def _fetch_calendar_html_playwright(settings: Settings) -> Tuple[str, str]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True, args=["--disable-blink-features=AutomationControlled"]
        )
        headers = {"Accept-Language": "ja,en-US;q=0.9,en;q=0.8"}
        context = await browser.new_context(
            locale="ja-JP",
            user_agent=_build_user_agent(settings),
            extra_http_headers=headers,
        )
        try:
            page = await context.new_page()
            await page.goto(settings.target_url, wait_until="domcontentloaded", timeout=60_000)

            async def extract_from_frame(frame) -> Optional[str]:
                try:
                    return await frame.evaluate(
                        "() => { const table = document.querySelector(\"table[border='2']\"); return table ? table.outerHTML : null; }"
                    )
                except Exception as exc:  # pragma: no cover
                    LOGGER.debug("Frame extraction failed (%s): %s", getattr(frame, "url", ""), exc)
                    return None

            table_html: Optional[str] = await extract_from_frame(page.main_frame)
            source_url = page.main_frame.url or settings.target_url
            if not table_html:
                for frame in page.frames:
                    if frame is page.main_frame:
                        continue
                    table_html = await extract_from_frame(frame)
                    if table_html:
                        source_url = frame.url or source_url
                        break
            if table_html:
                digest = hashlib.sha256(table_html.encode("utf-8", "ignore")).hexdigest()
                LOGGER.info(
                    "Fetched table outerHTML from frame=%s sha256=%s length=%d",
                    source_url,
                    digest,
                    len(table_html),
                )
                return table_html, source_url

            html = await page.content()
            digest = hashlib.sha256(html.encode("utf-8", "ignore")).hexdigest()
            LOGGER.info("Fetched full page content sha256=%s length=%d", digest, len(html))
            return html, source_url
        finally:
            await context.close()
            await browser.close()


def _fetch_calendar_html_requests(settings: Settings) -> Tuple[str, str]:
    headers = {
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
        "User-Agent": _build_user_agent(settings),
    }
    response = requests.get(settings.target_url, headers=headers, timeout=30)
    response.raise_for_status()
    digest = hashlib.sha256(response.text.encode("utf-8", "ignore")).hexdigest()
    LOGGER.info(
        "Fetched page via requests sha256=%s length=%d status=%s",
        digest,
        len(response.text),
        response.status_code,
    )
    return response.text, settings.target_url


def _short_error_message(exc: Exception, *, limit: int = 220) -> str:
    message = " ".join(str(exc).split()).strip() or exc.__class__.__name__
    message = re.sub(r"https?://[^\s)>\]\"']+", "[redacted url]", message)
    message = re.sub(r"(?i)(token|secret|key|password)=([^&\s]+)", r"\1=[redacted]", message)
    if len(message) <= limit:
        return message
    return message[: limit - 3] + "..."


def _is_valid_http_url(value: Optional[str]) -> bool:
    if not value:
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _github_actions_run_url_from_env(env: Optional[Dict[str, str]] = None) -> Optional[str]:
    source = os.environ if env is None else env
    server_url = (source.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
    repository = (source.get("GITHUB_REPOSITORY") or "").strip()
    run_id = (source.get("GITHUB_RUN_ID") or "").strip()

    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return None
    if not re.fullmatch(r"\d+", run_id):
        return None
    if not _is_valid_http_url(server_url):
        return None
    return f"{server_url}/{repository}/actions/runs/{run_id}"


def _format_public_state_datetime(value: Any) -> str:
    parsed = _parse_state_datetime(value)
    if parsed is None:
        return "未記録"
    return parsed.strftime("%Y-%m-%d %H:%M JST")


def _build_fetch_failure_payload(
    *,
    title: str,
    message: str,
    detail: str,
    target_url: str,
    category: str = FETCH_UNAVAILABLE_WARNING_CATEGORY,
    consecutive_runs: Optional[int] = None,
    suppressed_runs: Optional[int] = None,
    last_fetched_at: Any = None,
    detail_url: Optional[str] = None,
) -> Tuple[Dict[str, Any], str, List[Tuple[str, List[str]]]]:
    last = _format_public_state_datetime(last_fetched_at)
    fallback = f"{title}　{message}。前回成功取得: {last}。最新状況は不明です。掲載元を確認してください。"
    operational_lines = [
        message,
        "最新状況は不明です。予定を決める前にカレンダーをご確認ください。",
        f"前回成功取得: {last}",
    ]
    if consecutive_runs is not None:
        operational_lines.append(f"連続失敗: {consecutive_runs}回")
    if suppressed_runs is not None:
        operational_lines.append(f"前回通知後の抑制: {suppressed_runs}回")
    if _is_valid_http_url(detail_url):
        operational_lines.append("詳細: GitHub Actions run")

    sections = [
        ("実行結果", [*operational_lines, f"原因カテゴリ: {category}"]),
    ]
    block_text = "\n".join(
        line for line in operational_lines if not line.startswith("詳細:") and line != "前回通知後の抑制: 0回"
    )
    if is_grid_source(target_url):
        title = "最新の予約状況を確認できません"
        reason = (
            "カレンダーの形式または日付を確認できず、通知の判定を保留しています。"
            if category == CalendarValidationError.category
            else "カレンダーを取得できず、通知の判定を保留しています。"
        )
        if category == CalendarPolicyDenied.category:
            reason = "掲載元のアクセス規則に従い、自動取得を見送りました。"
        elif category == CalendarPolicyUnavailable.category:
            reason = "掲載元のアクセス規則を確認できないため、自動取得を保留しています。"
        last_label = f"最後に確認できた日時　{last}" if last != "未記録" else "これまでの確認記録はありません。"
        attempted = f"確認を試みた日時　{datetime.now(tz=JST):%Y-%m-%d %H:%M} JST"
        action = "予定を決める前に、カレンダーを直接ご確認ください。"
        block_text = "\n".join([reason, action, attempted, last_label])
        fallback = "\n".join([title, block_text, target_url])
    blocks: List[Dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title, "emoji": False},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": block_text},
        },
    ]
    action_elements: List[Dict[str, Any]] = []
    if _is_valid_http_url(detail_url):
        action_elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "詳細ログを開く"},
                "url": detail_url,
            }
        )
    if _is_valid_http_url(target_url):
        action_elements.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "カレンダーを開く"},
                "url": target_url,
            }
        )
    if action_elements:
        action_elements.reverse()
        if _is_valid_http_url(target_url):
            action_elements[0]["style"] = "primary"
        blocks.append(
            {
                "type": "actions",
                "elements": action_elements,
            }
        )
    payload = {
        "text": fallback,
        "blocks": blocks,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    return payload, fallback, sections


def _build_fetch_recovery_payload(
    settings: Settings,
    *,
    recovered_at: datetime,
    consecutive_runs: int,
) -> Tuple[Dict[str, Any], str, List[Tuple[str, List[str]]]]:
    """Close a previously delivered outage warning without exposing observations."""
    title = "Cheekschecker 監視が復旧しました"
    lines = [
        "カレンダーの取得・解析が再び成功しました。",
        f"成功確認: {recovered_at.astimezone(JST).strftime('%Y-%m-%d %H:%M JST')}",
        f"復旧前の連続失敗: {consecutive_runs}回",
        "これは監視の復旧通知です。予約条件の達成通知とは別です。",
    ]
    if is_grid_source(settings.target_url):
        day = derive_business_day(recovered_at, settings.rollover_hours)
        next_day = day + timedelta(days=1)
        lines = [
            f"{day:%m/%d}・{next_day:%m/%d}営業分を続けて2回確認し、通知の判定を再開しました。",
            f"確認日時　{recovered_at.astimezone(JST):%Y-%m-%d %H:%M} JST",
            "停止中の変化は不明です。最新の掲載状況はカレンダーでご確認ください。",
        ]
    fallback = title + "\n" + "\n".join(lines)
    blocks: List[Dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": title}},
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
    ]
    if _is_valid_http_url(settings.target_url):
        blocks.append({"type": "actions", "elements": [{
            "type": "button", "text": {"type": "plain_text", "text": "カレンダーを開く"},
            "url": settings.target_url,
        }]})
    return {"text": fallback, "blocks": blocks, "unfurl_links": False, "unfurl_media": False}, fallback, [("監視の復旧", lines)]


def _build_summary_fetch_failure_raw_payload(
    *,
    days: int,
    logical_today: date,
    error_message: str,
) -> Dict[str, Any]:
    label = f"過去{days}日" if days != 30 else "過去30日"
    return {
        "generated_at": datetime.now(tz=JST).isoformat(),
        "period_label": label,
        "window_days": days,
        "logical_today": logical_today.isoformat(),
        "days": [],
        "previous_days": [],
        "fetch_status": "unavailable",
        "fetch_error": error_message,
    }


def sanitize_html(html: str) -> str:
    # Never transliterate user-supplied HTML into an artifact. Numeric IDs,
    # punctuation and participant markers can survive character substitution.
    kind = "grid" if "calnav" in html else "table"
    return f'<!doctype html><meta charset="utf-8"><p>Validated calendar ({kind}). Source omitted.</p>'


def _filter_entries_for_notifications(
    entries: Sequence[DailyEntry],
    *,
    logical_today: date,
    notify_from_today: int,
    ignore_older_than: int,
) -> List[DailyEntry]:
    filtered: List[DailyEntry] = []
    cutoff = logical_today - timedelta(days=ignore_older_than)
    max_notify_day = logical_today + timedelta(days=1)
    for entry in entries:
        if entry.business_day < cutoff:
            continue
        if notify_from_today and entry.business_day < logical_today:
            continue
        if entry.business_day > max_notify_day:
            continue
        filtered.append(entry)
    return filtered


def _date_key(target: date) -> str:
    return target.isoformat()


def _merge_state_counts(state_entry: Dict[str, Any], entry: DailyEntry) -> None:
    state_entry["met"] = bool(entry.meets)


def _build_notification_sections(
    stage_notifications: List[Tuple[DailyEntry, str]],
    newly_met: List[DailyEntry],
    changed_counts: List[DailyEntry],
    logical_today: date,
) -> List[Tuple[str, List[str]]]:
    """Build notification sections for step summary.

    Args:
        stage_notifications: Entries with stage transitions
        newly_met: Newly qualifying entries
        changed_counts: Entries with count changes
        logical_today: Logical business day

    Returns:
        List of (section_title, section_lines) tuples
    """
    sections: List[Tuple[str, List[str]]] = []

    if stage_notifications:
        sections.append(
            (
                "基準達成通知",
                [
                    _format_stage_notification(entry, action, logical_today)
                    for entry, action in stage_notifications
                ],
            )
        )

    if newly_met:
        sections.append(
            (
                "新規成立日",
                [_format_entry(entry, logical_today) for entry in newly_met],
            )
        )

    if changed_counts:
        sections.append(
            (
                "人数更新",
                [
                    _format_entry(entry, logical_today, include_male=True)
                    for entry in changed_counts
                ],
            )
        )

    return sections


def _process_single_entry(
    entry: DailyEntry,
    prev_state: Dict[str, Any],
    now_ts: int,
    settings: Settings,
) -> Tuple[Optional[str], str, Optional[int], Dict[str, Any]]:
    """Process a single entry for notifications.

    Args:
        entry: Entry to process
        prev_state: Previous state for this entry
        now_ts: Current timestamp
        settings: Application settings

    Returns:
        Tuple of (action, stage, last_notified, new_state_entry)
    """
    action, stage, last_notified = evaluate_stage_transition(
        entry,
        prev_state,
        now_ts=now_ts,
        cooldown_seconds=settings.cooldown_minutes * 60,
        bonus_single_delta=settings.bonus_single_delta,
        bonus_ratio_threshold=settings.bonus_ratio_threshold,
    )

    state_entry = dict(prev_state)
    _merge_state_counts(state_entry, entry)
    state_entry["stage"] = stage
    state_entry["last_notified_at"] = last_notified

    return action, stage, last_notified, state_entry


def _coerce_monitor_day_state(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _categorize_notifications(
    entry: DailyEntry,
    action: Optional[str],
    prev_state: Dict[str, Any],
    settings: Settings,
    stage_notifications: List[Tuple[DailyEntry, str]],
    newly_met: List[DailyEntry],
    changed_counts: List[DailyEntry],
) -> None:
    """Categorize entry into appropriate notification lists.

    Args:
        entry: Entry to categorize
        action: Stage transition action (if any)
        prev_state: Previous state
        settings: Application settings
        stage_notifications: List to append stage notifications
        newly_met: List to append newly met entries
        changed_counts: List to append count-changed entries
    """
    if action:
        stage_notifications.append((entry, action))
        return

    previous_met = bool(prev_state.get("met"))
    if entry.meets and not previous_met and prev_state.get("stage") not in ("initial", "bonus"):
        newly_met.append(entry)

    if entry.meets and settings.notify_mode == "changed":
        counts_before = prev_state.get("counts")
        if counts_before:
            if (
                counts_before.get("female") != entry.female
                or counts_before.get("single_female") != entry.single_female
                or counts_before.get("total") != entry.total
            ):
                changed_counts.append(entry)
        else:
            LOGGER.debug(
                "Skipping changed notification for %s because public-safe persisted state does not store prior counts",
                entry.business_day,
            )


def process_notifications(
    entries: Sequence[DailyEntry],
    *,
    settings: Settings,
    logical_today: date,
    state: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Process entries and send notifications based on stage transitions.

    Args:
        entries: Entries to process
        settings: Application settings
        logical_today: Logical business day
        state: Current state (defaults to loading from file)

    Returns:
        Updated state dictionary
    """
    now_ts = int(time.time())
    # Keep the caller's state and persisted delivery markers unchanged on failure.
    state = deepcopy(state if state is not None else load_state(logical_today))
    days_state = state.get("days")
    if not isinstance(days_state, dict):
        LOGGER.warning("Dropping malformed monitor days state: %s", type(days_state).__name__)
        days_state = {}
        state["days"] = days_state

    filtered = _filter_entries_for_notifications(
        entries,
        logical_today=logical_today,
        notify_from_today=settings.notify_from_today,
        ignore_older_than=settings.ignore_older_than,
    )

    stage_notifications: List[Tuple[DailyEntry, str]] = []
    newly_met: List[DailyEntry] = []
    changed_counts: List[DailyEntry] = []

    if len({entry.business_day for entry in filtered}) != len(filtered):
        raise CalendarValidationError("Duplicate target date")
    for entry in filtered:
        key = _date_key(entry.business_day)
        prev_state = _coerce_monitor_day_state(days_state.get(key))

        action, stage, last_notified, state_entry = _process_single_entry(
            entry, prev_state, now_ts, settings
        )
        days_state[key] = state_entry

        _categorize_notifications(
            entry,
            action,
            prev_state,
            settings,
            stage_notifications,
            newly_met,
            changed_counts,
        )

    step_sections = _build_public_safe_notification_sections(
        stage_notifications,
        newly_met,
        changed_counts,
        logical_today,
        settings,
    )
    step_fallback = build_public_safe_fallback_text(
        stage_notifications,
        newly_met,
        changed_counts,
        logical_today,
        settings,
    )
    if not (stage_notifications or newly_met or changed_counts):
        step_fallback = "取得・解析に成功しました。今日・明日の営業日に、新たな通知対象の変化はありません。"
    fallback = build_fallback_text(
        stage_notifications, newly_met, changed_counts, logical_today
    )
    append_step_summary(STEP_SUMMARY_TITLE_MONITOR, step_sections, step_fallback)

    if not (stage_notifications or newly_met or changed_counts):
        save_state(state)
        LOGGER.info("No notifications to send for logical_today=%s", logical_today)
        return state

    observed = _format_public_state_datetime(state.get("last_fetched_at") or datetime.now(tz=JST).isoformat())
    if is_grid_source(settings.target_url):
        preview, blocks = _grid_message(stage_notifications, newly_met, changed_counts, settings, observed)
    else:
        blocks = _build_slack_blocks(
            stage_notifications, newly_met, changed_counts, logical_today, settings,
            observed_at=state.get("last_fetched_at"),
        )
        preview = f"Cheekschecker 予約状況の更新\n確認: {observed}\n{fallback}"
    payload = {"text": preview, "blocks": blocks or None, "unfurl_links": False, "unfurl_media": False}
    if settings.ping_channel and not blocks:
        payload["text"] = f"<!channel> {payload['text']}"
    notify_slack(payload, settings, fallback_text=step_fallback)
    save_state(state)
    append_step_summary(STEP_SUMMARY_TITLE_MONITOR, [("通知結果", ["Slack への送信を受け付けました"])], "")

    return state


def _build_monitor_diagnostic_entry(logical_today: date) -> DailyEntry:
    return DailyEntry(
        raw_date=logical_today,
        business_day=logical_today,
        day_of_month=logical_today.day,
        dow_en=_business_dow_label(logical_today),
        male=2,
        female=6,
        single_female=5,
        total=8,
        ratio=0.75,
        considered=True,
        meets=True,
        required_single=3,
    )


def send_monitor_slack_diagnostic(
    settings: Settings,
    *,
    logical_today: Optional[date] = None,
) -> None:
    """Send a synthetic public-safe monitor notification without mutating state."""
    diagnostic_settings = replace(settings, ping_channel=False)
    if logical_today is None:
        logical_today = derive_business_day(datetime.now(tz=JST), diagnostic_settings.rollover_hours)

    entry = _build_monitor_diagnostic_entry(logical_today)
    stage_notifications = [(entry, "initial")]
    newly_met: list[DailyEntry] = []
    changed_counts: list[DailyEntry] = []

    diagnostic_lines = [
        "monitor Slack 通知分岐の疎通診断です",
        "実予約データではない synthetic payload です",
        "monitor_state.json と history_masked.json は更新しません",
    ]
    sections = [("診断", diagnostic_lines)]
    sections.extend(
        _build_public_safe_notification_sections(
            stage_notifications,
            newly_met,
            changed_counts,
            logical_today,
            diagnostic_settings,
        )
    )
    step_fallback = "【診断】monitor Slack 通知分岐の疎通確認\n実予約データではない synthetic payload です\n" + build_public_safe_fallback_text(
        stage_notifications,
        newly_met,
        changed_counts,
        logical_today,
        diagnostic_settings,
    )
    fallback = "【診断】monitor Slack 通知分岐の疎通確認\n実予約データではない synthetic payload です\n" + build_fallback_text(
        stage_notifications, newly_met, changed_counts, logical_today
    )
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Cheekschecker Monitor Diagnostic*\n実予約データではない synthetic payload です。",
            },
        }
    ]
    blocks.extend(
        _build_slack_blocks(
            stage_notifications,
            newly_met,
            changed_counts,
            logical_today,
            diagnostic_settings,
        )
    )
    payload = {"text": fallback, "blocks": blocks, "unfurl_links": False, "unfurl_media": False}

    append_step_summary(STEP_SUMMARY_TITLE_MONITOR, sections, step_fallback)
    notify_slack(payload, diagnostic_settings, strict=True, fallback_text=step_fallback)
    LOGGER.info("Monitor Slack diagnostic notification sent")


def send_slack_diagnostic_suite(settings: Settings) -> None:
    """Exercise the production renderers with synthetic data and no state writes."""
    send_monitor_slack_diagnostic(settings)
    now = datetime.now(tz=JST)
    today = derive_business_day(now, settings.rollover_hours)
    sample = public_summary.DailyRecord(today, 3, 6, 15, 0.4)
    dataset = public_summary.RawDataset("過去7日", 7, today, [sample], [])
    context = public_summary.build_summary_context("weekly", dataset, {"days": {}})
    if context is None:
        raise RuntimeError("Synthetic summary context could not be built")
    summary_payload = public_summary.build_slack_payload(context, "週次サマリー", logical_today=today)
    failed_payload = public_summary.build_placeholder_summary_payload(
        "Cheekschecker 週次サマリー", "外部サイト取得失敗", source_unavailable=True,
    )
    empty_payload = public_summary.build_placeholder_summary_payload(
        "Cheekschecker 週次サマリー", "集計対象なし",
    )
    recovery_payload = _build_fetch_recovery_payload(settings, recovered_at=now, consecutive_runs=2)
    for label, (payload, fallback, sections) in zip(
        ("週次・データ不足", "取得失敗", "観測なし", "監視の復旧"),
        (summary_payload, failed_payload, empty_payload, recovery_payload),
    ):
        banner = f"【診断】{label}\n実予約データではない synthetic payload です。監視状態は更新しません。"
        payload["blocks"].insert(0, {"type": "section", "text": {"type": "mrkdwn", "text": banner}})
        payload["text"] = banner + "\n" + fallback
        append_step_summary(STEP_SUMMARY_TITLE_MONITOR, [("診断", [banner]), *sections], payload["text"])
        notify_slack(payload, settings, strict=True)


def select_summary_bundle(entries: Sequence[DailyEntry], *, logical_today: date, days: int) -> SummaryBundle:
    start = logical_today - timedelta(days=days - 1)
    period_days = [entry for entry in entries if start <= entry.business_day <= logical_today]
    prev_start = start - timedelta(days=days)
    prev_end = start - timedelta(days=1)
    previous_days = [entry for entry in entries if prev_start <= entry.business_day <= prev_end]
    label = f"過去{days}日" if days != 30 else "過去30日"
    return SummaryBundle(label, period_days, previous_days)


def _build_raw_summary_payload(
    bundle: SummaryBundle,
    *,
    logical_today: date,
    days: int,
) -> Dict[str, Any]:
    return {
        "generated_at": datetime.now(tz=JST).isoformat(),
        "period_label": bundle.period_label,
        "window_days": days,
        "logical_today": logical_today.isoformat(),
        "days": [
            {
                "date": entry.business_day.isoformat(),
                "single_female": entry.single_female,
                "female": entry.female,
                "male": entry.male,
                "total": entry.total,
                "ratio": entry.ratio,
            }
            for entry in bundle.period_days
        ],
        "previous_days": [
            {
                "date": entry.business_day.isoformat(),
                "single_female": entry.single_female,
                "female": entry.female,
                "male": entry.male,
                "total": entry.total,
                "ratio": entry.ratio,
            }
            for entry in bundle.previous_days
        ],
    }


def update_masked_history(entries: Sequence[DailyEntry], *, settings: Settings) -> None:
    history = load_masked_history()
    history.setdefault("days", {})
    history["mask_level"] = settings.mask_level
    history["generated_at"] = datetime.now(tz=JST).isoformat()

    for entry in entries:
        key = _date_key(entry.business_day)
        history["days"][key] = mask_entry(
            entry, settings.mask_level, settings.masking_config
        )

    save_masked_history(history)


def _parse_state_datetime(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=JST)
    return parsed.astimezone(JST)


def _warning_throttle_entry(state: Dict[str, Any], key: str) -> Dict[str, Any]:
    throttle = public_state.sanitize_warning_throttle(state.get("warning_throttle"))
    state["warning_throttle"] = throttle
    return throttle[key]


def _reset_warning_throttle(state: Dict[str, Any], key: str) -> None:
    throttle = public_state.sanitize_warning_throttle(state.get("warning_throttle"))
    throttle[key] = public_state.default_warning_throttle_state()[key]
    state["warning_throttle"] = throttle


def _record_warning_event(
    state: Dict[str, Any],
    *,
    key: str,
    category: str,
    now: datetime,
    throttle_minutes: int,
    daytime_only: bool = False,
) -> Tuple[bool, int]:
    entry = _warning_throttle_entry(state, key)
    suppressed_before = int(entry.get("suppressed_runs") or 0)
    consecutive_runs = int(entry.get("consecutive_runs") or 0) + 1
    last_warned_at = _parse_state_datetime(entry.get("last_warned_at"))
    should_warn = (
        throttle_minutes <= 0
        or last_warned_at is None
        or now.astimezone(JST) - last_warned_at >= timedelta(minutes=throttle_minutes)
    )

    if (daytime_only or consecutive_runs >= 4) and last_warned_at is not None and throttle_minutes > 0:
        # During a prolonged outage, keep recording failures but remind
        # at most once per local day, during daytime hours.
        local = now.astimezone(JST)
        should_warn = should_warn and 9 <= local.hour < 21 and local.date() > last_warned_at.astimezone(JST).date()
    entry["last_seen_at"] = now.astimezone(JST).isoformat()
    entry["consecutive_runs"] = consecutive_runs
    entry["last_category"] = category
    if should_warn:
        entry["last_warned_at"] = now.astimezone(JST).isoformat()
        entry["suppressed_runs"] = 0
        return True, suppressed_before

    entry["suppressed_runs"] = suppressed_before + 1
    return False, entry["suppressed_runs"]


def _can_skip_for_cached_headers(
    prev_state: Dict[str, Any],
    *,
    now: datetime,
    max_age_minutes: int,
) -> bool:
    if max_age_minutes <= 0:
        return False
    last_fetched_at = _parse_state_datetime(prev_state.get("last_fetched_at"))
    if last_fetched_at is None:
        return False
    age = now.astimezone(JST) - last_fetched_at
    if age < timedelta(0):
        return False
    return age <= timedelta(minutes=max_age_minutes)


def should_skip_by_http_headers(
    settings: Settings,
    prev_state: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> Tuple[bool, Dict[str, Optional[str]]]:
    if is_grid_source(settings.target_url):
        # The parent page validators cannot establish iframe freshness.
        return False, {"etag": None, "last_modified": None}
    try:
        response = requests.head(settings.target_url, timeout=10)
        response.raise_for_status()
        etag = response.headers.get("ETag")
        last_modified = response.headers.get("Last-Modified")
        # Prefer ETag when both responses provide it; an unchanged timestamp
        # must not hide a changed content validator.
        if etag and prev_state.get("etag"):
            same = etag == prev_state.get("etag")
        else:
            same = bool(last_modified and last_modified == prev_state.get("last_modified"))
        current_time = now or datetime.now(tz=JST)
        last_fetched = _parse_state_datetime(prev_state.get("last_fetched_at"))
        same_business_day = last_fetched is not None and derive_business_day(
            last_fetched, settings.rollover_hours
        ) == derive_business_day(current_time, settings.rollover_hours)
        warning = public_state.sanitize_warning_throttle(prev_state.get("warning_throttle"))
        has_fetch_failure = warning[MONITOR_FETCH_FAILURE_WARNING_KEY]["consecutive_runs"] > 0
        can_skip = same and _can_skip_for_cached_headers(
            prev_state,
            now=current_time,
            max_age_minutes=settings.head_skip_max_age_minutes,
        ) and same_business_day and not has_fetch_failure
        if same and not can_skip:
            LOGGER.info(
                "HEAD matched cached validators but fetch is required by freshness, business-day, or recovery policy"
            )
        LOGGER.info("HEAD check completed. skip=%s", can_skip)
        return can_skip, {"etag": etag, "last_modified": last_modified}
    except Exception as exc:  # pragma: no cover
        LOGGER.warning("HEAD check failed: %s", exc)
        return False, {"etag": None, "last_modified": None}


def read_observation(settings: Settings, *, summary_days: int = 0) -> tuple[str, list[DailyEntry], datetime, date]:
    """Use the completion time consistently, including across business-day cutoffs."""
    if summary_days and is_grid_source(settings.target_url):
        html, _ = asyncio.run(fetch_calendar_html(settings, summary_days=summary_days))
    else:
        html, _ = asyncio.run(fetch_calendar_html(settings))
    finished = datetime.now(tz=JST)
    day = derive_business_day(finished, settings.rollover_hours)
    entries = parse_day_entries(html, settings=settings, reference_date=day)
    if not entries:
        raise CalendarValidationError("No recognizable calendar entries in source")
    dates = {e.business_day for e in entries}
    if len(dates) != len(entries):
        raise CalendarValidationError("Duplicate calendar dates")
    if not summary_days:
        if not {day, day + timedelta(days=1)} <= dates:
            raise CalendarValidationError("Missing target business day")
    elif is_grid_source(settings.target_url):
        required = {day - timedelta(days=i) for i in range(2 * summary_days)}
        if not required <= dates:
            raise CalendarValidationError("Incomplete summary window")
    return html, entries, finished, day


def monitor(settings: Settings, *, output_sanitized: Optional[Path] = None, external_tick: str | None = None) -> None:
    now = datetime.now(tz=JST)
    logical_today = derive_business_day(now, settings.rollover_hours)
    state = load_state(logical_today)
    try:
        tick = datetime.fromisoformat(external_tick) if external_tick else None
    except ValueError:
        raise ValueError("External scheduler tick must be a timezone-aware ISO timestamp") from None
    if tick is not None and (tick.tzinfo is None or tick > now + timedelta(seconds=30)):
        raise ValueError("External scheduler tick must be a valid, non-future ISO timestamp")
    previous_tick = _parse_state_datetime(state.get("last_external_tick"))
    if tick is not None and previous_tick is not None and tick <= previous_tick:
        append_step_summary(STEP_SUMMARY_TITLE_MONITOR, [("独立起動の重複省略", [
            "この定期イベントは処理済みです。監視状態と通知は変更しません。",
        ])], "独立起動の重複を省略")
        return
    try:
        # Deduplicate external deliveries before any request, including robots.
        _require_access(settings)
        skip, header_info = should_skip_by_http_headers(settings, state)
        # Manual artifact requests need the source body even when HEAD matches.
        if skip and output_sanitized is None:
            LOGGER.info("Skipping fetch because headers indicate no change")
            state["last_checked_at"] = now.isoformat()
            if tick is not None:
                state["last_external_tick"] = tick.isoformat()
            save_state(state)
            append_step_summary(
                STEP_SUMMARY_TITLE_MONITOR,
                [("実行結果", ["更新ヘッダーが一致したため取得を省略 (ETag/Last-Modified)", f"前回成功取得: {_format_public_state_datetime(state.get('last_fetched_at'))}"])],
                "更新ヘッダー一致のため取得を省略",
            )
            return

        html, entries, recovered_at, logical_today = read_observation(settings)
        pending = _warning_throttle_entry(state, MONITOR_FETCH_FAILURE_WARNING_KEY)
        if is_grid_source(settings.target_url) and pending["last_warned_at"] and pending["consecutive_runs"]:
            first_day = logical_today
            html, entries, recovered_at, logical_today = read_observation(settings)
            if first_day != logical_today:
                raise CalendarValidationError("Business date changed during recovery")
    except CalendarFetchError as exc:
        detail = _short_error_message(exc)
        message = ("カレンダーの形式または対象日を確認できず、自動判定を保留しました"
                   if isinstance(exc, CalendarValidationError) else "外部サイト取得失敗のため自動判定を保留しました")
        if isinstance(exc, CalendarPolicyUnavailable):
            message = "取得元のアクセス規則を確認できず、自動取得を保留しました"
        elif isinstance(exc, CalendarPolicyDenied):
            message = "取得元のアクセス規則に従い、自動取得を見送りました"
        if tick is not None:
            state["last_external_tick"] = tick.isoformat()
        LOGGER.warning("%s detail=%s", message, detail)
        if os.getenv("GITHUB_ACTIONS") == "true":
            print(f"::warning title=Calendar observation unavailable::{exc.category}")
        previous_warning = dict(_warning_throttle_entry(state, MONITOR_FETCH_FAILURE_WARNING_KEY))
        should_warn, suppressed_runs = _record_warning_event(
            state,
            key=MONITOR_FETCH_FAILURE_WARNING_KEY,
            category=exc.category,
            now=now,
            throttle_minutes=settings.warning_throttle_minutes,
            daytime_only=is_grid_source(settings.target_url),
        )
        throttle_entry = _warning_throttle_entry(state, MONITOR_FETCH_FAILURE_WARNING_KEY)
        if not settings.allow_fetch_failure:
            throttle_entry["last_warned_at"] = previous_warning["last_warned_at"]
            throttle_entry["suppressed_runs"] = previous_warning["suppressed_runs"]
            save_state(state)
            raise
        payload, fallback, sections = _build_fetch_failure_payload(
            title="予約の自動通知が止まっています",
            message=message,
            detail=detail,
            target_url=settings.target_url,
            category=exc.category,
            consecutive_runs=int(throttle_entry.get("consecutive_runs") or 0),
            suppressed_runs=suppressed_runs,
            last_fetched_at=state.get("last_fetched_at"),
            detail_url=_github_actions_run_url_from_env(),
        )
        if should_warn:
            if suppressed_runs:
                sections.append(("警告抑制", [f"前回通知後に {suppressed_runs} 回の Slack 警告を抑制"]))
            append_step_summary(STEP_SUMMARY_TITLE_MONITOR, sections, fallback)
            try:
                notify_slack(payload, settings)
            except RuntimeError:
                # Preserve the failure for recovery while leaving delivery
                # markers untouched so the next warning can be attempted.
                throttle_entry["last_warned_at"] = previous_warning["last_warned_at"]
                throttle_entry["suppressed_runs"] = previous_warning["suppressed_runs"]
                save_state(state)
                raise
        else:
            sections.append(
                (
                    "警告抑制",
                    [
                        f"Slack warning suppressed by WARNING_THROTTLE_MINUTES={settings.warning_throttle_minutes}",
                        f"suppressed_runs={suppressed_runs}",
                    ],
                )
            )
            append_step_summary(
                STEP_SUMMARY_TITLE_MONITOR,
                sections,
                f"{fallback} (Slack warning suppressed)",
            )
        save_state(state)
        return
    prior_warning = _warning_throttle_entry(state, MONITOR_FETCH_FAILURE_WARNING_KEY)
    recovery_pending = bool(prior_warning["consecutive_runs"] and prior_warning["last_warned_at"])
    state.update(header_info)
    state["last_fetched_at"] = recovered_at.isoformat()
    state["last_checked_at"] = recovered_at.isoformat()
    if tick is not None:
        state["last_external_tick"] = tick.isoformat()
    if not recovery_pending:
        _reset_warning_throttle(state, MONITOR_FETCH_FAILURE_WARNING_KEY)
    if output_sanitized:
        output_sanitized.parent.mkdir(parents=True, exist_ok=True)
        output_sanitized.write_text(sanitize_html(html), encoding="utf-8")
        LOGGER.info("Sanitized HTML written to %s", output_sanitized)

    log_parsing_snapshot(entries, logical_today)
    # Persist the observation before announcing it. A later notification or
    # Step Summary failure can then checkpoint a consistent public snapshot.
    update_masked_history([e for e in entries if e.business_day == logical_today], settings=settings)
    processed_state = process_notifications(entries, settings=settings, logical_today=logical_today, state=state)
    if recovery_pending:
        # Deliver ordinary changes first. Keep the warning pending in that
        # saved snapshot so a failed recovery send is retried without HEAD skip.
        recovery_payload, recovery_fallback, recovery_sections = _build_fetch_recovery_payload(
            settings, recovered_at=recovered_at, consecutive_runs=prior_warning["consecutive_runs"],
        )
        try:
            notify_slack(recovery_payload, settings, strict=True)
        except RuntimeError:
            # Let the workflow commit accepted ordinary delivery markers. A
            # fatal recovery-only failure would discard this runner's snapshot.
            LOGGER.warning("Recovery notification failed; delivery remains pending")
            append_step_summary(STEP_SUMMARY_TITLE_MONITOR, [("復旧通知の送信失敗", [
                "通常通知の受付状態を保存しました。復旧通知は次回の監視実行で再試行します。",
            ])], "復旧通知: 送信失敗・再試行待ち")
        else:
            append_step_summary(STEP_SUMMARY_TITLE_MONITOR, recovery_sections, recovery_fallback)
            _reset_warning_throttle(processed_state, MONITOR_FETCH_FAILURE_WARNING_KEY)
            save_state(processed_state)


def summary(
    settings: Settings,
    *,
    days: int,
    raw_output: Optional[Path] = None,
    notify: bool = True,
) -> None:
    now = datetime.now(tz=JST)
    logical_today = derive_business_day(now, settings.rollover_hours)

    if raw_output is not None:
        notify = False

    if not check_robots_allow(settings, summary_days=days):
        LOGGER.warning("Summary skipped due to robots.txt policy")
        detail = "robots.txt unavailable or denied"
        if raw_output:
            raw_output.parent.mkdir(parents=True, exist_ok=True)
            raw_output.write_text(
                json.dumps(
                    _build_summary_fetch_failure_raw_payload(
                        days=days,
                        logical_today=logical_today,
                        error_message=detail,
                    ),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            LOGGER.warning(
                "Summary source unavailable; wrote robots failure marker to %s",
                raw_output,
            )
        if notify:
            summary_title = STEP_SUMMARY_TITLES.get(days, f"Cheeks Summary {days}")
            header_title = "週次サマリー" if days == 7 else "月次サマリー"
            payload, fallback_text, sections = _build_fetch_failure_payload(
                title=f"Cheekschecker {header_title}",
                message="robots.txtにより今回の summary はスキップしました",
                detail=detail,
                target_url=settings.target_url,
            )
            append_step_summary(summary_title, sections, fallback_text)
            notify_slack(payload, settings)
        return

    try:
        html, entries, _, logical_today = read_observation(settings, summary_days=days)
    except CalendarFetchError as exc:
        if not settings.allow_fetch_failure:
            raise
        detail = _short_error_message(exc)
        if raw_output:
            raw_output.parent.mkdir(parents=True, exist_ok=True)
            raw_output.write_text(
                json.dumps(
                    _build_summary_fetch_failure_raw_payload(
                        days=days,
                        logical_today=logical_today,
                        error_message=detail,
                    ),
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            LOGGER.warning(
                "Summary source unavailable; wrote failure marker to %s detail=%s",
                raw_output,
                detail,
            )
        else:
            LOGGER.warning("Summary source unavailable detail=%s", detail)
        if notify:
            summary_title = STEP_SUMMARY_TITLES.get(days, f"Cheeks Summary {days}")
            header_title = "週次サマリー" if days == 7 else "月次サマリー"
            payload, fallback_text, sections = _build_fetch_failure_payload(
                title=f"Cheekschecker {header_title}",
                message="外部サイト取得失敗のため今回の summary はスキップしました",
                detail=detail,
                target_url=settings.target_url,
            )
            append_step_summary(summary_title, sections, fallback_text)
            notify_slack(payload, settings)
        return
    update_masked_history([e for e in entries if e.business_day == logical_today], settings=settings)
    bundle = select_summary_bundle(entries, logical_today=logical_today, days=days)
    raw_payload = _build_raw_summary_payload(bundle, logical_today=logical_today, days=days)

    if is_grid_source(settings.target_url):
        raw_payload["source_grid"] = True
    if raw_output:
        raw_output.parent.mkdir(parents=True, exist_ok=True)
        raw_output.write_text(json.dumps(raw_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        LOGGER.info("Summary raw dataset written to %s", raw_output)

    if not notify:
        LOGGER.info("Slack notification suppressed by flag")
        return

    dataset = public_summary.raw_dataset_from_dict(raw_payload)
    history_meta = load_masked_history()
    period_key = "weekly" if days == 7 else "monthly"
    try:
        context = public_summary.build_summary_context(
            period_key,
            dataset,
            history_meta,
            masking_config=settings.masking_config,
        )
    except Exception as exc:  # pragma: no cover - guard against malformed local artifacts
        LOGGER.exception("Failed to build public-safe summary context: %s", exc)
        context = None
    summary_title = STEP_SUMMARY_TITLES.get(days, f"Cheeks Summary {days}")
    header_title = "週次サマリー" if days == 7 else "月次サマリー"

    if context is None:
        payload, fallback_text, sections = public_summary.build_placeholder_summary_payload(
            f"Cheekschecker {header_title}",
            "No data for this period / 集計対象なし",
        )
    else:
        try:
            payload, fallback_text, sections = public_summary.build_slack_payload(
                context,
                header_title,
                logical_today=logical_today,
            )
        except Exception as exc:  # pragma: no cover - guard against unexpected summary shape
            LOGGER.exception("Failed to build public-safe summary Slack payload: %s", exc)
            payload, fallback_text, sections = public_summary.build_placeholder_summary_payload(
                f"Cheekschecker {header_title}",
                "public-safe summary could not be built / 集計対象なし",
            )

    append_step_summary(summary_title, sections, fallback_text)
    notify_slack(payload, settings)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cheeks calendar monitor")
    subparsers = parser.add_subparsers(dest="command", required=False)

    subparsers.add_parser("monitor-probe", help="Validate both business dates twice without posting or writing state")
    monitor_parser = subparsers.add_parser("monitor", help="Run monitoring notifications")
    monitor_parser.add_argument("--sanitized-output", type=Path, help="Path to save sanitized HTML")
    monitor_parser.add_argument("--external-tick", help="ISO timestamp of the independent scheduler event")

    diagnostic_parser = subparsers.add_parser(
        "monitor-diagnostic",
        help="Send a synthetic public-safe monitor Slack diagnostic",
    )
    diagnostic_parser.add_argument(
        "--scenario", choices=("monitor", "all"),
        default=os.getenv("MONITOR_DIAGNOSTIC_SCENARIO", "monitor"),
        help="Send one monitor sample or all notification states without changing live state",
    )

    summary_parser = subparsers.add_parser("summary", help="Send weekly/monthly summary")
    summary_parser.add_argument("--days", type=int, choices=[7, 30], required=True, help="Summary window in days")
    summary_parser.add_argument("--raw-output", type=Path, help="Path to store raw summary dataset")
    summary_parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Collect data without sending Slack notifications",
    )

    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    settings = load_settings()

    if args.command in {None, "monitor"}:
        sanitized_path = getattr(args, "sanitized_output", None)
        monitor(settings, output_sanitized=sanitized_path, external_tick=getattr(args, "external_tick", None))
    elif args.command == "monitor-probe":
        if not check_robots_allow(replace(settings, robots_enforce=True)):
            raise CalendarFetchError("Calendar probe blocked by source policy")
        _, _, _, first = read_observation(settings)
        _, _, _, second = read_observation(settings)
        if first != second:
            raise CalendarValidationError("Business date changed during probe")
        print(f"Validated twice: {first} and {first + timedelta(days=1)} (no state or notifications)")
    elif args.command == "monitor-diagnostic":
        if args.scenario == "all":
            send_slack_diagnostic_suite(settings)
        else:
            send_monitor_slack_diagnostic(settings)
    elif args.command == "summary":
        raw_output = getattr(args, "raw_output", None)
        summary(settings, days=args.days, raw_output=raw_output, notify=not args.no_notify)
    else:  # pragma: no cover - argparse guards
        parser.print_help()


if __name__ == "__main__":
    main()
