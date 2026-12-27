"""Append a Japanese, timestamp-only monitor report to the Actions step summary."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.report_monitor_health import _gap_metrics, _measurement, build_report

STATE = "monitor_state.json"
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
FRESH = timedelta(minutes=15)
JST = timezone(timedelta(hours=9))
# Up to two ten-minute clocks plus manual checks. Truncation is shown as unknown.
LIMIT = 320


def _git(*args: str, data: bytes = b"") -> bytes:
    return subprocess.check_output(
        ["git", *args], input=data, stderr=subprocess.DEVNULL, timeout=10
    )


def _decode(data: bytes) -> dict[str, Any]:
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise TypeError("invalid state")
    return obj


def read_history(now: datetime) -> tuple[set[datetime], datetime]:
    """Read state versions with two Git calls. Commit times bound the search only."""
    lines = _git(
        "log",
        "--first-parent",
        "--format=%ct %H",
        "-n",
        str(LIMIT),
        "HEAD",
        "--",
        STATE,
    ).splitlines()
    versions = []
    for line in lines:
        epoch, revision = line.split()
        committed = datetime.fromtimestamp(int(epoch), UTC)
        versions.append((committed, revision))
        if committed <= now - DAY:
            break  # Include the last checkpoint before the rolling window.
    if not versions:
        return set(), now
    request = b"".join(sha + b":" + STATE.encode() + b"\n" for _, sha in versions)
    stream = io.BytesIO(_git("cat-file", "--batch", data=request))
    samples: set[datetime] = set()
    known_since = versions[-1][0]
    for committed, _ in versions:
        _, kind, length = stream.readline().split()
        if kind != b"blob":
            raise ValueError("invalid state version")
        contents = stream.read(int(length))
        if stream.read(1) != b"\n":
            raise ValueError("truncated state")
        try:
            value = _decode(contents).get("last_fetched_at")
        except (ValueError, TypeError):
            value = None
        # Git truncates fractional seconds. A later record cannot prove a
        # successful fetch at a time that was still in the future in this commit.
        stamp, _ = _measurement(value, min(now, committed + timedelta(seconds=1)))
        if stamp is None or committed > now:
            known_since = max(known_since, committed + timedelta(seconds=1))
        else:
            samples.add(stamp.astimezone(UTC))
    return samples, known_since


def fresh_percent(samples: list[datetime], now: datetime) -> float:
    """Length of the union of [success, success + 15 min] clipped to 24 h."""
    end = now - DAY
    fresh = timedelta()
    for sample in sorted(samples):
        until = min(now, sample + FRESH)
        if until > end:
            fresh += until - max(end, sample)
            end = until
    return 100 * fresh / DAY


def _duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return "1分未満"
    if minutes < 60:
        return f"{minutes}分"
    hours, remainder = divmod(minutes, 60)
    return f"{hours}時間{remainder}分" if remainder else f"{hours}時間"


def _hour_table(
    samples: list[datetime], start: datetime, known_since: datetime
) -> list[str]:
    # Adjacent half-open hours. Include the evaluation instant in the last bin.
    counts = [0] * 24
    for stamp in samples:
        counts[min(23, (stamp - start) // HOUR)] += 1
    table = [
        "| 起点（JST） | +0h | +1h | +2h | +3h |",
        "|:--|--:|--:|--:|--:|",
    ]
    for offset in range(0, 24, 4):
        cells = []
        for hour in range(offset, offset + 4):
            count = counts[hour]
            if start + hour * HOUR < known_since:
                cells.append(f"≥{count}" if count else "？")
            else:
                cells.append(f"**{count}**" if count else "—")
        origin = (start + offset * HOUR).astimezone(JST)
        table.append(f"| {origin:%m/%d %H:%M:%S} | " + " | ".join(cells) + " |")
    return table


def render(
    state: dict[str, Any], history: set[datetime], known_since: datetime, now: datetime
) -> str:
    """Never interpolate file contents, URLs, exception messages or Git metadata."""
    start = now - DAY
    report = build_report({}, state, now=now)
    latest, reason = _measurement(state.get("last_fetched_at"), now)
    samples = set(history)
    if latest is not None:
        latest = latest.astimezone(UTC)
        samples.add(latest)
        detail = f"{latest.astimezone(JST):%Y/%m/%d %H:%M:%S} JST"
        status = "取得から15分以内" if now - latest <= FRESH else "取得から15分超"
    else:
        detail = {
            "missing": "取得未確認",
            "invalid": "時刻の形式不正",
            "future": "未来の時刻を除外",
        }[reason]
        status = "取得時刻不明"
    outage = {
        "fetch_failed": "取得に失敗",
        "recovery_notice_pending": "取得再開・復旧通知待ち",
        "failure_or_recovery_pending": "障害または復旧通知待ち",
    }.get(report["outage_status"])
    if outage:
        status = outage
    if latest is None or (history and latest < max(history)):
        known_since = now
        if latest is not None:
            status = "最新の状態と履歴が不一致"
    stamps = sorted(stamp for stamp in samples if stamp <= now)
    visible = [stamp for stamp in stamps if stamp >= start]
    gaps = _gap_metrics(visible)
    if gaps["interval_count"]:
        interval = f"中央値 {gaps['median']:g}分、最大 {gaps['maximum']:g}分"
    else:
        interval = "成功が2回未満のため不明"
    if known_since <= start:
        percent = fresh_percent(stamps, now)
        coverage = (
            "<0.1%"
            if 0 < percent < 0.05
            else ">99.9%"
            if 99.95 <= percent < 100
            else f"{percent:.1f}%"
        )
        longest = max(b - a for a, b in pairwise([start, *visible, now]))
        blank = _duration(longest)
    else:
        coverage = blank = "不明（履歴不足）"
    lines = [
        "## カレンダー監視の記録",
        "",
        f"**{status}**　最終取得　{detail}",
        "",
        f"直近24時間　{start.astimezone(JST):%Y/%m/%d %H:%M:%S} ～ {now.astimezone(JST):%Y/%m/%d %H:%M:%S} JST",
        "",
        f"- 最終取得から15分以内だった時間の割合　**{coverage}**",
        f"- 取得成功の記録　{len(visible)}回（間隔　{interval}）",
        f"- 最長の取得空白（期間の両端を含む）　{blank}",
        "",
        "各行の起点から1時間ごとの取得成功回数。— は記録なし、？ は履歴不足、≥ は確認できた最少回数です。",
        "",
        *_hour_table(visible, start, known_since),
        "",
        "監視の保存状態と今回の状態にある本文取得時刻を重複なく集計しました。起動・投稿回数や未保存の取得は含みません。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    now = datetime.now(UTC)
    try:
        history, known_since = read_history(now)
    except (ValueError, TypeError, OSError, subprocess.SubprocessError, OverflowError):
        history, known_since = set(), now
    try:
        state = _decode(Path(STATE).read_bytes())
    except (ValueError, TypeError, OSError):
        state = {}
    summary = render(state, history, known_since, now)
    path = os.getenv("GITHUB_STEP_SUMMARY")
    if not path:
        print(summary)
        return 0
    try:
        with Path(path).open("a", encoding="utf-8") as handle:
            handle.write("\n" + summary + "\n")
    except OSError:
        print("::warning::監視記録を追記できませんでした。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
