import json
from pathlib import Path

import pytest

from scripts.ci.check_workflows import (
    MONITOR_CHECKPOINT_IF,
    main,
    validate_public_safe_workflow_contract,
)


def _notify_failure_step(
    workflow_name: str,
    payload_lines: list[str] | None = None,
) -> list[str]:
    if payload_lines is None:
        payload_lines = [
            "          python scripts/ci/build_slack_failure_payload.py > slack_failure_payload.json",
        ]

    return [
        "  notify-failure:",
        "    needs: monitor" if workflow_name == "Monitor Calendar" else "    needs: summary",
        "    if: failure()",
        "    timeout-minutes: 3",
        "    permissions:",
        "      contents: read",
        "    steps:",
        "      - name: Checkout failure notification script",
        "        uses: actions/checkout@v6",
        "      - name: Notify Slack on failure",
        "        env:",
        "          SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}",
        f"          WORKFLOW_NAME: {workflow_name}",
        "          RUN_URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
        "          REF_NAME: ${{ github.ref_name }}",
        "          EVENT_NAME: ${{ github.event_name }}",
        "        run: |",
        '          if [ -z "$SLACK_WEBHOOK_URL" ]; then',
        '            echo "SLACK_WEBHOOK_URL is not set; skipping failure notification"',
        "            exit 0",
        "          fi",
        *payload_lines,
        '          if ! curl --fail-with-body --show-error --silent --max-time 10 -X POST "$SLACK_WEBHOOK_URL" \\',
        "            -H 'Content-Type: application/json' \\",
        "            --data-binary @slack_failure_payload.json; then",
        '            echo "Slack failure notification failed" >&2',
        "            exit 1",
        "          fi",
    ]


def _summary_weekly_workflow_lines() -> list[str]:
    return [
        "on:",
        "  schedule:",
        "    - cron: '17 1 * * MON'",
        "  workflow_dispatch:",
        "permissions:",
        "  contents: read",
        "env:",
        "  FORCE_JAVASCRIPT_ACTIONS_TO_NODE24: 'true'",
        "  TZ: Asia/Tokyo",
        "  ROBOTS_ENFORCE: '1'",
        "concurrency:",
        "  group: public-safe-state-writer",
        "  cancel-in-progress: false",
        "  queue: max",
        "jobs:",
        "  summary:",
        "    permissions:",
        "      contents: write",
        "    steps:",
        "      - name: Sync masked history",
        "        run: git pull --rebase --autostash origin main",
        "      - name: Collect weekly dataset",
        "        env:",
        "          ALLOW_FETCH_FAILURE: ${{ github.event_name == 'schedule' && '1' || '0' }}",
        "        run: python watch_cheeks.py summary --days 7 --raw-output weekly_summary_raw.json --no-notify",
        "      - name: Generate weekly summary artifact",
        "        run: python summarize.py --period weekly --raw-data weekly_summary_raw.json --history history_masked.json --output summary_masked.json --no-notify",
        "      - name: Commit public-safe archives",
        "        env:",
        "          WRITER_REF: ${{ github.ref_name }}",
        "        run: |",
        "          git pull --rebase --autostash origin main",
        "          python scripts/ci/check_public_artifacts.py",
        "          git add monitor_state.json history_masked.json summary_masked.json",
        '          python scripts/ci/push_with_retry.py "$WRITER_REF"',
        "      - name: Notify weekly summary",
        "        env:",
        "          SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}",
        "        run: python summarize.py --period weekly --raw-data weekly_summary_raw.json --history history_masked.json --output summary_masked.json --notify-only",
    ] + _notify_failure_step("Weekly Summary")


def _monitor_workflow_lines(
    *,
    missing_files: str = "error",
    retention: str = "3",
    scheduled_if: str = "github.event_name == 'schedule'",
    manual_if: str = "github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger",
) -> list[str]:
    return [
        "on:",
        "  schedule:",
        "    - cron: '4,9,14,19,24,29,34,39,44,49,54,59 * * * *'",
        "  workflow_dispatch:",
        "    inputs:",
        "      send_monitor_diagnostic:",
        "        description: 'Send a synthetic public-safe monitor Slack notification'",
        "        required: false",
        "        default: false",
        "        type: boolean",
        "permissions:",
        "  contents: read",
        "env:",
        "  FORCE_JAVASCRIPT_ACTIONS_TO_NODE24: 'true'",
        "  TZ: Asia/Tokyo",
        "  ROBOTS_ENFORCE: '1'",
        "  PING_CHANNEL: '0'",
        "  WARNING_THROTTLE_MINUTES: '180'",
        "concurrency:",
        "  group: public-safe-state-writer",
        "  cancel-in-progress: false",
        "  queue: max",
        "jobs:",
        "  monitor:",
        "    permissions:",
        "      contents: write",
        "    steps:",
        "      - name: Sync public-safe artifacts",
        "        run: git pull --rebase --autostash origin main",
        "      - name: Check whether another observation is due",
        "        id: cadence",
        "        if: github.event_name == 'schedule' || (inputs.external_trigger && !inputs.send_monitor_diagnostic)",
        "        run: python scripts/ci/monitor_due.py",
        "      - name: Run monitor (scheduled)",
        "        id: monitor_scheduled",
        f"        if: {scheduled_if} && steps.cadence.outputs.due == 'true'",
        "        env:",
        "          ALLOW_FETCH_FAILURE: '1'",
        "        run: python watch_cheeks.py monitor",
        "      - name: Run monitor with sanitized artifact",
        "        id: monitor_manual",
        f"        if: {manual_if}",
        "        env:",
        "          ALLOW_FETCH_FAILURE: '0'",
        "        run: python watch_cheeks.py monitor --sanitized-output fetched_table_sanitized.html",
        "      - name: Upload sanitized table",
        f"        if: {manual_if}",
        "        uses: actions/upload-artifact@v7",
        "        with:",
        "          name: sanitized-table",
        "          path: fetched_table_sanitized.html",
        f"          if-no-files-found: {missing_files}",
        f"          retention-days: {retention}",
        "      - name: Upload masked history snapshot",
        f"        if: {manual_if}",
        "        uses: actions/upload-artifact@v7",
        "        with:",
        "          name: masked-history",
        "          path: history_masked.json",
        f"          if-no-files-found: {missing_files}",
        "          retention-days: 3",
        "      - name: Upload monitor state snapshot",
        f"        if: {manual_if}",
        "        uses: actions/upload-artifact@v7",
        "        with:",
        "          name: monitor-state",
        "          path: monitor_state.json",
        f"          if-no-files-found: {missing_files}",
        "          retention-days: 3",
        "      - name: Run monitor (independent scheduler)",
        "        id: monitor_external",
        "        if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && inputs.external_trigger && steps.cadence.outputs.due == 'true'",
        "        env:",
        "          ALLOW_FETCH_FAILURE: '1'",
        "        run: python watch_cheeks.py monitor",
        "      - name: Send monitor Slack diagnostic",
        "        if: github.event_name == 'workflow_dispatch' && inputs.send_monitor_diagnostic",
        "        env:",
        "          SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}",
        "          PING_CHANNEL: '0'",
        "        run: python watch_cheeks.py monitor-diagnostic",
        "      - name: Commit public-safe monitor artifacts",
        "        if: " + json.dumps(MONITOR_CHECKPOINT_IF),
        "        env:",
        "          WRITER_REF: ${{ github.ref_name }}",
        "        run: |",
        "          git pull --rebase --autostash origin main",
        "          python scripts/ci/check_public_artifacts.py",
        "          git add monitor_state.json history_masked.json",
        '          python scripts/ci/push_with_retry.py "$WRITER_REF"',
    ] + _notify_failure_step("Monitor Calendar")


def test_writer_workflow_contract_accepts_runner_local_summary() -> None:
    assert not validate_public_safe_workflow_contract(
        Path("summary_weekly.yml"), _summary_weekly_workflow_lines()
    )


WRITERS = ("monitor.yml", "summary_weekly.yml", "summary_monthly.yml")


def _writer(name: str) -> list[str]:
    path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / name
    lines = path.read_text(encoding="utf-8").splitlines()
    assert not validate_public_safe_workflow_contract(path, lines)
    return lines


@pytest.mark.parametrize("name", WRITERS)
def test_writer_requires_scheduled_trigger_in_correct_block(name: str) -> None:
    lines = _writer(name)
    start = lines.index("  schedule:")
    missing = lines[:start] + lines[start + 2:]
    wrong_time = lines.copy()
    wrong_time[start + 1] = "    - cron: '0 0 * * *'"
    wrong_block = missing + ["other:"] + lines[start:start + 2]
    for modified in (missing, wrong_time, wrong_block):
        errors = validate_public_safe_workflow_contract(Path(name), modified)
        assert any("on.schedule" in error for error in errors)


@pytest.mark.parametrize("name", WRITERS)
def test_writer_requires_non_cancelling_concurrency(name: str) -> None:
    lines = _writer(name)
    field = "  cancel-in-progress: false"
    for replacement in ("", "  cancel-in-progress: true", "  # cancel-in-progress: false"):
        modified = [replacement if line == field else line for line in lines]
        modified.extend(["unrelated:", field])
        errors = validate_public_safe_workflow_contract(Path(name), modified)
        assert any("cancel-in-progress" in error for error in errors)


@pytest.mark.parametrize("name", WRITERS)
def test_public_check_must_follow_last_pull_and_precede_git_add(name: str) -> None:
    lines = _writer(name)
    stage = next(i for i, line in enumerate(lines) if line.strip().startswith("git add "))
    check = lines.pop(stage - 1)
    for position in (stage - 2, stage):
        modified = lines[:position] + [check] + lines[position:]
        errors = validate_public_safe_workflow_contract(Path(name), modified)
        assert any("checkpoint must validate public artifacts" in error for error in errors)


@pytest.mark.parametrize("name", WRITERS)
def test_writer_rejects_browser_install_step(name: str) -> None:
    lines = _writer(name) + ["      - run: python -m playwright install --with-deps chromium"]
    errors = validate_public_safe_workflow_contract(Path(name), lines)
    assert any("install or cache a browser" in error for error in errors)


@pytest.mark.parametrize("period", ("weekly", "monthly"))
def test_summary_rejects_even_manual_raw_upload_and_ping(period: str) -> None:
    name = f"summary_{period}.yml"
    lines = _writer(name) + [
        "      - name: Upload dataset",
        "        if: github.event_name == 'workflow_dispatch'",
        "        uses: actions/upload-artifact@v7",
        "        with:",
        f"          path: {period}_summary_raw.json",
        f"      - run: python summarize.py --period {period} --ping-only",
    ]
    errors = validate_public_safe_workflow_contract(Path(name), lines)
    assert any("runner-local" in error for error in errors)
    assert any("webhook ping" in error for error in errors)


def test_monitor_mentions_disabled_independent_of_diagnostic_override() -> None:
    lines = _writer("monitor.yml")
    lines[lines.index("  PING_CHANNEL: '0'")] = "  PING_CHANNEL: '1'"
    errors = validate_public_safe_workflow_contract(Path("monitor.yml"), lines)
    assert any("disable channel mentions globally" in error for error in errors)


def test_missing_writer_file_fails_check(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.chdir(tmp_path)
    assert main() == 1
    output = capsys.readouterr().out
    assert all(name in output for name in WRITERS)


def test_manual_artifact_retention_is_fixed() -> None:
    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/monitor.yml"),
        _monitor_workflow_lines(retention="30"),
    )

    assert any("sanitized-table must use retention-days: 3" in error for error in errors)


def test_manual_artifact_must_fail_when_missing() -> None:
    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/monitor.yml"),
        _monitor_workflow_lines(missing_files="ignore"),
    )

    assert any("sanitized-table must fail when missing" in error for error in errors)


def test_monitor_artifact_contract_accepts_expected_shape() -> None:
    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/monitor.yml"),
        _monitor_workflow_lines(),
    )

    assert errors == []


def test_monitor_checkpoint_requires_failure_path_and_public_validation():
    lines = _monitor_workflow_lines()
    errors = validate_public_safe_workflow_contract(Path("monitor.yml"), [
        line.replace("!cancelled()", "success()") for line in lines
    ])
    assert any("must be skipped when send_monitor_diagnostic" in error for error in errors)
    errors = validate_public_safe_workflow_contract(Path("monitor.yml"), [
        line for line in lines if line.strip() != "python scripts/ci/check_public_artifacts.py"
    ])
    assert any("checkpoint must validate public artifacts" in error for error in errors)


def test_independent_monitor_must_preserve_graceful_fetch_policy():
    lines = _monitor_workflow_lines()
    start = lines.index("      - name: Run monitor (independent scheduler)")
    lines[start:] = [line.replace("ALLOW_FETCH_FAILURE: '1'", "ALLOW_FETCH_FAILURE: '0'") for line in lines[start:]]
    errors = validate_public_safe_workflow_contract(Path("monitor.yml"), lines)
    assert any("independent scheduler monitor must allow fetch failure" in error for error in errors)


def test_monitor_manual_diagnostic_skips_normal_monitor_path() -> None:
    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/monitor.yml"),
        _monitor_workflow_lines(manual_if="github.event_name == 'workflow_dispatch'"),
    )

    assert any("send_monitor_diagnostic is true" in error for error in errors)


def test_monitor_scheduled_step_must_be_schedule_only() -> None:
    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/monitor.yml"),
        _monitor_workflow_lines(scheduled_if="github.event_name != 'workflow_dispatch'"),
    )

    assert any("scheduled monitor must be gated" in error for error in errors)


def test_monitor_requires_manual_slack_diagnostic_step() -> None:
    lines = [
        line
        for line in _monitor_workflow_lines()
        if "Send monitor Slack diagnostic" not in line
        and "inputs.send_monitor_diagnostic" not in line
        and "SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}" not in line
        and "run: python watch_cheeks.py monitor-diagnostic" not in line
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("Slack diagnostic step" in error for error in errors)


def test_monitor_diagnostic_must_disable_channel_mentions() -> None:
    lines = [
        line
        for line in _monitor_workflow_lines()
        if "PING_CHANNEL: '0'" not in line
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("disable channel mentions" in error for error in errors)


def test_summary_collection_must_not_notify_directly() -> None:
    lines = [
        line.replace(" --no-notify", "") if "watch_cheeks.py summary" in line else line
        for line in _summary_weekly_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/summary_weekly.yml"),
        lines,
    )

    assert any("without notifying" in error for error in errors)


def test_summary_artifact_generation_must_not_notify_directly() -> None:
    lines = [
        line.replace(" --no-notify", "") if "summarize.py --period weekly" in line else line
        for line in _summary_weekly_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/summary_weekly.yml"),
        lines,
    )

    assert any("avoid Slack notification" in error for error in errors)


def test_summary_notify_must_not_rewrite_artifacts() -> None:
    lines = [
        line.replace(" --notify-only", "") if "summarize.py --period weekly" in line else line
        for line in _summary_weekly_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/summary_weekly.yml"),
        lines,
    )

    assert any("without rewriting artifacts" in error for error in errors)


def test_notify_failure_curl_must_fail_on_slack_http_errors() -> None:
    lines = [
        line.replace("--fail-with-body --show-error --silent --max-time 10 ", "")
        for line in _monitor_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("curl must fail on Slack HTTP errors" in error for error in errors)


def test_notify_failure_job_is_required_for_writer_workflow() -> None:
    lines = _monitor_workflow_lines()
    notify_index = lines.index("  notify-failure:")
    lines = lines[:notify_index]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("must include notify-failure job" in error for error in errors)


def test_notify_failure_job_requires_needs_failure_and_timeout() -> None:
    lines = [
        line.replace("    needs: monitor", "    needs: other")
        .replace("    if: failure()", "    if: always()")
        .replace("    timeout-minutes: 3", "    timeout-minutes: 30")
        for line in _monitor_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("must need monitor" in error for error in errors)
    assert any("must run on failure()" in error for error in errors)
    assert any("timeout-minutes: 3" in error for error in errors)


def test_notify_failure_requires_checkout_in_its_own_job() -> None:
    lines = _monitor_workflow_lines()
    checkout_index = lines.index("      - name: Checkout failure notification script")
    checkout = lines[checkout_index : checkout_index + 2]
    lines = lines[:checkout_index] + lines[checkout_index + 2 :]
    monitor_steps_index = lines.index("    steps:") + 1
    lines = lines[:monitor_steps_index] + checkout + lines[monitor_steps_index:]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("check out its payload script before Slack notification" in error for error in errors)


def test_notify_failure_checkout_must_precede_payload_script() -> None:
    lines = _monitor_workflow_lines()
    checkout_index = lines.index("      - name: Checkout failure notification script")
    checkout = lines[checkout_index : checkout_index + 2]
    lines = lines[:checkout_index] + lines[checkout_index + 2 :] + checkout

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("check out its payload script before Slack notification" in error for error in errors)


def test_notify_failure_missing_checkout_is_rejected() -> None:
    lines = _summary_weekly_workflow_lines()
    checkout_index = lines.index("      - name: Checkout failure notification script")
    lines = lines[:checkout_index] + lines[checkout_index + 2 :]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/summary_weekly.yml"), lines)

    assert any("check out its payload script before Slack notification" in error for error in errors)


def test_notify_failure_curl_failure_must_fail_fast() -> None:
    lines = [line for line in _monitor_workflow_lines() if line.strip() != "exit 1"]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("fail fast" in error for error in errors)


def test_notify_failure_payload_must_use_dedicated_script() -> None:
    lines = _monitor_workflow_lines()
    lines = [
        line.replace(
            "python scripts/ci/build_slack_failure_payload.py > slack_failure_payload.json",
            "python scripts/ci/build_slack_failure_payload.py > other_payload.json",
        )
        for line in lines
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("dedicated Slack failure payload script" in error for error in errors)


def test_notify_failure_rejects_inline_python_payload_generation() -> None:
    inline_payload_lines = [
        "          python - <<'PY' > slack_failure_payload.json",
        "          import json",
        "          import os",
        '          event_name = os.environ.get("EVENT_NAME", "")',
        '          run_url = os.environ.get("RUN_URL", "")',
        '          payload = {"text": f"Workflow Failed: *Trigger:* {event_name}", "blocks": [{"type": "actions", "elements": [{"url": run_url}]}]}',
        "          print(json.dumps(payload, ensure_ascii=False))",
        "          PY",
    ]
    lines = _monitor_workflow_lines()
    script_line = "          python scripts/ci/build_slack_failure_payload.py > slack_failure_payload.json"
    script_index = lines.index(script_line)
    lines = lines[:script_index] + inline_payload_lines + lines[script_index + 1 :]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/monitor.yml"), lines)

    assert any("must not generate Slack failure payload with inline Python" in error for error in errors)
    assert any("must not JSON-encode Slack failure payload inline" in error for error in errors)


def test_writer_push_target_must_use_current_ref() -> None:
    lines = [
        line.replace("WRITER_REF: ${{ github.ref_name }}", "WRITER_REF: main")
        for line in _summary_weekly_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/summary_weekly.yml"),
        lines,
    )

    assert any("push to the current ref" in error for error in errors)


def test_writer_push_must_use_bounded_retry_helper() -> None:
    lines = [
        line.replace(
            'python scripts/ci/push_with_retry.py "$WRITER_REF"',
            "git push origin HEAD:${{ github.ref_name }}",
        )
        for line in _summary_weekly_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/summary_weekly.yml"), lines
    )

    assert any("bounded push retry helper" in error for error in errors)


def test_writer_push_helper_failure_must_not_be_ignored() -> None:
    lines = [
        line.replace(
            'python scripts/ci/push_with_retry.py "$WRITER_REF"',
            'python scripts/ci/push_with_retry.py "$WRITER_REF" || true',
        )
        for line in _summary_weekly_workflow_lines()
    ]

    errors = validate_public_safe_workflow_contract(
        Path(".github/workflows/summary_weekly.yml"), lines
    )

    assert any("bounded push retry helper" in error for error in errors)


def test_workflows_using_javascript_actions_require_node24_opt_in() -> None:
    lines = [
        "name: Tests",
        "jobs:",
        "  test:",
        "    steps:",
        "      - uses: actions/checkout@v6",
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/test.yml"), lines)

    assert any("Node 24" in error for error in errors)


def test_legacy_node20_action_refs_are_rejected() -> None:
    lines = [
        "env:",
        "  FORCE_JAVASCRIPT_ACTIONS_TO_NODE24: 'true'",
        "jobs:",
        "  test:",
        "    steps:",
        "      - uses: actions/checkout@v4",
    ]

    errors = validate_public_safe_workflow_contract(Path(".github/workflows/test.yml"), lines)

    assert any("legacy Node 20 action actions/checkout@v4" in error for error in errors)


@pytest.mark.parametrize("name", WRITERS)
def test_writers_keep_more_than_one_pending_run(name: str) -> None:
    lines = _writer(name)
    lines.remove("  queue: max")
    assert any("queue: max" in error for error in validate_public_safe_workflow_contract(Path(name), lines))


def test_schedule_guard_cannot_be_removed() -> None:
    lines = _writer("monitor.yml")
    lines.remove("        id: cadence")
    assert any("cadence" in error for error in validate_public_safe_workflow_contract(Path("monitor.yml"), lines))
