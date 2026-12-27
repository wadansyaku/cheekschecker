#!/usr/bin/env python3
"""Build a self-contained review of synthetic Slack messages, entirely offline."""

from __future__ import annotations

import argparse
import html
import re
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import watch_cheeks as monitor
from src.calendar_parser import build_daily_entry
from src.notifications import normalize_slack_payload
from src.public_summary import (
    DailyRecord,
    RawDataset,
    build_placeholder_summary_payload,
    build_slack_payload,
    build_summary_context,
)

# Short navigation label, review note, palette. Keep the production payload
# separate from the explanatory captions used only on the preview page.
SCENES = {
    "予約状況の更新": (
        "初回通知",
        "通知条件を満たしたとき",
        "10月15日、単独女性3人で女性比率は40%。プッシュでは対象の営業日と通知の種類を伝え、人数は本文にだけ載せます。",
        "normal",
    ),
    "追加条件": (
        "追加通知",
        "女性の人数が変わらず、比率が上がったとき",
        "女性は6人のまま、全体が15人から12人に減って女性比率が40%から50%に上昇。追加条件のうち、今回は比率だけが該当します。",
        "normal",
    ),
    "判定保留": (
        "判定保留",
        "カレンダーを読み取れないとき",
        "最後の成功は19時10分。19時20分の確認では日付を検証できなかったため、現在の状況は不明です。予定を決める前に掲載元を確認します。",
        "warning",
    ),
    "監視の復旧": (
        "監視復旧",
        "当日と翌日を続けて2回確認できたとき",
        "19時40分に監視が復旧。停止中に条件を満たしたかは分かりません。新しい条件成立があれば別の通知が届きます。",
        "recovery",
    ),
    "週次サマリー": (
        "週次集計",
        "直近7日とその前の7日を比較できるとき",
        "今回は合計0人の日が1日あります。人数には7日すべてを含め、女性比率の計算には合計が1人以上の6日を使います。",
        "summary",
    ),
    "週次・データ不足": (
        "比較不足",
        "前の期間と比較できないとき",
        "参考例として、旧方式で4日分だけ観測できた場合を示します。未取得日は人数に加えず、前期比の増減も表示しません。",
        "summary",
    ),
    "取得失敗": (
        "集計失敗",
        "集計元のデータを取得できないとき",
        "取得に失敗したため、週次の集計値は不明です。古い記録からの推測や、0人としての集計は行いません。",
        "warning",
    ),
    "観測なし": (
        "観測なし",
        "集計に使える記録がないとき",
        "集計対象の記録が見つからない場合の表示例です。合計0人を確認できた日は、人数の観測として扱います。",
        "summary",
    ),
}


class _PreviewClock(datetime):
    """Freeze only the timestamp produced inside the warning renderer."""

    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 15, 19, 20, tzinfo=monitor.JST).astimezone(tz)


def _offline(payload: dict[str, Any]) -> dict[str, Any]:
    """Remove live destinations, including any inherited from the environment."""
    for block in payload["blocks"]:
        if block["type"] == "actions":
            for item in block["elements"]:
                item["url"] = "https://example.invalid/preview"
    payload["text"] = re.sub(r"https?://\S+", "［カレンダー］", payload["text"])
    return normalize_slack_payload(payload, payload["text"])[0]


def synthetic_payloads() -> dict[str, dict[str, Any]]:
    """Build display-only examples without reading secrets, files or live state."""
    today = date(2026, 10, 15)
    settings = monitor.Settings(
        target_url=monitor.DEFAULT_TARGET_URL,
        slack_webhook_url=None,
        female_min=3,
        female_ratio_min=0.3,
        min_total=None,
        exclude_keywords=(),
        include_dow=(),
        notify_mode="newly",
        ping_channel=False,
        cooldown_minutes=180,
        bonus_single_delta=2,
        bonus_ratio_threshold=0.5,
        ignore_older_than=1,
        notify_from_today=1,
        rollover_hours=dict(monitor.DEFAULT_ROLLOVER_HOURS),
        mask_level=1,
        robots_enforce=True,
        ua_contact=None,
        allow_fetch_failure=False,
        head_skip_max_age_minutes=180,
    )

    def alert(total: int, action: str, time: str) -> dict[str, Any]:
        entry = build_daily_entry(
            today,
            today.day,
            {"single_female": 3, "female": 6, "male": total - 6, "total": total},
            settings,
        )
        text, blocks = monitor._grid_message(
            [(entry, action)], [], [], settings, f"{today} {time} JST"
        )
        return {"text": text, "blocks": blocks}

    with patch.object(monitor, "datetime", _PreviewClock):
        warning, _, _ = monitor._build_fetch_failure_payload(
            title="予約の自動通知が止まっています",
            message="対象日を確認できません",
            detail="",
            category=monitor.CalendarValidationError.category,
            target_url=settings.target_url,
            detail_url="https://example.invalid/log",
            last_fetched_at="2026-10-15T19:10:00+09:00",
            consecutive_runs=1,
        )
    recovery, _, _ = monitor._build_fetch_recovery_payload(
        settings,
        recovered_at=datetime(2026, 10, 15, 19, 40, tzinfo=monitor.JST),
        consecutive_runs=2,
    )

    end = date(2026, 10, 19)
    current = [
        DailyRecord(
            end - timedelta(days=i),
            single,
            female,
            total,
            female / total if total else None,
        )
        for i, (single, female, total) in enumerate(
            [
                (3, 5, 12),
                (0, 0, 0),
                (4, 8, 18),
                (5, 9, 17),
                (3, 6, 12),
                (1, 4, 11),
                (3, 7, 13),
            ]
        )
    ]
    dataset = RawDataset(
        period_label="過去7日",
        window_days=7,
        logical_today=end,
        current=current,
        previous=[
            DailyRecord(end - timedelta(days=i), 2, 4, 10, 0.4) for i in range(7, 14)
        ],
        source_grid=True,
    )

    def weekly(data: RawDataset) -> dict[str, Any]:
        context = build_summary_context("weekly", data, {"days": {}})
        assert context is not None
        return build_slack_payload(context, "週次サマリー")[0]

    partial = replace(dataset, current=current[:4], previous=[], source_grid=False)
    payloads = {
        "予約状況の更新": alert(15, "initial", "18:40"),
        "追加条件": alert(12, "bonus", "19:10"),
        "判定保留": warning,
        "監視の復旧": recovery,
        "週次サマリー": weekly(dataset),
        "週次・データ不足": weekly(partial),
        "取得失敗": build_placeholder_summary_payload(
            "Cheekschecker 週次サマリー",
            "外部サイト取得失敗",
            source_unavailable=True,
        )[0],
        "観測なし": build_placeholder_summary_payload(
            "Cheekschecker 週次サマリー",
            "集計対象なし",
        )[0],
    }
    return {name: _offline(payload) for name, payload in payloads.items()}


def render_text(value: dict[str, Any]) -> str:
    text = html.escape(value.get("text", ""))
    if value.get("type") == "mrkdwn":
        text = re.sub(r"\*([^*\n]+)\*", r"<strong>\1</strong>", text)
    return text.replace("\n", "<br>")


def render_payload(payload: dict[str, Any]) -> str:
    payload, _ = normalize_slack_payload(payload, str(payload.get("text", "")))
    parts = []
    for block in payload.get("blocks", []):
        kind = block["type"]
        if kind == "header":
            parts.append(f"<h3>{render_text(block['text'])}</h3>")
        elif kind == "context":
            parts.append(
                '<p class="context">'
                + "<br>".join(render_text(item) for item in block["elements"])
                + "</p>"
            )
        elif kind == "section":
            if "text" in block:
                parts.append(f"<p>{render_text(block['text'])}</p>")
            if "fields" in block:
                parts.append(
                    '<div class="fields">'
                    + "".join(f"<p>{render_text(item)}</p>" for item in block["fields"])
                    + "</div>"
                )
        elif kind == "divider":
            parts.append("<hr>")
        elif kind == "actions":
            buttons = []
            for item in block["elements"]:
                css = ' class="primary"' if item.get("style") == "primary" else ""
                buttons.append(
                    f'<button type="button"{css} disabled aria-disabled="true" title="表示例のため移動しません">'
                    f"{render_text(item['text'])}</button>"
                )
            parts.append('<div class="actions">' + "".join(buttons) + "</div>")
    return "\n".join(parts)


def _scene(index: int, key: str, payload: dict[str, Any]) -> str:
    _label, heading, note, theme = SCENES[key]
    lines = payload["text"].splitlines()
    visible = html.escape("\n".join(lines[:3])).replace("\n", "<br>")
    if len(lines) > 3:
        more = html.escape("\n".join(lines[3:]).strip()).replace("\n", "<br>")
        visible += f"<details><summary>続きを読む</summary><div>{more}</div></details>"
    return f"""
<article id="s{index}" data-theme="{theme}" aria-labelledby="title-{index}">
  <div class="caption">
    <span class="index">{index + 1:02} / {len(SCENES):02}</span>
    <h2 id="title-{index}">{html.escape(heading)}</h2>
  </div>
  <div class="comparison">
    <div class="left">
      <section class="push" aria-label="プッシュ通知の表示例">
        <div class="label"><b>プッシュ通知</b><span>冒頭の表示例</span></div>
        <div class="phone">
          <div class="banner">
            <div class="sender"><i aria-hidden="true">C</i>Cheekschecker</div>
            <div class="description">{visible}</div>
          </div>
        </div>
      </section>
      <aside><b>読み方</b><p>{html.escape(note)}</p></aside>
    </div>
    <section class="frame" aria-label="Slack 本文の表示例">
      <div class="label"><b>Slack 本文</b><span>ボタンは表示のみ</span></div>
      <div class="message">{render_payload(payload)}</div>
    </section>
  </div>
</article>"""


def build_preview() -> str:
    payloads = synthetic_payloads()
    buttons = "".join(
        f'<button type="button" data-scene="s{i}" aria-controls="s{i}" aria-pressed="{str(i == 0).lower()}">{html.escape(SCENES[key][0])}</button>'
        for i, key in enumerate(payloads)
    )
    scenes = "".join(
        _scene(i, key, payload) for i, (key, payload) in enumerate(payloads.items())
    )
    return _HEAD + buttons + _CONTROLS + scenes + _END


_HEAD = """<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Cheekschecker · 通知プレビュー</title>
<style>
*{box-sizing:border-box}
:root{--paper:#f5f6f4;--ink:#172d30;--muted:#526265;--accent:#125751;--line:#d5dfdc}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.7 -apple-system,BlinkMacSystemFont,"Hiragino Sans","Yu Gothic",sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
main{max-width:1128px;margin:0 auto;padding:0 40px 36px}
header,.brand,.tools,.label,.caption,.sender,.switch{display:flex;align-items:center}
header,.label,.tools{justify-content:space-between}
header{min-height:76px;border-bottom:1px solid var(--line);gap:12px}
.brand{gap:10px;font:bold 19px/1.2 system-ui;letter-spacing:-.04em}
.mark,.sender i{background:var(--accent);border-radius:9px;width:30px;height:30px;color:white;text-align:center;font:700 19px/30px system-ui}
.status{font-size:13px;color:var(--muted)}
.status:before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;background:#298971;margin-right:8px;vertical-align:2px}
h1,h2,h3,p{margin:0}h1{font-size:clamp(25px,3.4vw,36px);letter-spacing:-.04em;line-height:1.35}
.tools{margin:28px 0 22px;gap:12px;flex-wrap:wrap}
button{font:inherit;color:inherit;line-height:1.4;cursor:pointer;appearance:none;background:none;border:0}
button:focus-visible,summary:focus-visible{outline:3px solid #1d5fb0;outline-offset:3px}
.switch,nav{display:none}.interactive .switch,.interactive nav{display:grid}
.switch{background:#e4eae7;border-radius:10px;padding:4px;grid-template-columns:1fr 1fr;align-self:center}
.switch button{min-height:36px;padding:6px 12px;border-radius:7px;color:#46585a;font-size:13px}
.switch button[aria-pressed=true]{background:white;color:var(--ink);box-shadow:0 1px 4px #223c3617;font-weight:700}
nav{grid-template-columns:repeat(8,1fr);gap:6px}
nav button{font-size:14px;background:#fff;min-height:46px;border:1px solid var(--line);border-radius:9px;color:#3b5152;padding:6px 4px}
nav button:hover{border-color:#688781}nav button[aria-pressed=true]{background:var(--accent);color:white;border-color:var(--accent);font-weight:bold}
article{--tint:#d9e9e4;--tone:#195e52}
article[data-theme=warning]{--tint:#f2e6d9;--tone:#8c451c}
article[data-theme=recovery]{--tint:#d7ebed;--tone:#0e5963}
article[data-theme=summary]{--tint:#e2e3ef;--tone:#46467c}
.caption{gap:13px;margin:30px 0 18px;align-items:baseline}
.index{font:bold 12px/1.4 system-ui;letter-spacing:.07em;color:var(--tone);white-space:nowrap}
h2{font-size:19px;line-height:1.5}
.comparison{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,3fr);gap:30px}
.label{font-size:15px;margin-bottom:10px;gap:8px}.label span{font-size:12px;color:var(--muted)}
.phone{background:linear-gradient(135deg,var(--tint),#eef2ef);padding:24px 18px;border-radius:16px}
.banner{margin:auto;max-width:375px;background:#ffffffed;border:1px solid #fff;border-radius:17px;padding:16px;box-shadow:0 6px 16px #2039330d}
.sender{font:650 14px/1.5 system-ui;gap:8px;margin-bottom:9px}
.sender i{font-size:14px;width:22px;height:22px;line-height:22px;border-radius:6px;background:var(--tone)}
.description{font-size:14px;line-height:1.65;text-wrap:balance}
summary{cursor:pointer;font-weight:bold;color:var(--tone);padding:8px 0 4px;font-size:13px}
aside{margin:23px 4px 0;font-size:14px;color:#485b5b}
aside b{color:var(--tone);font-size:13px}aside p{margin-top:5px}
.frame,.left,section{min-width:0}.frame{container-type:inline-size}
.message{background:white;padding:24px 26px 26px;border:1px solid var(--line);border-radius:16px}
.message h3{text-wrap:balance;font-size:19px;line-height:1.55;letter-spacing:-.015em}
.message .context{font-size:13px;color:var(--muted);line-height:1.65}
.message>*+*{margin-top:14px}.message strong{font-weight:700;color:#111e21}
.fields{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.actions{display:flex;flex-wrap:wrap;gap:8px;border-top:1px solid #e5ebe8;padding-top:18px;margin-top:20px}
.actions button{padding:9px 12px;border-radius:6px;font-size:13px;font-weight:bold;border:1px solid #bac9c5;color:#354b4e;opacity:1;cursor:default;max-width:100%;-webkit-text-fill-color:currentColor}
.actions .primary{background:#167054;color:white;border-color:#167054}
.mobile .comparison{grid-template-columns:repeat(2,minmax(0,375px));justify-content:center}
.mobile .fields{grid-template-columns:1fr}
footer{margin-top:34px;border-top:1px solid var(--line);padding-top:18px;font-size:12px;color:var(--muted)}
@container (max-width:480px){.message{padding:18px}.message h3{font-size:17px}.fields{grid-template-columns:1fr;gap:12px}}
@media(max-width:890px){main{padding-inline:24px}nav{grid-template-columns:repeat(4,1fr)}.comparison{gap:20px;grid-template-columns:minmax(0,4fr) minmax(0,5fr)}}
@media(max-width:700px){
main{padding-inline:16px}header{min-height:64px}.brand{font-size:16px;gap:7px}.mark{font-size:17px;width:26px;height:26px;line-height:26px}
.status{font-size:11px}.status:before{display:none}.tools{margin:20px 0 16px}
nav{gap:5px}nav button{min-height:44px;font-size:13px}
.caption{margin:22px 0 14px;gap:8px}h2{font-size:16px}.index{font-size:10px}
.comparison,.mobile .comparison{grid-template-columns:minmax(0,1fr);gap:20px}.mobile .comparison{max-width:375px;margin-inline:auto}
.left{display:contents}.push{order:0}.frame{order:1}aside{order:2;margin:0 2px}
.phone{padding:14px}.banner{padding:13px}.label{margin-bottom:6px}.message{padding:17px}.fields{grid-template-columns:1fr}
footer{margin-top:24px}}
@media(max-width:445px){.interactive .switch{display:none}.description{font-size:13px}.message{font-size:14px}}
@media(max-width:355px){.brand{font-size:14px}.status{font-size:10px}.index{display:none}nav button{font-size:12px}}
@media print{.interactive .switch,.interactive nav,.status:before{display:none}article[hidden]{display:block!important}article{break-before:page}article:first-of-type{break-before:auto}body{background:white}.comparison,.mobile .comparison{grid-template-columns:2fr 3fr}}
</style></head><body><main>
<header><div class="brand"><span class="mark" aria-hidden="true">C</span>Cheekschecker</div>
<span class="status">架空データのみ · 実送信なし</span></header>
<div class="tools"><h1>通知プレビュー</h1><div class="switch" role="group" aria-label="本文の表示幅">
<button type="button" id="wide" aria-pressed="true">標準幅</button>
<button type="button" id="mobile" aria-pressed="false">375px</button>
</div></div>
<nav aria-label="通知シナリオ">"""

_CONTROLS = """</nav><div aria-live="polite">"""

_END = """</div>
<footer>すべて架空の表示例です。実装と同じ文面を使い、リンク先は伏せています。Slack の通知バナーや読み上げ、本文の折り返しは端末の設定で変わります。外部への移動や送信はできません。</footer>
</main>
<script>
const cases=[...document.querySelectorAll('[data-scene]')];
const articles=[...document.querySelectorAll('article')];
function selectCase(button){
  for(const b of cases)b.setAttribute('aria-pressed',String(b===button));
  for(const a of articles)a.hidden=a.id!==button.dataset.scene;
}
cases.forEach((button,i)=>{
  button.addEventListener('click',()=>selectCase(button));
  button.addEventListener('keydown',event=>{
    const move={ArrowLeft:i-1,ArrowRight:i+1,Home:0,End:cases.length-1}[event.key];
    if(typeof move!=='number')return;
    event.preventDefault();
    const next=cases[(move+cases.length)%cases.length];
    next.focus();selectCase(next);
  });
});
const widthButtons=['wide','mobile'].map(id=>document.getElementById(id));
for(const b of widthButtons)b.addEventListener('click',()=>{
  document.body.classList.toggle('mobile',b.id==='mobile');
  widthButtons.forEach(w=>w.setAttribute('aria-pressed',String(w===b)));
});
selectCase(cases[0]);
document.body.classList.add('interactive');
</script></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=ROOT / "notification_preview.html"
    )
    args = parser.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(build_preview(), encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    main()
