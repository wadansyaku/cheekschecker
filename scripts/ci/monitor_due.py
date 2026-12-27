"""Make a cheap decision after syncing main, before dependency setup or a fetch."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _business_date(now: datetime, hours: dict[str, int]):
    local = now.astimezone(JST)
    return local.date() - timedelta(days=int(local.hour < hours[DAYS[local.weekday()]]))


def due_reason(state: dict[str, Any], now: datetime, hours: dict[str, int]) -> str:
    """Only suppress work proven redundant. Never advance a timestamp here."""
    try:
        warning = state["warning_throttle"]["monitor_fetch_failure"]
        if (
            type(warning["consecutive_runs"]) is not int
            or warning["consecutive_runs"] < 0
        ):
            return "unknown"
        pending = warning["consecutive_runs"] > 0
        stamp = warning["last_seen_at"] if pending else state["last_fetched_at"]
        previous = datetime.fromisoformat(stamp)
        if previous.tzinfo is None or previous > now:
            return "unknown"
        if _business_date(previous, hours) != _business_date(now, hours):
            return "business_date_changed"
        if now - previous < timedelta(minutes=4 if pending else 8):
            return "recent_attempt" if pending else "recent_fetch"
        return "retry" if pending else "due"
    except (KeyError, TypeError, ValueError, OverflowError):
        return "unknown"


def main() -> None:
    state = json.loads(Path("monitor_state.json").read_text(encoding="utf-8"))
    result = due_reason(
        state, datetime.now(JST), json.loads(os.environ["ROLLOVER_HOURS_JSON"])
    )
    skip = result in ("recent_fetch", "recent_attempt")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print("due=" + ("false" if skip else "true"), file=output)
    print(f"Cadence decision: {result}")
    if skip:
        label = (
            "直近8分以内に取得済み"
            if result == "recent_fetch"
            else "前回の失敗から4分未満"
        )
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            print(
                f"**今回の取得は省略しました**　{label}です。最終成功時刻は更新していません。\n",
                file=summary,
            )


if __name__ == "__main__":
    main()
