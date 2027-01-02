"""Guard for lint-first in .gitea/workflows/ci.yml: both backend containers run
ruff after `uv sync --locked` and before pytest, while `set -e` is active, so a
lint error stops the container before the suite starts."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CI = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
RUFF = "uv run ruff check . --output-format concise"


def container(name: str) -> list[str]:
    """The stripped script lines of one container, up to the frontend one."""
    body = re.search(rf"- name: {name}\n(.*?)- name: frontend\n", CI.read_text(), re.S)
    assert body, name
    return [line.strip() for line in body.group(1).splitlines()]


def at(lines: list[str], prefix: str) -> int:
    hits = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    assert hits, prefix
    return hits[0]


@pytest.mark.parametrize("name", ["backend", "land"])
def test_ruff_runs_before_pytest(name):
    lines = container(name)
    order = [at(lines, p) for p in ("uv sync --locked", RUFF, "set +e", "uv run pytest")]
    assert order == sorted(order)
    assert lines[order[1]] == RUFF  # nothing like "|| true" after it


def test_land_lints_the_merge_result():
    lines = container("land")
    assert at(lines, 'git merge "origin/') < at(lines, RUFF)
