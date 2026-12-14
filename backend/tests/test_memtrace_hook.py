"""The opt-in MEMTRACE hook in conftest.py, run in a child pytest."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
_F = "tests/test_postgres_workflow_report.py"
FAST = [
    f"{_F}::test_pytest_report_flags_keep_reruns",
    f"{_F}::test_chunk_command_flags_and_tracemalloc_input",
    f"{_F}::test_report_without_memtrace_prints_none",
]
DIFF = re.compile(r"^MEMTRACE (\S+) seq=(\d+) size_kb=[+-]\d+(\.\d+)? count=[+-]\d+ .+:\d+")
GC = re.compile(r"^MEMTRACE (\S+) seq=(\d+) gc \S+ [+-]\d+ total=\d+$")


def _run(*extra):
    env = {**os.environ, "FUBALA_TEST_TRACEMALLOC": "1", "FUBALA_TEST_TRACEMALLOC_EVERY": "1"}
    env.pop("FUBALA_TEST_DATABASE_URL", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *extra, *FAST],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=300,
    )


def test_standalone_run_prints_well_formed_blocks():
    r = _run()
    assert r.returncode == 0, r.stdout + r.stderr
    lines = [x for x in r.stderr.splitlines() if x.startswith("MEMTRACE ")]
    for seq in (1, 2, 3):
        block = [x for x in lines if f" seq={seq} " in x]
        diffs = [x for x in block if DIFF.match(x)]
        gcs = [x for x in block if GC.match(x)]
        assert diffs and gcs and len(diffs) <= 15 and len(gcs) <= 10
        assert len(diffs) + len(gcs) == len(block)
        assert all(x.startswith(f"MEMTRACE main seq={seq} ") for x in block)


def test_xdist_controller_never_traces():
    r = _run("-n", "1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "MEMTRACE gw0 seq=1 " in r.stderr
    assert "MEMTRACE main" not in r.stderr
