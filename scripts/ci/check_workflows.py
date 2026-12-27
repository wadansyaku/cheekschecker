#!/usr/bin/env python3
from __future__ import annotations

import json
from pathlib import Path
import sys


SLACK_FAILURE_PAYLOAD_FILE = "slack_failure_payload.json"
SLACK_FAILURE_PAYLOAD_SCRIPT_DIR = "scripts/ci/"
SLACK_FAILURE_PAYLOAD_SCRIPT_KEYWORDS = ("failure", "payload")

BIDI_RANGES = (
    (0x202A, 0x202E),
    (0x2066, 0x2069),
)

MANUAL_DIAGNOSTIC_ARTIFACTS = {
    "monitor.yml": {
        "sanitized-table": "fetched_table_sanitized.html",
        "masked-history": "history_masked.json",
        "monitor-state": "monitor_state.json",
    },
}

WRITER_CRONS = {
    "monitor.yml": "4,9,14,19,24,29,34,39,44,49,54,59 * * * *",
    "summary_weekly.yml": "17 1 * * MON",
    "summary_monthly.yml": "23 2 1 * *",
}

WORKFLOW_NOTIFY_FAILURE_NEEDS = {
    "monitor.yml": "monitor",
    "summary_weekly.yml": "summary",
    "summary_monthly.yml": "summary",
}

WRITER_COMMIT_TARGETS = {
    "monitor.yml": "git add monitor_state.json history_masked.json",
    "summary_weekly.yml": "git add monitor_state.json history_masked.json summary_masked.json",
    "summary_monthly.yml": "git add monitor_state.json history_masked.json summary_masked.json",
}

SUMMARY_CONTRACTS = {
    "summary_weekly.yml": {
        "period": "weekly",
        "days": "7",
        "raw_output": "weekly_summary_raw.json",
    },
    "summary_monthly.yml": {
        "period": "monthly",
        "days": "30",
        "raw_output": "monthly_summary_raw.json",
    },
}

NODE24_OPT_IN = "FORCE_JAVASCRIPT_ACTIONS_TO_NODE24: 'true'"
MONITOR_CHECKPOINT_IF = (
    '!cancelled() && !inputs.send_monitor_diagnostic && ('
    'contains(fromJSON(\'["success","failure"]\'), steps.monitor_scheduled.outcome) || '
    'contains(fromJSON(\'["success","failure"]\'), steps.monitor_manual.outcome) || '
    'contains(fromJSON(\'["success","failure"]\'), steps.monitor_external.outcome))'
)
LEGACY_NODE20_ACTION_REFS = (
    "actions/checkout@v4",
    "actions/setup-python@v5",
    "actions/cache@v4",
    "actions/upload-artifact@v4",
    "nick-fields/retry@v3",
)


def contains_bidi_controls(text: str) -> list[tuple[int, int]]:
    hits: list[tuple[int, int]] = []
    for index, ch in enumerate(text):
        code = ord(ch)
        if any(start <= code <= end for start, end in BIDI_RANGES):
            hits.append((index, code))
    return hits


def validate_retry_timeout(path: Path, lines: list[str]) -> list[str]:
    errors: list[str] = []
    current_step_indent: int | None = None
    has_retry = False
    has_timeout = False
    in_with_block = False
    with_indent: int | None = None

    for line_number, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(stripped)

        if stripped.startswith("- "):
            if has_retry and not has_timeout:
                errors.append(
                    f"{path}:{line_number} missing timeout_minutes/timeout_seconds for nick-fields/retry step"
                )
            current_step_indent = indent
            has_retry = False
            has_timeout = False
            in_with_block = False
            with_indent = None

        if current_step_indent is None:
            continue

        if indent <= current_step_indent:
            in_with_block = False
            with_indent = None

        if "uses:" in stripped and "nick-fields/retry@" in stripped:
            has_retry = True

        if stripped.startswith("with:"):
            in_with_block = True
            with_indent = indent
            continue

        if in_with_block and with_indent is not None and indent > with_indent:
            if stripped.startswith("timeout_minutes:") or stripped.startswith("timeout_seconds:"):
                has_timeout = True

    if has_retry and not has_timeout:
        errors.append(
            f"{path}:EOF missing timeout_minutes/timeout_seconds for nick-fields/retry step"
        )

    return errors


def _contains_line(lines: list[str], needle: str) -> bool:
    return any(needle in line for line in lines)


def _mapping_body(lines: list[str], key: str) -> list[str]:
    """Read a single block in the repository's two-space YAML style before pip install."""
    headers = [i for i, line in enumerate(lines) if line.startswith(f"{key}:")]
    if len(headers) != 1 or lines[headers[0]] != f"{key}:":
        return []
    body = []
    for line in lines[headers[0] + 1:]:
        if not line.startswith("  "):
            break
        body.append(line[2:])
    return body


def _validate_writer_configuration(path: Path, lines: list[str]) -> list[str]:
    # Exact nested fields ensure that examples in comments, scripts or unrelated
    # jobs cannot satisfy the trigger and concurrency checks.
    clean = [line.rstrip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    errors = []
    events = _mapping_body(clean, "on")
    expected_cron = WRITER_CRONS[path.name]
    if _mapping_body(events, "schedule") != [f"- cron: '{expected_cron}'"]:
        errors.append(f"{path} on.schedule must contain exactly the UTC cron '{expected_cron}'")
    if events.count("workflow_dispatch:") != 1:
        errors.append(f"{path} on.workflow_dispatch must support manual runs")
    concurrency = _mapping_body(clean, "concurrency")
    if sorted(concurrency) != ["cancel-in-progress: false", "group: public-safe-state-writer", "queue: max"]:
        errors.append(f"{path} must use public-safe-state-writer concurrency with cancel-in-progress: false and queue: max")
    if path.name == "monitor.yml":
        ping = "PING_CHANNEL: '0'"
        if ping not in _mapping_body(clean, "env") or any(
            line.strip() != ping for line in clean if line.lstrip().startswith("PING_CHANNEL:")
        ):
            errors.append(f"{path} monitor must disable channel mentions globally and on all steps")
    if any("playwright install" in line or "ms-playwright" in line for line in clean):
        errors.append(f"{path} direct HTTP collection must not install or cache a browser")
    if path.name in SUMMARY_CONTRACTS:
        if any("actions/upload-artifact" in line for line in clean):
            errors.append(f"{path} summary datasets must remain runner-local without artifact uploads")
        if any("--ping-only" in line for line in clean):
            errors.append(f"{path} summary must not send a separate Slack webhook ping")
    return errors


def _uses_javascript_action(lines: list[str]) -> bool:
    javascript_action_prefixes = (
        "actions/",
        "nick-fields/retry@",
    )
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- uses:"):
            action_ref = stripped.split("- uses:", 1)[1].strip()
        elif stripped.startswith("uses:"):
            action_ref = stripped.split("uses:", 1)[1].strip()
        else:
            continue
        if action_ref.startswith(javascript_action_prefixes):
            return True
    return False


def _action_refs(lines: list[str]) -> list[str]:
    refs: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- uses:"):
            refs.append(stripped.split("- uses:", 1)[1].strip())
        elif stripped.startswith("uses:"):
            refs.append(stripped.split("uses:", 1)[1].strip())
    return refs


def _workflow_step_blocks(lines: list[str]) -> list[tuple[int, list[str]]]:
    blocks: list[tuple[int, list[str]]] = []
    current_start: int | None = None
    current: list[str] = []

    for line_number, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if stripped.startswith("- name:"):
            if current_start is not None:
                blocks.append((current_start, current))
            current_start = line_number
            current = [line]
            continue
        if current_start is not None:
            current.append(line)

    if current_start is not None:
        blocks.append((current_start, current))
    return blocks


def _find_step_block(
    blocks: list[tuple[int, list[str]]],
    needle: str,
) -> tuple[int, list[str]] | None:
    for start, block in blocks:
        if needle in "\n".join(block):
            return start, block
    return None


def _find_artifact_block(
    blocks: list[tuple[int, list[str]]],
    artifact_name: str,
) -> tuple[int, list[str]] | None:
    for start, block in blocks:
        step_text = "\n".join(block)
        if "actions/upload-artifact" not in step_text:
            continue
        if f"name: {artifact_name}" in step_text:
            return start, block
    return None


def _step_has_line(block: list[str], expected: str) -> bool:
    return any(line.strip() == expected for line in block)


def _block_contains(block: list[str], needle: str) -> bool:
    return any(needle in line for line in block)


def _shell_command_from_line(block: list[str], index: int) -> str:
    command_lines = [block[index].strip()]
    next_index = index + 1
    while command_lines[-1].endswith("\\") and next_index < len(block):
        command_lines[-1] = command_lines[-1].rstrip("\\").rstrip()
        command_lines.append(block[next_index].strip())
        next_index += 1
    return " ".join(command_lines)


def _has_dedicated_slack_failure_payload_script(block: list[str]) -> bool:
    for index, line in enumerate(block):
        command = _shell_command_from_line(block, index)
        if not command.startswith(("python ", "python3 ")):
            continue
        if SLACK_FAILURE_PAYLOAD_SCRIPT_DIR not in command:
            continue
        if ".py" not in command:
            continue
        command_lower = command.lower()
        if not all(keyword in command_lower for keyword in SLACK_FAILURE_PAYLOAD_SCRIPT_KEYWORDS):
            continue
        if SLACK_FAILURE_PAYLOAD_FILE not in command:
            continue
        return True
    return False


def _validate_manual_artifact_contract(
    path: Path,
    blocks: list[tuple[int, list[str]]],
) -> list[str]:
    errors: list[str] = []
    contracts = MANUAL_DIAGNOSTIC_ARTIFACTS.get(path.name, {})
    for artifact_name, artifact_path in contracts.items():
        found = _find_artifact_block(blocks, artifact_name)
        if found is None:
            errors.append(f"{path} missing manual diagnostic artifact {artifact_name}")
            continue

        start, block = found
        expected_if = (
            "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger"
        )
        if not _step_has_line(block, expected_if):
            errors.append(
                f"{path}:{start} artifact {artifact_name} must be workflow_dispatch-only"
            )
        if not _step_has_line(block, "retention-days: 3"):
            errors.append(f"{path}:{start} artifact {artifact_name} must use retention-days: 3")
        if not _step_has_line(block, "if-no-files-found: error"):
            errors.append(f"{path}:{start} artifact {artifact_name} must fail when missing")
        if not _step_has_line(block, f"path: {artifact_path}"):
            errors.append(f"{path}:{start} artifact {artifact_name} must upload {artifact_path}")
    return errors


def _validate_monitor_diagnostic_only_contract(
    path: Path,
    blocks: list[tuple[int, list[str]]],
) -> list[str]:
    if path.name != "monitor.yml":
        return []

    guarded_steps = {
        "Run monitor with sanitized artifact": (
            "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger"
        ),
        "Upload sanitized table": (
            "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger"
        ),
        "Upload masked history snapshot": (
            "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger"
        ),
        "Upload monitor state snapshot": (
            "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger"
        ),
        "Commit public-safe monitor artifacts": (
            "if: " + json.dumps(MONITOR_CHECKPOINT_IF)
        ),
    }
    errors: list[str] = []
    for step_name, expected_if in guarded_steps.items():
        found = _find_step_block(blocks, step_name)
        if found is None:
            errors.append(f"{path} monitor workflow must include step {step_name}")
            continue
        start, block = found
        if not _step_has_line(block, expected_if):
            errors.append(
                f"{path}:{start} {step_name} must be skipped when send_monitor_diagnostic is true"
            )
    return errors


def _validate_allow_fetch_failure_contract(
    path: Path,
    blocks: list[tuple[int, list[str]]],
) -> list[str]:
    errors: list[str] = []
    if path.name == "monitor.yml":
        scheduled = _find_step_block(blocks, "Run monitor (scheduled)")
        manual = _find_step_block(blocks, "Run monitor with sanitized artifact")
        expected_manual_if = (
            "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && !inputs.external_trigger"
        )
        cadence = _find_step_block(blocks, "Check whether another observation is due")
        if (cadence is None or not _step_has_line(cadence[1], "id: cadence")
                or not _step_has_line(cadence[1], "if: github.event_name == 'schedule' || (inputs.external_trigger && !inputs.send_monitor_diagnostic)")
                or not _step_has_line(cadence[1], "run: python scripts/ci/monitor_due.py")
                or (scheduled is not None and cadence[0] >= scheduled[0])):
            errors.append(f"{path} cadence must be decided before scheduled monitor")
        if scheduled is None or not _step_has_line(scheduled[1], "if: github.event_name == 'schedule' && steps.cadence.outputs.due == 'true'"):
            errors.append(f"{path} scheduled monitor must be gated to github.event_name == 'schedule'")
        if scheduled is None or not _step_has_line(scheduled[1], "ALLOW_FETCH_FAILURE: '1'"):
            errors.append(f"{path} scheduled monitor must set ALLOW_FETCH_FAILURE: '1'")
        if manual is None or not _step_has_line(manual[1], expected_manual_if):
            errors.append(f"{path} manual monitor must be gated to workflow_dispatch")
        if manual is None or not _step_has_line(manual[1], "ALLOW_FETCH_FAILURE: '0'"):
            errors.append(f"{path} manual monitor must set ALLOW_FETCH_FAILURE: '0'")
        external = _find_step_block(blocks, "Run monitor (independent scheduler)")
        if external is None or not _step_has_line(external[1], "if: github.event_name == 'workflow_dispatch' && !inputs.send_monitor_diagnostic && inputs.external_trigger && steps.cadence.outputs.due == 'true'"):
            errors.append(f"{path} independent scheduler monitor must be input gated")
        if external is None or not _step_has_line(external[1], "ALLOW_FETCH_FAILURE: '1'"):
            errors.append(f"{path} independent scheduler monitor must allow fetch failure")
        for name, step_id in (("Run monitor (scheduled)", "monitor_scheduled"), ("Run monitor with sanitized artifact", "monitor_manual"), ("Run monitor (independent scheduler)", "monitor_external")):
            found = _find_step_block(blocks, name)
            if found is None or not _step_has_line(found[1], f"id: {step_id}"):
                errors.append(f"{path} {name} must expose its outcome for checkpointing")
    elif path.name in {"summary_weekly.yml", "summary_monthly.yml"}:
        collect = _find_step_block(blocks, "Collect ")
        expected = "ALLOW_FETCH_FAILURE: ${{ github.event_name == 'schedule' && '1' || '0' }}"
        if collect is None or not _step_has_line(collect[1], expected):
            errors.append(
                f"{path} summary collection must set ALLOW_FETCH_FAILURE to schedule-only graceful mode"
            )
    return errors


def _validate_monitor_dispatch_input_contract(path: Path, lines: list[str]) -> list[str]:
    if path.name != "monitor.yml":
        return []

    required = (
        "send_monitor_diagnostic:",
        "description: 'Send a synthetic public-safe monitor Slack notification'",
        "required: false",
        "default: false",
        "type: boolean",
    )
    missing = [line for line in required if not _contains_line(lines, line)]
    if missing:
        return [f"{path} monitor diagnostic workflow_dispatch input is missing: {', '.join(missing)}"]
    return []


def _validate_monitor_slack_diagnostic_contract(
    path: Path,
    blocks: list[tuple[int, list[str]]],
) -> list[str]:
    if path.name != "monitor.yml":
        return []

    errors: list[str] = []
    diagnostic = _find_step_block(blocks, "Send monitor Slack diagnostic")
    if diagnostic is None:
        return [f"{path} manual monitor must include a Slack diagnostic step"]

    start, block = diagnostic
    if not _step_has_line(block, "if: github.event_name == 'workflow_dispatch' && inputs.send_monitor_diagnostic"):
        errors.append(f"{path}:{start} monitor Slack diagnostic must be manual-input gated")
    if not _step_has_line(block, "SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}"):
        errors.append(f"{path}:{start} monitor Slack diagnostic must use SLACK_WEBHOOK_URL secret")
    if not _step_has_line(block, "PING_CHANNEL: '0'"):
        errors.append(f"{path}:{start} monitor Slack diagnostic must disable channel mentions")
    if not _step_has_line(block, "run: python watch_cheeks.py monitor-diagnostic"):
        errors.append(f"{path}:{start} monitor Slack diagnostic must run monitor-diagnostic")
    return errors


def _validate_summary_contract(
    path: Path,
    blocks: list[tuple[int, list[str]]],
) -> list[str]:
    contract = SUMMARY_CONTRACTS.get(path.name)
    if contract is None:
        return []

    errors: list[str] = []
    period = contract["period"]
    days = contract["days"]
    raw_output = contract["raw_output"]

    collect = _find_step_block(blocks, f"Collect {period} dataset")
    if collect is None:
        errors.append(f"{path} summary workflow must collect the {period} dataset")
    else:
        start, block = collect
        expected_run = (
            f"run: python watch_cheeks.py summary --days {days} "
            f"--raw-output {raw_output} --no-notify"
        )
        if not _step_has_line(block, expected_run):
            errors.append(f"{path}:{start} summary collection must write {raw_output} without notifying")

    generate = _find_step_block(blocks, f"Generate {period} summary artifact")
    if generate is None:
        errors.append(f"{path} summary workflow must generate the {period} summary artifact")
    else:
        start, block = generate
        expected_run = (
            f"run: python summarize.py --period {period} --raw-data {raw_output} "
            "--history history_masked.json --output summary_masked.json --no-notify"
        )
        if not _step_has_line(block, expected_run):
            errors.append(f"{path}:{start} summary artifact generation must avoid Slack notification")

    notify = _find_step_block(blocks, f"Notify {period} summary")
    if notify is None:
        errors.append(f"{path} summary workflow must notify the {period} summary after commit")
    else:
        start, block = notify
        if not _step_has_line(block, "SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}"):
            errors.append(f"{path}:{start} summary notify must use SLACK_WEBHOOK_URL secret")
        expected_run = (
            f"run: python summarize.py --period {period} --raw-data {raw_output} "
            "--history history_masked.json --output summary_masked.json --notify-only"
        )
        if not _step_has_line(block, expected_run):
            errors.append(f"{path}:{start} summary notify must consume {raw_output} without rewriting artifacts")

    commit = _find_step_block(blocks, "Commit public-safe archives")
    if generate is not None and commit is not None and notify is not None:
        generate_start, _ = generate
        commit_start, _ = commit
        notify_start, _ = notify
        if not (generate_start < commit_start < notify_start):
            errors.append(f"{path} summary workflow must commit summary artifacts before Slack notification")

    return errors


def _validate_notify_failure_contract(
    path: Path,
    text: str,
    blocks: list[tuple[int, list[str]]],
) -> list[str]:
    expected_need = WORKFLOW_NOTIFY_FAILURE_NEEDS.get(path.name)
    if "notify-failure:" not in text:
        if expected_need is not None:
            return [f"{path} writer workflow must include notify-failure job"]
        return []

    notify_failure_section = text.split("notify-failure:", 1)[1]
    notify_failure_lines = notify_failure_section.splitlines()
    errors: list[str] = []
    if expected_need is not None:
        if f"needs: {expected_need}" not in notify_failure_section:
            errors.append(f"{path} notify-failure job must need {expected_need}")
        if "if: failure()" not in notify_failure_section:
            errors.append(f"{path} notify-failure job must run on failure()")
        if not any(line.strip() == "timeout-minutes: 3" for line in notify_failure_lines):
            errors.append(f"{path} notify-failure job must set timeout-minutes: 3")
    if "contents: write" in notify_failure_section:
        errors.append(f"{path} notify-failure job must not request contents: write")

    failure_blocks = _workflow_step_blocks(notify_failure_lines)
    failure_notify = _find_step_block(failure_blocks, "Notify Slack on failure")
    before_notify = (
        notify_failure_lines[: failure_notify[0] - 1]
        if failure_notify is not None else []
    )
    if not any(ref.startswith("actions/checkout@") for ref in _action_refs(before_notify)):
        errors.append(
            f"{path} notify-failure job must check out its payload script before Slack notification"
        )

    notify_step = _find_step_block(blocks, "Notify Slack on failure")
    if notify_step is None:
        errors.append(f"{path} notify-failure job must include a Slack notification step")
        return errors

    start, block = notify_step
    if not _step_has_line(block, "SLACK_WEBHOOK_URL: ${{ secrets.SLACK_WEBHOOK_URL }}"):
        errors.append(f"{path}:{start} notify-failure must use SLACK_WEBHOOK_URL secret")
    if not _block_contains(block, 'if [ -z "$SLACK_WEBHOOK_URL" ]; then'):
        errors.append(f"{path}:{start} notify-failure must skip cleanly when Slack webhook is unset")
    if not _block_contains(block, 'curl --fail-with-body --show-error --silent --max-time 10 -X POST "$SLACK_WEBHOOK_URL"'):
        errors.append(f"{path}:{start} notify-failure curl must fail on Slack HTTP errors")
    if not _has_dedicated_slack_failure_payload_script(block):
        errors.append(
            f"{path}:{start} notify-failure must generate {SLACK_FAILURE_PAYLOAD_FILE} "
            "with a dedicated Slack failure payload script"
        )
    if not _block_contains(block, f"--data-binary @{SLACK_FAILURE_PAYLOAD_FILE}"):
        errors.append(f"{path}:{start} notify-failure must post a generated Slack payload file")
    block_text = "\n".join(block)
    if "python - <<'PY'" in block_text or "python - <<PY" in block_text:
        errors.append(f"{path}:{start} notify-failure must not generate Slack failure payload with inline Python")
    if "json.dumps(payload" in block_text:
        errors.append(f"{path}:{start} notify-failure must not JSON-encode Slack failure payload inline")
    if '-d "{' in block_text or "--data '{" in block_text:
        errors.append(f"{path}:{start} notify-failure must not inline raw JSON in shell")
    if 'echo "Slack failure notification failed" >&2' in block_text and "exit 1" not in block_text:
        errors.append(f"{path}:{start} notify-failure must fail fast when Slack post fails")
    has_run_url_env = _block_contains(
        block,
        "RUN_URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
    )
    if not has_run_url_env:
        errors.append(f"{path}:{start} notify-failure must link to the current workflow run")
    has_event_env = _block_contains(block, "EVENT_NAME: ${{ github.event_name }}")
    if not has_event_env:
        errors.append(f"{path}:{start} notify-failure must include the trigger in Slack output")
    return errors


def validate_public_safe_workflow_contract(path: Path, lines: list[str]) -> list[str]:
    errors: list[str] = []
    text = "\n".join(lines)
    path_name = path.name
    is_writer = path_name in WRITER_CRONS
    blocks = _workflow_step_blocks(lines)

    if _uses_javascript_action(lines) and not _contains_line(lines, NODE24_OPT_IN):
        errors.append(f"{path} must opt JavaScript actions into Node 24 with {NODE24_OPT_IN}")

    for action_ref in _action_refs(lines):
        if action_ref in LEGACY_NODE20_ACTION_REFS:
            errors.append(f"{path} must not use legacy Node 20 action {action_ref}")

    if "git push || true" in text or "git push origin" in text and "|| true" in text:
        errors.append(f"{path} must not ignore git push failures")

    if is_writer:
        errors.extend(_validate_writer_configuration(path, lines))
        if not _contains_line(lines, "contents: write"):
            errors.append(f"{path} writer job must declare contents: write")
        if not _contains_line(lines, "git pull --rebase --autostash"):
            errors.append(f"{path} writer job must sync before writing public-safe artifacts")
        if not _contains_line(lines, "TZ: Asia/Tokyo"):
            errors.append(f"{path} writer workflow must run with TZ: Asia/Tokyo")
        if not _contains_line(lines, "ROBOTS_ENFORCE: '1'"):
            errors.append(f"{path} writer workflow must enforce robots.txt")
        if path_name == "monitor.yml" and not _contains_line(lines, "WARNING_THROTTLE_MINUTES: '180'"):
            errors.append(f"{path} scheduled monitor must define WARNING_THROTTLE_MINUTES: '180'")
        expected_add = WRITER_COMMIT_TARGETS[path_name]
        commit = _find_step_block(blocks, "Commit public-safe")
        if commit is None or not _step_has_line(commit[1], "WRITER_REF: ${{ github.ref_name }}"):
            errors.append(f"{path} writer workflow must push to the current ref through WRITER_REF")
        push_command = 'python scripts/ci/push_with_retry.py "$WRITER_REF"'
        if commit is None or not _step_has_line(commit[1], push_command):
            errors.append(f"{path} writer workflow must use the bounded push retry helper")
        if commit is not None:
            commands = [line.strip() for line in commit[1] if line.strip()]
            if [cmd for cmd in commands if cmd.startswith("git add ")] != [expected_add]:
                errors.append(f"{path} writer workflow must commit exactly: {expected_add}")
            elif push_command in commands:
                stage = commands.index(expected_add)
                sync = [i for i, cmd in enumerate(commands) if cmd.startswith("git pull --rebase --autostash ")]
                if (
                    not sync
                    or not (sync[-1] < stage < commands.index(push_command))
                    or commands[stage - 1] != "python scripts/ci/check_public_artifacts.py"
                ):
                    errors.append(f"{path} checkpoint must validate public artifacts after final sync before staging")
        errors.extend(_validate_monitor_dispatch_input_contract(path, lines))
        errors.extend(_validate_manual_artifact_contract(path, blocks))
        errors.extend(_validate_monitor_diagnostic_only_contract(path, blocks))
        errors.extend(_validate_allow_fetch_failure_contract(path, blocks))
        errors.extend(_validate_monitor_slack_diagnostic_contract(path, blocks))
        errors.extend(_validate_summary_contract(path, blocks))

    errors.extend(_validate_notify_failure_contract(path, text, blocks))

    return errors


def main() -> int:
    workflow_dir = Path(".github/workflows")
    workflow_paths = sorted(
        list(workflow_dir.glob("*.yml")) + list(workflow_dir.glob("*.yaml"))
    )
    missing = set(WRITER_CRONS) - {path.name for path in workflow_paths}
    errors = [f"Missing required writer workflow: {name}" for name in sorted(missing)]
    for path in workflow_paths:
        text = path.read_text(encoding="utf-8")
        bidi_hits = contains_bidi_controls(text)
        if bidi_hits:
            hits = ", ".join(f"index {index} (U+{code:04X})" for index, code in bidi_hits)
            errors.append(f"{path} contains bidi control characters: {hits}")

        lines = text.splitlines()
        errors.extend(validate_retry_timeout(path, lines))
        errors.extend(validate_public_safe_workflow_contract(path, lines))

    if errors:
        print("Workflow validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1

    print("Workflow validation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
