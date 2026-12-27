"""Exercise the job-failure alert gate with synthetic, offline Actions responses."""

import json
import subprocess
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts.ci import failure_notice as notice

NOW = datetime(2026, 12, 28, 1, tzinfo=UTC)
WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github/workflows/monitor.yml"
).read_text()
FAILURE = WORKFLOW.split("  notify-failure:", 1)[1]


def run(number, result="failure", branch="main"):
    return {
        "id": number,
        "head_branch": branch,
        "conclusion": result,
        "updated_at": f"2026-12-28T00:{number:02}:00Z",
    }


def jobs(
    marker="success", when="2026-12-28T00:01:00Z", diagnostic=None, delivery="success"
):
    return [
        {
            "name": "monitor",
            "steps": [
                {
                    "name": "Send monitor Slack diagnostic",
                    "conclusion": "success" if diagnostic == "ok" else "skipped",
                },
                {
                    "name": "Simulate failure notification diagnostic",
                    "conclusion": "failure" if diagnostic == "fail" else "skipped",
                },
            ],
        },
        {
            "name": "notify-failure",
            "conclusion": delivery,
            "steps": [
                {"name": notice.MARKER, "conclusion": marker, "completed_at": when}
            ],
        },
    ]


def check(monkeypatch, runs, histories):
    def api(path):
        if "workflows/monitor.yml/runs?" in path:
            assert "branch=main" in path and "status=completed" in path
            return {"workflow_runs": runs}
        number = int(path.split("/runs/")[1].split("/")[0])
        assert path.endswith("/jobs?filter=latest")
        return {"jobs": histories[number]}

    monkeypatch.setattr(notice, "_api", api)
    return notice.already_reported("owner/sample", "main", 9, NOW)


def test_first_and_repeated_failures(monkeypatch):
    assert not check(monkeypatch, [], {})
    assert check(monkeypatch, [run(1)], {1: jobs()})
    assert check(monkeypatch, [run(1), run(2)], {2: jobs()})


@pytest.mark.parametrize(
    "history",
    [
        jobs(marker="skipped"),
        jobs(marker="failure"),
        jobs(delivery="failure"),
        jobs(when="2026-12-27T23:59:59Z"),
        jobs(when="2026-12-28T01:01:00Z"),
        jobs(when="2026-12-28T00:05:00"),
        [],
    ],
)
def test_missing_confirmation_or_different_notification_day_retries(
    monkeypatch, history
):
    assert not check(monkeypatch, [run(1), run(2)], {2: history})


def test_immediate_new_failure_after_normal_success_is_reported(monkeypatch):
    assert not check(
        monkeypatch, [run(1), run(2, "success")], {2: jobs(marker="skipped")}
    )


def test_diagnostics_cancellations_other_branches_and_current_run_do_not_reset(
    monkeypatch,
):
    entries = [
        run(1),
        run(2),
        run(3, "success"),
        run(4, "cancelled"),
        run(5, branch="dev"),
        run(9),
    ]
    assert check(
        monkeypatch,
        entries,
        {1: jobs(), 2: jobs(diagnostic="fail"), 3: jobs(diagnostic="ok")},
    )
    assert not check(monkeypatch, [run(2)], {2: jobs(diagnostic="fail")})


@pytest.mark.parametrize(
    "problem",
    [
        subprocess.TimeoutExpired(["gh"], 6),
        subprocess.CalledProcessError(1, ["gh"], stderr="PRIVATE"),
        FileNotFoundError("PRIVATE"),
        json.JSONDecodeError("PRIVATE", "", 0),
        KeyError("PRIVATE"),
    ],
)
def test_history_failure_does_not_hide_an_incident_or_leak(
    monkeypatch, tmp_path, capsys, problem
):
    def failed_api(*args, **kwargs):
        raise problem

    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/sample")
    monkeypatch.setenv("GITHUB_RUN_ID", "9")
    monkeypatch.setattr(notice.subprocess, "run", failed_api)
    notice.main()
    assert output.read_text().strip() == "suppress=false"
    logs = capsys.readouterr()
    assert "warning" in logs.out and "PRIVATE" not in logs.out + logs.err


def test_workflow_gate_and_markers_match():
    assert "actions: read" in FAILURE and "contents: write" not in FAILURE
    assert 'if: "!inputs.send_monitor_diagnostic"' in FAILURE
    assert "if: steps.previous_notice.outputs.suppress != 'true'" in FAILURE
    assert f"- name: {notice.MARKER}" in FAILURE
    assert (
        "steps.previous_notice.outputs.suppress == 'true' || steps.failure_delivery.outputs.accepted == 'true'"
        in FAILURE
    )
    assert all(f"- name: {name}" in WORKFLOW for name in notice.DIAGNOSTICS)


@pytest.mark.parametrize(
    ("code", "exit_status", "webhook", "ok"),
    [
        ("200", 0, "DUMMY", True),
        ("302", 0, "DUMMY", False),
        ("500", 22, "DUMMY", False),
        ("000", 28, "DUMMY", False),
        ("200", 0, "", False),
    ],
)
def test_only_accepted_delivery_gets_a_marker(tmp_path, code, exit_status, webhook, ok):
    delivery = FAILURE.split("- name: Notify Slack on failure", 1)[1].split(
        "run: |", 1
    )[1]
    script = textwrap.dedent(delivery.split("# A skipped post", 1)[0])
    # No binaries on PATH. The fake curl emits a diagnostic that must not reach logs.
    functions = """
python() { :; }
curl() {
    [[ "$*" == *"--output /dev/null"* ]] || return 99
    echo PRIVATE >&2
    printf '%s' "$HTTP_CODE"
    return "$CURL_EXIT"
}
"""
    output = tmp_path / "output"
    result = subprocess.run(
        ["/bin/bash", "-e", "-c", functions + script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": str(tmp_path),
            "SLACK_WEBHOOK_URL": webhook,
            "HTTP_CODE": code,
            "CURL_EXIT": str(exit_status),
            "GITHUB_OUTPUT": str(output),
        },
    )
    assert (result.returncode == 0) == (ok or not webhook)
    assert output.exists() == ok
    if ok:
        assert output.read_text().strip() == "accepted=true"
    assert "PRIVATE" not in result.stdout + result.stderr


def test_cadence_skip_is_not_a_successful_monitor(monkeypatch):
    skipped = jobs(marker="skipped")
    skipped[0]["steps"] += [
        {"name": "Check whether another observation is due", "conclusion": "success"},
        {"name": "Run monitor (scheduled)", "conclusion": "skipped"},
    ]
    assert check(monkeypatch, [run(2, "success"), run(1)], {2: skipped, 1: jobs()})


def test_history_query_is_read_only_and_bounded(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert cmd[:2] == ["gh", "api"]
        assert len(cmd) == 3 and cmd[2].startswith(
            "repos/owner/sample/actions/workflows/monitor.yml/runs?"
        )
        assert "branch=feature%2Ftest" in cmd[2]
        assert kwargs["timeout"] <= 10 and kwargs["capture_output"]
        return subprocess.CompletedProcess(cmd, 0, b'{"workflow_runs": []}')

    monkeypatch.setattr(notice.subprocess, "run", fake_run)
    assert not notice.already_reported("owner/sample", "feature/test", 9, NOW)
