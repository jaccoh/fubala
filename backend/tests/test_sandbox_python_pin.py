"""The story sandbox must run a repo that pins an exact CPython patch release.

The image build installs 3.15.3 (Dockerfile base stage). The fixture test runs
a `requires-python = "==3.15.3"` repo through `_run_verify_command` offline
(UV_PYTHON_DOWNLOADS=never), so it only passes where the interpreter is really
installed. It skips elsewhere, except in the image test stage, which sets
FUBALA_EXPECT_PYTHON=3.15.3 so a missing interpreter fails the build.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from app.runner import _run_verify_command

PINNED = "3.15.3"
VERIFY = "uv run python -m unittest"


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@local", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def _fixture_repo(root: Path, pin: str) -> Path:
    repo = root / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "pinned"\nversion = "0"\n'
        f'requires-python = "=={pin}"\ndependencies = []\n'
    )
    (repo / "test_pinned.py").write_text(
        "import unittest\n\n\n"
        "class PinnedTest(unittest.TestCase):\n"
        "    def test_runs(self):\n"
        "        self.assertTrue(True)\n"
    )
    _git("init", "-q", cwd=repo)
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "fixture", cwd=repo)
    return repo


def _have_interpreter(version: str) -> bool:
    try:
        found = subprocess.run(
            ["uv", "python", "find", version],
            capture_output=True,
            env={**os.environ, "UV_PYTHON_DOWNLOADS": "never"},
        )
    except FileNotFoundError:
        return False
    return found.returncode == 0


def test_verify_runs_repo_pinned_to_exact_patch(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    if not _have_interpreter(PINNED):
        if os.environ.get("FUBALA_EXPECT_PYTHON") == PINNED:
            pytest.fail(f"FUBALA_EXPECT_PYTHON={PINNED} but uv cannot find it")
        pytest.skip(f"no CPython {PINNED} in this sandbox")
    repo = _fixture_repo(tmp_path, PINNED)
    rc, output = _run_verify_command(repo, VERIFY, 120, allow_local=True)
    assert rc == 0, output
    assert "Ran 1 test" in output, output


def test_missing_interpreter_fails_in_one_line(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_PYTHON_DOWNLOADS", "never")
    if not _have_interpreter("3.12") and not _have_interpreter(PINNED):
        pytest.skip("uv is not usable in this sandbox")
    repo = _fixture_repo(tmp_path, "3.15.99")
    rc, output = _run_verify_command(repo, VERIFY, 120, allow_local=True)
    assert rc != 0, output
    assert len([ln for ln in output.splitlines() if "3.15.99" in ln]) == 1, output
