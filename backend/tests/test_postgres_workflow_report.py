"""Guards for the test-postgres workflow and the Postgres engine teardown."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from test_ci_timeout_dump import _block

from app.config import Settings
from app.db import make_engine  # by name, like db_rows / legacy_schema do

WORKFLOW = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "test-postgres.yml"

_made: list = []


def test_pytest_report_flags_keep_reruns():
    # `-rR -rfE` keeps only the last -r, so reruns vanish: one flag only.
    text = WORKFLOW.read_text()
    assert "-rfER" in text
    assert "-rR -rfE" not in text


def _run_report(tmp_path, log, exits):
    fn = _block(WORKFLOW.read_text(), "report() {", "          }")
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        f'#!/bin/sh\ncase "$*" in *logs*) cat {tmp_path}/log ;; '
        "*exitCode*) printf 137 ;; *reason*) printf OOMKilled ;; esac\n"
    )
    kubectl.chmod(0o755)
    (tmp_path / "log").write_text(log)
    script = f'POD=p\nprint_container_exits() {{ echo "{exits}"; }}\n{fn}\nreport\n'
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITEA_STEP_SUMMARY": str(tmp_path / "sum"),
    }
    return subprocess.run(
        ["sh", "-c", script], env=env, capture_output=True, text=True, check=True
    ).stdout


def test_report_prints_per_chunk_and_total_counts_with_one_red_chunk(tmp_path):
    log = (
        "CHUNK_START 1/2 files=3\n"
        "[gw0] [ 10%] PASSED tests/a.py::ok\n"
        "RERUN tests/a.py::flaky\n"
        "=== 5 passed, 1 rerun in 3.00s ===\n"
        "CHUNK_END 1/2 exit 0\n"
        "CHUNK_START 2/2 files=3\n"
        "[gw1] [ 20%] FAILED tests/b.py::bad\n"
        "FAILED tests/b.py::bad - assert 1 == 2\n"
        "=== 1 failed, 2 passed in 1.00s ===\n"
        "CHUNK_END 2/2 exit 1\n"
    )
    exits = "container backend terminated: Error exit 1"
    out = _run_report(tmp_path, log, exits)
    assert "chunk 1/2: === 5 passed, 1 rerun in 3.00s ===" in out
    assert "chunk 2/2: === 1 failed, 2 passed in 1.00s ===" in out
    assert "total: 7 passed, 1 failed, 0 error, 1 rerun (2 chunks)" in out
    assert "RERUN tests/a.py::flaky" in out
    assert "FAILED tests/b.py::bad - assert 1 == 2" in out
    assert exits in (tmp_path / "sum").read_text()


def test_report_killed_chunk_has_reason_and_partial_counts(tmp_path):
    log = (
        "CHUNK_START 1/4 files=3\n"
        "=== 2 passed in 1.00s ===\n"
        "CHUNK_END 1/4 exit 0\n"
        "CHUNK_START 2/4 files=3\n"
        "[gw0] [ 10%] PASSED tests/a.py::ok\n"
        "[gw1] [ 20%] PASSED tests/a.py::ok2\n"
        "[gw1] [ 30%] FAILED tests/a.py::bad\n"
    )
    exits = "container backend terminated: OOMKilled exit 137"
    out = _run_report(tmp_path, log, exits)
    assert "chunk 2/4: no pytest summary: backend OOMKilled exit 137" in out
    assert "partial counts: 2 passed, 1 failed, 0 error, 0 rerun" in out
    assert "total: 4 passed, 1 failed, 0 error, 0 rerun (2 chunks)" in out
    assert exits in (tmp_path / "sum").read_text()


def _chunk(n, passed, extra=()):
    return (
        [f"CHUNK_START {n}/4 files=3", f"[gw0] [ 10%] PASSED tests/a.py::ok{n}"]
        + list(extra)
        + [f"=== {passed} passed in 1.00s ===", f"CHUNK_END {n}/4 exit 0"]
    )


def _block_lines(chunks):
    out = ["CHUNK_RESULTS_BEGIN"]
    for n, summary, lines, rc in chunks:
        out += [f"CHUNK_START {n}/4", summary, *lines, f"CHUNK_END {n}/4 exit {rc}"]
    return out + ["CHUNK_OUTPUT_BYTES 123", "CHUNK_RESULTS_END"]


_GREEN_BLOCK = _block_lines([(n, f"=== {n * 10} passed in 1.00s ===", [], 0) for n in range(1, 5)])


def test_report_rotation_green_counts_all_chunks_from_the_block(tmp_path):
    # the log starts in the middle of chunk 2
    stream = ["[gw0] [ 50%] PASSED tests/a.py::mid", "CHUNK_END 2/4 exit 0"]
    stream += _chunk(3, 30) + _chunk(4, 40)
    out = _run_report(tmp_path, "\n".join(stream + _GREEN_BLOCK) + "\n", "x")
    assert "first CHUNK_START: no" in out
    assert "CHUNK_OUTPUT_BYTES 123" in out
    for n in range(1, 5):
        assert f"chunk {n}/4: === {n * 10} passed in 1.00s ===" in out
    assert "total: 100 passed, 0 failed, 0 error, 0 rerun (4 chunks)" in out


def test_report_rotation_red_lists_failures_from_early_chunks(tmp_path):
    block = _block_lines(
        [
            (1, "=== 1 failed, 9 passed in 1.00s ===", ["FAILED tests/x.py::t"], 1),
            (2, "=== 20 passed in 1.00s ===", [], 0),
            (3, "=== 1 error, 29 passed in 1.00s ===", ["ERROR tests/y.py::u"], 1),
            (4, "=== 40 passed in 1.00s ===", [], 0),
        ]
    )
    stream = ["CHUNK_END 2/4 exit 0"] + _chunk(3, 30) + _chunk(4, 40)
    out = _run_report(tmp_path, "\n".join(stream + block) + "\n", "x")
    failing = out.split("=== failing tests ===")[1].split("=== reruns ===")[0]
    assert "FAILED tests/x.py::t" in failing and "ERROR tests/y.py::u" in failing
    assert "total: 98 passed, 1 failed, 1 error, 0 rerun (4 chunks)" in out


def test_report_normal_case_counts_each_chunk_once(tmp_path):
    block = _block_lines(
        [
            (
                1,
                "=== 1 failed, 9 passed, 1 rerun in 1.00s ===",
                ["FAILED tests/x.py::t", "RERUN tests/r.py::f"],
                1,
            ),
            (2, "=== 20 passed in 1.00s ===", [], 0),
            (3, "=== 30 passed in 1.00s ===", [], 0),
            (4, "=== 40 passed in 1.00s ===", [], 0),
        ]
    )
    stream = _chunk(1, 9, ["FAILED tests/x.py::t", "RERUN tests/r.py::f"])
    stream += _chunk(2, 20) + _chunk(3, 30) + _chunk(4, 40)
    out = _run_report(tmp_path, "\n".join(stream + block) + "\n", "x")
    assert "first CHUNK_START: yes" in out
    assert out.count("\nchunk ") == 4
    assert "total: 99 passed, 1 failed, 0 error, 1 rerun (4 chunks)" in out
    assert out.count("FAILED tests/x.py::t") == 1
    assert out.count("RERUN tests/r.py::f") == 1


def test_report_cut_off_log_without_block_says_truncated(tmp_path):
    log = "[gw0] [ 50%] PASSED tests/a.py::mid\nCHUNK_END 4/4 exit 0\n"
    out = _run_report(tmp_path, log, "x")
    assert "log truncated (rotation?): " in out
    assert "no chunk started" not in out


def _workflow_lines():
    # The backend script sits in an unquoted heredoc: `\$` is `$` in the pod.
    return re.sub(r"\\([$\\`])", r"\1", WORKFLOW.read_text()).splitlines()


def test_chunk_exit_code_survives_set_e_and_streams(tmp_path):
    # The real chunk command from the workflow, with `uv` stubbed to exit 3.
    line = next(
        ln.strip() for ln in _workflow_lines() if ln.strip().startswith("{ FUBALA_TEST_MEM_LOG")
    )
    script = (
        f"set -e\nuv() {{ echo streamed-out; return 3; }}\nCF={tmp_path}/cf\n"
        f'OUT={tmp_path}/o\nRCF={tmp_path}/rc\n: > "${{CF}}"\n{line}\n'
        'echo "CRC=$(cat "${RCF}")"\n'
    )
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True).stdout
    assert "streamed-out" in out and "CRC=3" in out
    assert (tmp_path / "rc").read_text().strip() == "3"


def _reprint_and_trap(tmp_path):
    lines = _workflow_lines()
    i = next(n for n, ln in enumerate(lines) if ln.strip() == "reprint() {")
    j = next(n for n in range(i, len(lines)) if lines[n] == " " * 16 + "}")
    fn = "\n".join(lines[i : j + 1])
    trap = next(ln.strip() for ln in lines if ln.strip().startswith("trap "))

    def sub(t):
        return (
            t.replace("/tmp/results", f"{tmp_path}/results")
            .replace("/tmp/pgout", f"{tmp_path}/pgout")
            .replace("/verdict/backend-done", f"{tmp_path}/done")
        )

    return sub(fn), sub(trap)


def test_exit_trap_reprints_results_and_always_touches_done(tmp_path):
    fn, trap = _reprint_and_trap(tmp_path)
    (tmp_path / "pgout").mkdir()
    (tmp_path / "pgout" / "chunk-1.out").write_text("12345")
    (tmp_path / "results").write_text("CHUNK_START 1/1\n= 3 passed =\nCHUNK_END 1/1 exit 0\n")
    out = subprocess.run(
        ["sh", "-c", f"set -e\n{fn}\n{trap}\nexit 0\n"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    lines = out.splitlines()
    assert lines[0] == "CHUNK_RESULTS_BEGIN" and lines[-1] == "CHUNK_RESULTS_END"
    assert "= 3 passed =" in lines and "CHUNK_OUTPUT_BYTES 5" in lines
    assert (tmp_path / "done").exists()
    # a failing reprint must not stop the touch
    (tmp_path / "done").unlink()
    subprocess.run(
        ["sh", "-c", f"set -e\nreprint() {{ return 1; }}\n{trap}\nexit 0\n"], check=True
    )
    assert (tmp_path / "done").exists()


def test_workflow_runs_the_suite_in_four_chunks_at_n2():
    text = WORKFLOW.read_text()
    assert "split -l" in text and "CHUNK_START" in text and "-n 2" in text
    assert "memory: 4Gi" in text and "memory: 1Gi" in text


@pytest.mark.skipif(not os.environ.get("FUBALA_TEST_DATABASE_URL"), reason="Postgres only")
def test_engine_from_imported_factory_is_created(tmp_path):
    engine = make_engine(Settings(database_url=os.environ["FUBALA_DATABASE_URL"]))
    with engine.connect():
        pass
    _made.append((engine, engine.pool))


@pytest.mark.skipif(not os.environ.get("FUBALA_TEST_DATABASE_URL"), reason="Postgres only")
def test_engine_from_imported_factory_is_disposed_after_the_test():
    # runs after the test above (same module, same worker order)
    if not _made:
        pytest.skip("creator test ran on another worker")
    engine, pool = _made[0]
    assert engine.pool is not pool


def _ml(cg, nodeid, rss="100.0", pid=1):
    return f"MEMLOG rss_mb={rss} cgroup_mb={cg} pid={pid} {nodeid}"


def _snap(n, seq, cg, top="python"):
    p = f"MEMSNAP {n}/4 seq={seq}"
    return [
        f"{p} cgroup_mb={cg}",
        f"{p} procs=7",
        f"{p} top pid=9 ppid=1 rss_kb=5 {top}",
        f"{p} anon_mb=1 file_mb=2 shmem_mb=3 kernel_mb=4",
    ]


def _mem_section(out):
    return out.split("=== memory per chunk ===")[1].split("=== failing tests ===")[0]


def test_report_memory_peak_order_cap_skip_and_midline(tmp_path):
    lines = ["CHUNK_START 1/4 files=9"]
    lines += [_ml(100, "tests/a.py::t1"), _ml(-1, "tests/zz.py::t")]
    lines += [_ml(150, "tests/b.py::t1"), _ml(140, "tests/c.py::t1")]
    lines += ["[gw0] PASSED tests/d.py::t " + _ml(200, "tests/d.py::t[x]")]  # mid-line
    for i, f in enumerate("efgh"):
        lines.append(_ml(200 + 10 * (i + 1), f"tests/{f}.py::t"))
    lines += ["=== 12 passed in 1s ===", "CHUNK_END 1/4 exit 0"]
    lines += ["CHUNK_START 2/4 files=1", "PASSED x", "CHUNK_END 2/4 exit 0"]
    out = _mem_section(_run_report(tmp_path, "\n".join(lines) + "\n", "x"))
    assert (
        "mem 1/4: peak cgroup_mb=240, top: tests/d.py +60, tests/b.py +50, tests/e.py +10, "
        "tests/f.py +10, tests/g.py +10\n"
    ) in out
    assert "tests/zz.py" not in out and "tests/h.py" not in out and "tests/a.py" not in out
    assert "mem 2/4: no MEMLOG lines" in out
    assert not any(ln.startswith("chunk ") for ln in out.splitlines())


def test_report_memory_oom_chunk_prints_highest_snapshot_and_block_not_doubled(tmp_path):
    lines = ["CHUNK_START 1/4 files=2", *_snap(1, 1, 500), _ml(500, "tests/a.py::t")]
    lines += [*_snap(1, 2, 3900, top="HOGGER"), _ml(3900, "tests/a.py::u")]
    lines += [*_snap(1, 3, 1000, top="late"), _ml(1000, "tests/b.py::t")]
    lines += ["CHUNK_START 2/4 files=2", *_snap(2, 1, 700, top="OTHER"), _ml(700, "tests/c.py::t")]
    # chunk 2 ends without CHUNK_END (OOM); the block repeats chunk 1
    lines += _block_lines([(1, "=== 1 passed in 1s ===", [_ml(9999, "tests/a.py::t")], 0)])
    out = _mem_section(_run_report(tmp_path, "\n".join(lines) + "\n", "x"))
    assert "mem 1/4: peak cgroup_mb=3900, top: tests/a.py +3400\n" in out
    assert "MEMSNAP 1/4 seq=2 top pid=9 ppid=1 rss_kb=5 HOGGER" in out
    assert "MEMSNAP 1/4 seq=2 anon_mb=1 file_mb=2 shmem_mb=3 kernel_mb=4" in out
    assert "late" not in out and "seq=1" not in out.split("mem 2/4")[0]
    assert "mem 2/4: peak cgroup_mb=700, top: none\n" in out
    assert "MEMSNAP 2/4 seq=1 top pid=9 ppid=1 rss_kb=5 OTHER" in out
    assert out.count("mem 1/4") == 1 and "9999" not in out


def test_workflow_has_memory_snapshot_loop():
    text = WORKFLOW.read_text()
    assert "procps" in text and "MEMSNAP" in text and "--sort=-rss" in text
    assert 'kill "\\${SNAP_PID}" 2>/dev/null || true' in text


def test_snap_loop_prints_one_prefixed_snapshot(tmp_path):
    lines = _workflow_lines()
    i = next(n for n, ln in enumerate(lines) if ln.strip() == "snap_loop() {")
    j = next(n for n in range(i, len(lines)) if lines[n] == " " * 16 + "}")
    fn = "\n".join(lines[i : j + 1]).replace("sleep 30", "exit 0")
    out = subprocess.run(
        ["sh", "-c", f"{fn}\nsnap_loop 3/4\n"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert out and all(ln.startswith("MEMSNAP 3/4 seq=1 ") for ln in out)
    assert any("cgroup_mb=" in ln for ln in out) and any(" procs=" in ln for ln in out)
    assert len([ln for ln in out if " top pid=" in ln]) <= 5
    assert all(len(ln) < 160 for ln in out)


def _mem_log(trace_lines):
    return (
        "CHUNK_START 1/1 files=2\n"
        "MEMLOG rss_mb=10.0 cgroup_mb=100 pid=1 tests/a.py::t\n"
        "MEMSNAP 1/1 seq=1 cgroup_mb=100\n"
        + "".join(f"{line}\n" for line in trace_lines)
        + "CHUNK_END 1/1 exit 0\n"
    )


def test_report_prints_last_memtrace_block_of_each_worker(tmp_path):
    out = _run_report(
        tmp_path,
        _mem_log(
            [
                "MEMTRACE gw0 seq=1 size_kb=+1.0 count=+1 a.py:1",
                "MEMTRACE gw1 seq=1 size_kb=+2.0 count=+2 b.py:1",
                "MEMTRACE gw0 seq=2 size_kb=+3.0 count=+3 a.py:2",
                "MEMTRACE gw0 seq=2 gc builtins.dict +5 total=9",
                "MEMTRACE gw1 seq=2 size_kb=+4.0 count=+4 b.py:2",
            ]
        ),
        "x",
    )
    assert "MEMTRACE gw0 seq=1" not in out and "MEMTRACE gw1 seq=1" not in out
    lines = out.splitlines()
    snap = lines.index("MEMSNAP 1/1 seq=1 cgroup_mb=100")
    got = [x for x in lines if x.startswith("MEMTRACE ")]
    assert got == [
        "MEMTRACE gw0 seq=2 size_kb=+3.0 count=+3 a.py:2",
        "MEMTRACE gw0 seq=2 gc builtins.dict +5 total=9",
        "MEMTRACE gw1 seq=2 size_kb=+4.0 count=+4 b.py:2",
    ]
    assert lines.index(got[0]) > snap


def test_report_without_memtrace_prints_none(tmp_path):
    out = _run_report(tmp_path, _mem_log([]), "x")
    assert "MEMTRACE" not in out
    assert "mem 1/1: peak cgroup_mb=100" in out


def test_chunk_command_flags_and_tracemalloc_input():
    text = WORKFLOW.read_text()
    line = next(x for x in text.splitlines() if "{ FUBALA_TEST_MEM_LOG" in x)
    assert line.strip().startswith("{ FUBALA_TEST_MEM_LOG=1 ")
    assert "FUBALA_TEST_TRACEMALLOC=${TRACEMALLOC}" in line
    for flag in ("--show-capture=no", "--log-level=WARNING", "-v ", "-rfER"):
        assert flag in line
    assert "FUBALA_TEST_TRACEMALLOC=1" not in text
    assert re.search(r'inputs:\n\s+tracemalloc:\n(.*\n)*?\s+default: "0"', text)
