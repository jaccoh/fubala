"""Guard for the wait budget and timing markers in .gitea/workflows/ci.yml.

Runs 5944/5945: the 35 min wait loop expired while the backend suite was still
running. The wait loop must end at least 5 min before the job timeout, and
both backend containers must print `backend suite: N s`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CI = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"


def job_text(job: str) -> str:
    text = CI.read_text()
    m = re.search(rf"^  {job}:\n(.*?)(?=^  [a-z_-]+:\n|\Z)", text, re.S | re.M)
    assert m, job
    return m.group(1)


@pytest.mark.parametrize("job", ["test", "land"])
def test_wait_loop_ends_five_minutes_before_job_timeout(job: str) -> None:
    body = job_text(job)
    timeout_min = int(re.search(r"^    timeout-minutes: (\d+)", body, re.M).group(1))
    # Job-level loop: unescaped $(seq 1 N); container loops use \$(seq ...).
    loops = re.findall(r"(?<!\\)\$\(seq 1 (\d+)\)", body)
    assert len(loops) == 1, loops
    after = body[body.index(f"$(seq 1 {loops[0]})") :]
    sleep = int(re.search(r"^\s+sleep (\d+)$", after, re.M).group(1))
    assert timeout_min * 60 - int(loops[0]) * sleep >= 300


@pytest.mark.parametrize("job,container", [("test", "backend"), ("land", "land")])
def test_backend_container_prints_suite_time(job: str, container: str) -> None:
    body = job_text(job)
    m = re.search(
        rf"^            - name: {container}\n(.*?)(?=^            - name: |\Z)",
        body,
        re.S | re.M,
    )
    assert m, container
    args = m.group(1).split("args:", 1)[1]
    assert "backend suite:" in args
