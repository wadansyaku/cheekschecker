"""Check recent Actions step outcomes before repeating a monitor job failure alert."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

MARKER = "Monitor failure notice active"
DIAGNOSTICS = {
    "Simulate failure notification diagnostic",
    "Send monitor Slack diagnostic",
}


def _api(path: str) -> dict:
    # gh reads the job's read-only token from GH_TOKEN. Don't print API data.
    response = subprocess.run(
        ["gh", "api", path],
        capture_output=True,
        check=True,
        timeout=6,
    )
    return json.loads(response.stdout)


def already_reported(repo: str, branch: str, current: int, now: datetime) -> bool:
    """Only an uninterrupted chain of marked failures may suppress this alert."""
    base = f"repos/{repo}/actions"
    query = urlencode({"branch": branch, "status": "completed", "per_page": 8})
    runs = _api(f"{base}/workflows/monitor.yml/runs?{query}")["workflow_runs"]
    for run in sorted(runs, key=lambda row: row["updated_at"], reverse=True)[:8]:
        run_id = int(run["id"])
        if (
            run_id == current
            or run["head_branch"] != branch
            or run["conclusion"] == "cancelled"
        ):
            continue
        if run["conclusion"] not in {"success", "failure"}:
            return False

        jobs = _api(f"{base}/runs/{run_id}/jobs?filter=latest")["jobs"]
        outcomes = {
            step["name"]: step["conclusion"]
            for job in jobs
            if job["name"] == "monitor"
            for step in job["steps"]
        }
        if any(outcomes.get(name) in {"success", "failure"} for name in DIAGNOSTICS):
            continue
        # The redundant cron backup may skip all monitor work after a recent check.
        if (
            run["conclusion"] == "success"
            and outcomes.get("Check whether another observation is due") == "success"
            and outcomes.get("Run monitor (scheduled)") == "skipped"
        ):
            continue
        if run["conclusion"] == "success":
            return False
        for job in jobs:
            if job["name"] != "notify-failure" or job["conclusion"] != "success":
                continue
            for step in job["steps"]:
                if step["name"] == MARKER and step["conclusion"] == "success":
                    # Reset at 09:00 JST (midnight UTC), even in a long outage.
                    marked = datetime.fromisoformat(step["completed_at"])
                    return (
                        marked.tzinfo is not None
                        and marked <= now
                        and marked.astimezone(UTC).date() == now.astimezone(UTC).date()
                    )
        # A failed post or absent webhook must not silence the next attempt.
        return False
    return False


def main() -> None:
    try:
        suppress = already_reported(
            os.environ["GITHUB_REPOSITORY"],
            os.environ["GITHUB_REF_NAME"],
            int(os.environ["GITHUB_RUN_ID"]),
            datetime.now(UTC),
        )
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        # A history outage should not hide the first warning of an incident.
        print("::warning::Monitor notice history unavailable. Attempting delivery.")
        suppress = False
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"suppress={str(suppress).lower()}", file=output)


if __name__ == "__main__":
    main()
