import io
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from scripts.ci import append_monitor_health as health

NOW = datetime(2026, 12, 31, 15, tzinfo=UTC)
START = NOW - health.DAY
MINUTE = timedelta(minutes=1)


def state(when):
    return {"last_fetched_at": when.isoformat(), "days": {"SECRET": "OMIT"}}


def test_union_clips_both_edges_and_includes_carryover():
    samples = [
        START - 10 * MINUTE,
        NOW - 20 * MINUTE,
        NOW - 10 * MINUTE,
        NOW,
    ]
    assert health.fresh_percent(samples, NOW) == pytest.approx(100 * 25 / 1440)
    assert health.fresh_percent([START - 15 * MINUTE, NOW], NOW) == 0
    assert (
        health.fresh_percent([START + i * MINUTE for i in range(0, 1440, 15)], NOW)
        == 100
    )


def test_two_git_reads_stop_at_anchor_without_disclosing_data(monkeypatch):
    old = START - 5 * MINUTE
    stamps = [NOW, NOW - 20 * MINUTE, old, old - health.DAY]
    log = b"".join(
        f"{int(stamp.timestamp())} {i}\n".encode() for i, stamp in enumerate(stamps)
    )

    def version(stamp):
        data = json.dumps(state(stamp), indent=2).encode()
        return f"abc blob {len(data)}\n".encode() + data + b"\n"

    git = Mock(side_effect=[log, b"".join(version(t) for t in stamps[:3])])
    monkeypatch.setattr(health, "_git", git)
    samples, known = health.read_history(NOW)
    assert samples == set(stamps[:3]) and known == old
    assert git.call_count == 2
    assert git.call_args.kwargs["data"] == (
        b"0:monitor_state.json\n1:monitor_state.json\n2:monitor_state.json\n"
    )
    text = health.render(state(NOW), samples, known, NOW)
    assert "SECRET" not in text and "OMIT" not in text
    assert "2026/12/31 00:00:00 ～ 2027/01/01 00:00:00 JST" in text
    assert "取得成功の記録　2回" in text
    assert "中央値 20分" in text
    assert "最長の取得空白（期間の両端を含む）　23時間40分" in text
    assert "1.7%" in text
    assert "| 12/31 20:00:00 | — | — | — | **2** |" in text


def test_uncommitted_fetch_counts_once_and_bins_disambiguate_hour_boundaries():
    history = {START - health.DAY, START, START + health.HOUR, NOW - health.HOUR}
    text = health.render(state(NOW), history, START, NOW)
    assert "取得成功の記録　4回" in text
    assert "| 12/31 00:00:00 | **1** | **1** | — | — |" in text
    assert "| 12/31 20:00:00 | — | — | — | **2** |" in text
    assert "最大 1320分" in text


def test_known_outage_does_not_claim_history_is_missing():
    old = START - health.DAY
    report = health.render(state(old), {old}, old, NOW)
    assert "**0.0%**" in report
    assert "24時間" in report and "取得成功の記録　0回" in report
    assert report.count(" — |") == 24
    assert "成功が2回未満のため不明" in report


def test_first_run_reports_unknown_hours_not_zeroes():
    report = health.render(state(NOW), set(), NOW, NOW)
    assert "履歴不足" in report and "0.0%" not in report
    assert report.count(" ？ |") == 23 and "≥1" in report
    assert "取得成功の記録　1回" in report


def test_corrupt_or_future_snapshot_never_confirms_coverage(monkeypatch):
    log = f"{int(NOW.timestamp())} a\n{int(START.timestamp())} b\n".encode()
    invalid = json.dumps(state(NOW + MINUTE)).encode()
    batch = (
        b"a blob 1\n{\nb blob " + str(len(invalid)).encode() + b"\n" + invalid + b"\n"
    )
    monkeypatch.setattr(health, "_git", Mock(side_effect=[log, batch]))
    stamps, known = health.read_history(NOW)
    assert not stamps and known > START
    assert "未来の時刻を除外" in health.render(state(NOW + MINUTE), stamps, known, NOW)
    assert "取得未確認" in health.render({}, stamps, known, NOW)


def test_recovery_delivery_is_not_source_failure():
    warning = {
        "monitor_fetch_failure": {
            "last_seen_at": (NOW - 5 * MINUTE).isoformat(),
            "last_warned_at": (NOW - 5 * MINUTE).isoformat(),
            "consecutive_runs": 1,
        }
    }
    s = {"warning_throttle": warning, **state(NOW - 10 * MINUTE)}
    assert "取得に失敗" in health.render(s, set(), START, NOW)
    assert "復旧通知待ち" in health.render({**s, **state(NOW)}, set(), START, NOW)


def test_summary_writes_only_safe_text_even_if_git_fails(monkeypatch):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", "output")
    monkeypatch.setattr(health, "_git", Mock(side_effect=OSError("SECRET")))
    monkeypatch.setattr(
        health.Path, "read_bytes", lambda path: b'{"last_fetched_at":"SECRET"}'
    )
    output = io.StringIO()
    fake_open = Mock(return_value=output)
    monkeypatch.setattr(health.Path, "open", fake_open)
    value = output.getvalue
    monkeypatch.setattr(output, "close", lambda: None)
    assert health.main() == 0
    assert fake_open.call_args.args == ("a",)
    assert "履歴不足" in value() and "SECRET" not in value()
