"""The preview must stay offline, deterministic and independent of user data."""

import json
import sys

import pytest
from bs4 import BeautifulSoup

from scripts import preview_notifications as preview


def test_preview_never_fetches_posts_or_includes_live_targets(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected side effect in preview")

    for name in (
        "notify_slack",
        "check_robots_allow",
        "load_settings",
        "load_state",
        "load_masked_history",
        "save_state",
        "fetch_calendar_html",
        "update_masked_history",
    ):
        monkeypatch.setattr(preview.monitor, name, forbidden)
    for key in (
        "TARGET_URL",
        "SLACK_WEBHOOK_URL",
        "GITHUB_REPOSITORY",
        "GITHUB_REF_NAME",
    ):
        monkeypatch.setenv(key, "https://private.invalid/HIDDEN_VALUE")
    page = preview.build_preview()
    assert page == preview.build_preview()
    assert not any(
        value in page
        for value in (
            "HIDDEN_VALUE",
            "http://",
            "https://",
            "<!channel>",
            "cheeks.nagoya",
            "githubusercontent",
        )
    )
    assert "架空データのみ" in page and "実送信なし" in page
    raw = json.dumps(preview.synthetic_payloads(), ensure_ascii=False)
    assert "HIDDEN_VALUE" not in raw and "cheeks.nagoya" not in raw
    doc = BeautifulSoup(page, "html.parser")
    assert not doc.select("[href], [src], form, .actions button:not([disabled])")
    assert "default-src 'none'" in page


def test_grid_cases_keep_details_out_of_push_and_show_real_decision_text():
    cases = preview.synthetic_payloads()
    first, bonus = cases["予約状況の更新"], cases["追加条件"]
    assert "通知条件が成立" in first["text"] and "追加条件が成立" in bonus["text"]
    for payload in (first, bonus):
        assert all(key not in payload["text"] for key in ("女性", "人", "%"))
        assert "10/15（木）営業分" in payload["text"]
        assert "女性 6人" in preview.render_payload(payload)
    assert "全体 15人" in preview.render_payload(first)
    assert "全体 12人" in preview.render_payload(bonus)
    assert "女性比率50%以上" in preview.render_payload(bonus)


def test_warning_recovery_and_summary_states_are_distinguishable():
    cases = preview.synthetic_payloads()
    warning = cases["判定保留"]["text"]
    assert "2026-10-15 19:20 JST" in warning and "2026-10-15 19:10 JST" in warning
    assert "停止中の変化は不明" in cases["監視の復旧"]["text"]
    weekly = cases["週次サマリー"]["text"]
    assert "今回 7/7日" in weekly and "今回 6日 / 前期 7日" in weekly
    assert "比較データ不足" in cases["週次・データ不足"]["text"]
    assert "未取得" in cases["取得失敗"]["text"]
    assert "観測なし" in cases["観測なし"]["text"]


def test_every_case_has_two_views_and_unique_controls():
    doc = BeautifulSoup(preview.build_preview(), "html.parser")
    buttons = doc.select("nav button[data-scene]")
    assert len(buttons) == len(doc.select("article")) == 8
    assert len(doc.select("nav [aria-pressed=true]")) == 1
    assert doc.select_one("#wide") and doc.select_one("#mobile")
    for button in buttons:
        case = doc.find("article", id=button["aria-controls"])
        assert case and case["id"] == button["data-scene"]
        assert case.select_one(".push .description") and case.select_one(
            ".frame .message"
        )
    assert doc.select_one("details summary")


def test_cli_keeps_output_option(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "review.html"
    monkeypatch.setattr(
        sys, "argv", ["preview_notifications.py", "--output", str(target)]
    )
    preview.main()
    assert target.read_text(encoding="utf-8") == preview.build_preview()


def test_untrusted_display_text_is_escaped():
    result = preview.render_text(
        {"type": "mrkdwn", "text": "*例*\n<script>unsafe()</script>"}
    )
    assert result == "<strong>例</strong><br>&lt;script&gt;unsafe()&lt;/script&gt;"
