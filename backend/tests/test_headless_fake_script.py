"""Unit tests of the fake claude CLI's `script` mode variables."""

import json
import os
import signal
import subprocess
import time
from pathlib import Path

from headless_helpers import install_fake_claude, wait_for_park

CODE = "=== CODE REQUEST ===\nbuild it"
FIX = "=== FIX REQUEST ===\nfix it"
CONFLICT = "=== MERGE CONFLICT RESOLUTION REQUEST ===\n- a.py"
RETRY = "=== CODE REJECT RETRY ===\ntry again"


def _install(tmp_path: Path, name: str, env: dict[str, str]) -> tuple[Path, Path]:
    root = tmp_path / name
    cwd = root / "cwd"
    cwd.mkdir(parents=True)
    return install_fake_claude(root, "script", env=env) / "claude", cwd


def _run(claude: Path, cwd: Path, prompt: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(claude), "-p", prompt], cwd=cwd, capture_output=True, text=True, timeout=30
    )


def test_code_round_writes_content_and_creates_parents(tmp_path):
    claude, cwd = _install(
        tmp_path,
        "w",
        {"FAKE_CLAUDE_WRITE_PATH": "sub/dir/f.txt", "FAKE_CLAUDE_WRITE_CONTENT": "one"},
    )
    proc = _run(claude, cwd, CODE)
    assert proc.returncode == 0
    assert '"type": "result"' in proc.stdout
    assert (cwd / "sub/dir/f.txt").read_text() == "one"


def test_rewrite_content_from_second_code_round(tmp_path):
    log = tmp_path / "log.jsonl"
    claude, cwd = _install(
        tmp_path,
        "rw",
        {
            "FAKE_CLAUDE_PROMPT_LOG": str(log),
            "FAKE_CLAUDE_WRITE_PATH": "f.txt",
            "FAKE_CLAUDE_WRITE_CONTENT": "one",
            "FAKE_CLAUDE_REWRITE_CONTENT": "two",
        },
    )
    _run(claude, cwd, CODE)
    assert (cwd / "f.txt").read_text() == "one"
    _run(claude, cwd, CODE)
    assert (cwd / "f.txt").read_text() == "two"


def test_retry_content_set_and_unset(tmp_path):
    base = {"FAKE_CLAUDE_WRITE_PATH": "f.txt", "FAKE_CLAUDE_WRITE_CONTENT": "one"}
    claude, cwd = _install(tmp_path, "rt1", {**base, "FAKE_CLAUDE_RETRY_CONTENT": "retried"})
    assert _run(claude, cwd, RETRY).returncode == 0
    assert (cwd / "f.txt").read_text() == "retried"
    claude, cwd = _install(tmp_path, "rt2", base)
    assert _run(claude, cwd, RETRY).returncode == 0
    assert not (cwd / "f.txt").exists()


def test_fix_content_set_and_unset(tmp_path):
    claude, cwd = _install(
        tmp_path, "fx1", {"FAKE_CLAUDE_FIX_PATH": "d/fixed.txt", "FAKE_CLAUDE_FIX_CONTENT": "ok"}
    )
    assert _run(claude, cwd, FIX).returncode == 0
    assert (cwd / "d/fixed.txt").read_text() == "ok"
    claude, cwd = _install(tmp_path, "fx2", {"FAKE_CLAUDE_WRITE_PATH": "f.txt"})
    assert _run(claude, cwd, FIX).returncode == 0
    assert list(cwd.iterdir()) == []


def test_conflict_round_writes_nothing(tmp_path):
    claude, cwd = _install(
        tmp_path,
        "cf",
        {
            "FAKE_CLAUDE_WRITE_PATH": "f.txt",
            "FAKE_CLAUDE_WRITE_CONTENT": "one",
            "FAKE_CLAUDE_FIX_PATH": "x.txt",
        },
    )
    assert _run(claude, cwd, CONFLICT).returncode == 0
    assert list(cwd.iterdir()) == []


def test_delay_sleeps_at_least_the_given_seconds(tmp_path):
    claude, cwd = _install(tmp_path, "dl", {"FAKE_CLAUDE_DELAY": "0.5"})
    start = time.monotonic()
    assert _run(claude, cwd, CODE).returncode == 0
    assert time.monotonic() - start >= 0.5


def test_park_blocks_until_killed(tmp_path):
    marker = tmp_path / "park" / "pid"
    claude, cwd = _install(
        tmp_path,
        "pk",
        {
            "FAKE_CLAUDE_PARK_ON": "code",
            "FAKE_CLAUDE_PARK_MARKER": str(marker),
            "FAKE_CLAUDE_WRITE_PATH": "f.txt",
            "FAKE_CLAUDE_WRITE_CONTENT": "wip",
        },
    )
    proc = subprocess.Popen(
        [str(claude), "-p", CODE],
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        pid = wait_for_park(marker)
        assert pid == proc.pid
        os.kill(pid, 0)
        assert proc.poll() is None
        assert (cwd / "f.txt").read_text() == "wip"
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    assert proc.returncode != 0


def test_park_only_on_listed_kinds(tmp_path):
    claude, cwd = _install(
        tmp_path,
        "pk2",
        {"FAKE_CLAUDE_PARK_ON": "fix", "FAKE_CLAUDE_PARK_MARKER": str(tmp_path / "m")},
    )
    assert _run(claude, cwd, CODE).returncode == 0
    assert not (tmp_path / "m").exists()


def test_prompt_log_records_kind_and_prompt(tmp_path):
    log = tmp_path / "log.jsonl"
    claude, cwd = _install(tmp_path, "lg", {"FAKE_CLAUDE_PROMPT_LOG": str(log)})
    prompts = [CODE, FIX, CONFLICT, RETRY, "no marker here"]
    for prompt in prompts:
        assert _run(claude, cwd, prompt).returncode == 0
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["kind"] for r in rows] == ["code", "fix", "conflict", "reject_retry", "other"]
    assert [r["prompt"] for r in rows[:4]] == prompts[:4]
    assert rows[4]["prompt"] == ""


def test_prompt_log_records_system_prompt(tmp_path):
    log = tmp_path / "log.jsonl"
    claude, cwd = _install(tmp_path, "sp", {"FAKE_CLAUDE_PROMPT_LOG": str(log)})
    with_sys = subprocess.run(
        [str(claude), "-p", CODE, "--system-prompt", "SYS"],
        cwd=cwd, capture_output=True, text=True, timeout=30,
    )
    assert with_sys.returncode == 0
    assert _run(claude, cwd, CODE).returncode == 0
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows[0]["system_prompt"] == "SYS"
    assert rows[1]["system_prompt"] is None


def test_rewrite_path_redirects_the_second_code_round(tmp_path):
    log = tmp_path / "log.jsonl"
    claude, cwd = _install(
        tmp_path,
        "rwp",
        {
            "FAKE_CLAUDE_PROMPT_LOG": str(log),
            "FAKE_CLAUDE_WRITE_PATH": "big.py",
            "FAKE_CLAUDE_WRITE_CONTENT": "one",
            "FAKE_CLAUDE_REWRITE_CONTENT": "two",
            "FAKE_CLAUDE_REWRITE_PATH": "cancel.py",
        },
    )
    _run(claude, cwd, CODE)
    assert (cwd / "big.py").read_text() == "one"
    assert not (cwd / "cancel.py").exists()
    _run(claude, cwd, CODE)
    assert (cwd / "cancel.py").read_text() == "two"
    assert (cwd / "big.py").read_text() == "one"
