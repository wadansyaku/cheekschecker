"""Notification stage transition rules."""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from src.domain import DailyEntry


VALID_STAGES = {"none", "initial", "bonus"}


def coerce_stage(value: Any) -> str:
    if isinstance(value, str):
        lowered = value.lower()
        if lowered in VALID_STAGES:
            return lowered
    return "none"


def coerce_last_notified(value: Any) -> Optional[int]:
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def evaluate_stage_transition(
    entry: DailyEntry,
    prev_state: Optional[Dict[str, Any]],
    *,
    now_ts: int,
    cooldown_seconds: int,
    bonus_single_delta: int,
    bonus_ratio_threshold: float,
) -> Tuple[Optional[str], str, Optional[int]]:
    """Track the highest notified level for the current qualifying episode.

    The action labels this message, while stage records which levels it covered.
    The caller persists the current observation in met, even when no alert is due.
    """
    previous = prev_state or {}
    stage = coerce_stage(previous.get("stage"))
    last = coerce_last_notified(previous.get("last_notified_at"))

    if not entry.meets:
        # A single dip is not enough to re-arm. The cooldown is measured
        # from the last accepted notification, not the first missed reading.
        consecutive_misses = previous.get("met") is False
        cooled_down = last is None or now_ts - last >= cooldown_seconds
        if stage == "none" or (consecutive_misses and cooled_down):
            return None, "none", None
        return None, stage, last

    at_bonus = (
        entry.single_female >= entry.required_single + bonus_single_delta
        or entry.ratio >= bonus_ratio_threshold
    )
    if stage == "none":
        return "initial", "bonus" if at_bonus else "initial", now_ts
    if stage == "initial" and at_bonus:
        return "bonus", "bonus", now_ts
    return None, stage, last


__all__ = [
    "coerce_last_notified",
    "coerce_stage",
    "evaluate_stage_transition",
]
