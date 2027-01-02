"""The push build's wait for CI in .gitea/workflows/build.yaml, run with a fake clock."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".gitea" / "workflows" / "build.yaml"
START = 1_000_000
WAIT = 75 * 60

STUBS = {
    # pending until the fake clock reaches SWITCH_AT, then AFTER
    "curl": """
echo x >> "$STATE_DIR/polls"
now=$(cat "$STATE_DIR/clock")
status=$BEFORE
[ "$now" -ge "$SWITCH_AT" ] && status=$AFTER
echo $(( now + CURL_COST )) > "$STATE_DIR/clock"
printf '[{"context":"ci / test (push)","status":"%s"}]' "$status"
""",
    "sleep": 'echo $(( $(cat "$STATE_DIR/clock") + $1 )) > "$STATE_DIR/clock"\n',
    "date": 'cat "$STATE_DIR/clock"\n',
}


def build_job() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["build"]


def step_run(prefix: str) -> str:
    return next(s["run"] for s in build_job()["steps"] if s.get("name", "").startswith(prefix))


def decide(
    tmp_path: Path, after: str, before: str = "pending", switch_after: int = 0, curl_cost: int = 0
) -> tuple[str, int, int]:
    """Run the decide step for a push; returns (SKIP_TESTS, polls, seconds waited)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}")
        (bin_dir / name).chmod(0o755)
    (tmp_path / "clock").write_text(f"{START}\n")
    github_env = tmp_path / "github_env"
    script = step_run("Decide").replace("${{ github.sha }}", "a" * 40)
    res = subprocess.run(
        ["bash", "-e", "-c", script],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "EVENT": "push",
            "GIT_TOKEN": "dummy",
            "GITHUB_ENV": str(github_env),
            "STATE_DIR": str(tmp_path),
            "BEFORE": before,
            "AFTER": after,
            "SWITCH_AT": str(START + switch_after),
            "CURL_COST": str(curl_cost),
        },
        capture_output=True,
        text=True,
        timeout=100,
    )
    assert res.returncode == 0, res.stderr
    skip = github_env.read_text().removeprefix("SKIP_TESTS=").strip()
    polls = len((tmp_path / "polls").read_text().splitlines())
    return skip, polls, int((tmp_path / "clock").read_text()) - START


def test_success_at_once_skips_the_suite(tmp_path):
    assert decide(tmp_path, "success") == ("1", 1, 0)


def test_pending_for_an_hour_then_success_skips_the_suite(tmp_path):
    skip, _, waited = decide(tmp_path, "success", switch_after=60 * 60)
    assert (skip, waited) == ("1", 60 * 60)


@pytest.mark.parametrize("state", ["failure", "error"])
def test_red_ci_stops_after_one_poll(tmp_path, state):
    assert decide(tmp_path, state) == ("", 1, 0)


@pytest.mark.parametrize("state", ["pending", ""])
def test_wait_ends_at_75_minutes_even_with_slow_curl(tmp_path, state):
    skip, _, waited = decide(tmp_path, state, before=state, curl_cost=30)
    assert skip == ""
    # at most one poll (30 s curl + 15 s sleep) over the deadline
    assert WAIT <= waited <= WAIT + 45


def test_job_timeout_allows_both_waits():
    ci_wait = int(re.search(r"DEADLINE=.*\+ (\d+) \* 60", step_run("Decide")).group(1))
    kaniko = step_run("Build and push")
    polls = int(re.search(r"for i in \$\(seq 1 (\d+)\)", kaniko).group(1))
    pause = int(re.search(r"^\s*sleep (\d+)$", kaniko, re.M).group(1))
    timeout = build_job()["timeout-minutes"]
    assert (ci_wait, timeout) == (75, 130)
    assert timeout >= ci_wait + polls * pause / 60 + 10
