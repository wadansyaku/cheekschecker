#!/usr/bin/env python3
"""Report scheduling gaps separately from successful checks and source fetches."""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter
from datetime import UTC, datetime
from itertools import pairwise
from math import ceil
from pathlib import Path
from typing import Any


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _measurement(value: Any, now: datetime) -> tuple[datetime | None, str]:
    parsed = _time(value)
    if parsed is None:
        return None, "missing" if value is None else "invalid"
    if parsed > now:
        return None, "future"
    return parsed, "valid"


def _age(parsed: datetime | None, now: datetime) -> float | None:
    return (now - parsed).total_seconds() / 60 if parsed is not None else None


def _rounded(value: float | None) -> float | None:
    return round(value, 2) if value is not None else None


def _freshness(minutes: float | None) -> str:
    if minutes is None:
        return "unknown"
    return "overdue" if minutes > 30 else "recent"


def _gap_metrics(times: list[datetime]) -> dict[str, Any]:
    gaps = sorted((end - start).total_seconds() / 60 for start, end in pairwise(times))
    return {
        "interval_count": len(gaps),
        "median": round(statistics.median(gaps), 2) if gaps else None,
        "p95": round(gaps[ceil(0.95 * len(gaps)) - 1], 2) if gaps else None,
        "maximum": round(gaps[-1], 2) if gaps else None,
        "over_15_minutes": sum(gap > 15 for gap in gaps),
        "over_30_minutes": sum(gap > 30 for gap in gaps),
    }


def _window(times: list[datetime]) -> list[str] | None:
    return [times[0].isoformat(), times[-1].isoformat()] if times else None


def _outage_status(
    failure: dict[str, Any], fetched: datetime | None, now: datetime
) -> str:
    # A successful read is checkpointed before posting the recovery notice.
    # The old warning streak may therefore outlive the actual source outage.
    failed_at, _ = _measurement(failure.get("last_seen_at"), now)
    warned_at, _ = _measurement(failure.get("last_warned_at"), now)
    if failed_at is None:
        return "failure_or_recovery_pending"
    if fetched is not None and fetched > failed_at:
        if warned_at is not None and warned_at <= failed_at:
            return "recovery_notice_pending"
        return "failure_or_recovery_pending"
    return "fetch_failed"


def build_report(
    runs: dict[str, Any],
    state: dict[str, Any],
    *,
    now: datetime,
    history: list[Any] | None = None,
) -> dict[str, Any]:
    """Do not infer successful reads from workflow outcomes, ticks or HEAD checks.

    History is a series of monitor_state snapshots. Incomplete snapshots can
    overestimate gaps. The report measures only the observed time window.
    """
    scheduled = [
        run
        for run in runs.get("workflow_runs", [])
        if isinstance(run, dict) and run.get("event") == "schedule"
    ]
    starts = sorted(
        time
        for run in scheduled
        if (time := _time(run.get("created_at"))) is not None and time <= now
    )
    gaps = _gap_metrics(starts)
    fetched, fetch_status = _measurement(state.get("last_fetched_at"), now)
    checked, check_status = _measurement(state.get("last_checked_at"), now)
    if check_status == "missing" and fetched is not None:
        checked, check_status = fetched, "fetch_fallback"
    check_age = _age(checked, now)
    fetch_age = _age(fetched, now)
    warning = state.get("warning_throttle")
    failure = (
        warning.get("monitor_fetch_failure") if isinstance(warning, dict) else None
    )
    failure = failure if isinstance(failure, dict) else {}
    streak = failure.get("consecutive_runs")
    pending = type(streak) is int and streak > 0

    # A failed run or summary may copy the previous successful timestamp.
    # Deduplicate the same instant across these snapshots and time zones.
    samples: set[datetime] = set()
    if fetched is not None:
        samples.add(fetched.astimezone(UTC))
    rejected = 0
    for snapshot in history or ():
        value = snapshot.get("last_fetched_at") if isinstance(snapshot, dict) else None
        stamp, _ = _measurement(value, now)
        if stamp is None:
            rejected += 1
        else:
            samples.add(stamp.astimezone(UTC))
    times = sorted(samples)
    return {
        "generated_at": now.isoformat(),
        "scheduled_run_count": len(scheduled),
        "scheduled_conclusions": dict(
            Counter(str(run.get("conclusion") or "unfinished") for run in scheduled)
        ),
        "scheduled_created_window": _window(starts),
        "scheduled_excluded_times": len(scheduled) - len(starts),
        "scheduled_gap_minutes": gaps,
        "successful_check_age_minutes": _rounded(check_age),
        "successful_fetch_age_minutes": _rounded(fetch_age),
        "check_time_status": check_status,
        "fetch_time_status": fetch_status,
        "successful_fetch_count": len(times),
        "successful_fetch_window": _window(times),
        "successful_fetch_gap_minutes": _gap_metrics(times) if len(times) > 1 else None,
        "excluded_history_entries": rejected if history is not None else None,
        "outage_status": _outage_status(failure, fetched, now) if pending else "none",
        "source_status": "failure_or_recovery_pending"
        if pending
        else _freshness(fetch_age),
        "current_check_status": _freshness(check_age),
        "historical_schedule_status": (
            "unknown"
            if not gaps["interval_count"]
            else "delayed"
            if gaps["over_30_minutes"]
            else "regular"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs", type=Path, required=True, help="GitHub workflow runs API JSON"
    )
    parser.add_argument(
        "--state", type=Path, required=True, help="Public monitor state JSON"
    )
    parser.add_argument(
        "--history",
        type=Path,
        help="Optional JSON array of monitor_state snapshots with last_fetched_at. "
        "Include every checkpoint to avoid overstating gaps. The current state is included.",
    )
    parser.add_argument(
        "--now", help="Timezone-aware ISO time for reproducible analysis"
    )
    args = parser.parse_args()
    now = _time(args.now) if args.now else datetime.now(tz=UTC)
    if now is None:
        parser.error("--now must be timezone-aware ISO time")
    history = None
    if args.history:
        history = json.loads(args.history.read_text(encoding="utf-8"))
        if not isinstance(history, list):
            parser.error(
                "--history must contain a JSON array of monitor state snapshots"
            )
    report = build_report(
        json.loads(args.runs.read_text(encoding="utf-8")),
        json.loads(args.state.read_text(encoding="utf-8")),
        now=now,
        history=history,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
