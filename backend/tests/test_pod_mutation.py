"""AI review mutation and spill runs in the worker pod: the real `_MUTATE_SCRIPT` with an
exec stdin that never gets EOF.

The Kubernetes exec stream has no reliable stdin EOF (`RealKubeApi.exec` writes
the payload and leaves the stream open until the process exits or the backend
bound runs out). `OpenStdinKube` behaves the same way: it runs every exec argv
locally (with `/work` remapped), writes stdin and keeps the pipe open. A script
that reads its stdin to EOF blocks until the fake's own cap, which surfaces as
rc 124: the production hang.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from test_headless import _init_repo
from test_pod_executor import SETTINGS, FakeKube

from app import pods, review_evidence, workspaces

needs_setsid = pytest.mark.skipif(
    not (shutil.which("setsid") and shutil.which("timeout")),
    reason="needs util-linux `setsid --wait` and coreutils `timeout`: the pod exec scripts in "
    "app/pods.py exec them; production pods are Linux",
)

STORY = "mut123"
EXEC_CAP = 12.0  # the fake's own bound on one exec (the ws deadline)

CALC = "def add(a, b):\n    return a + b\n"
CHECK = "from calc import add\n\nassert add(2, 3) == 5, add(2, 3)\nprint('ok')\n"


class OpenStdinKube(FakeKube):
    """Runs exec argv locally; `/work` is `root`. stdin is written and never
    closed while the process runs; past the cap it is closed (like `ws.close()`)
    and TimeoutError is raised."""

    def __init__(self, root: Path, **kw):
        super().__init__(**kw)
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(root / "cache" / "home"),
            # a same-size mutation in the same mtime second would reuse the .pyc
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def exec(self, name, argv, stdin_bytes, on_output, timeout):
        self.execs.append((list(argv), stdin_bytes))
        if argv[:3] in (["sh", "-c", pods.KILL_SCRIPT], ["sh", "-c", pods.REAP_SCRIPT]):
            return 0, "", ""  # never signal host processes
        real = [a.replace("/work", str(self.root)) for a in argv]
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(
                real, stdin=subprocess.PIPE, stdout=out, stderr=err, env=self.env
            )  # fmt: skip
            assert proc.stdin is not None
            if stdin_bytes:
                proc.stdin.write(stdin_bytes)
                proc.stdin.flush()
            try:
                rc = proc.wait(timeout=min(timeout, EXEC_CAP))
            except subprocess.TimeoutExpired:
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                raise TimeoutError(f"exec exceeded {min(timeout, EXEC_CAP):.0f}s") from None
            proc.stdin.close()
            out.seek(0)
            err.seek(0)
            text = out.read().decode("utf-8", "replace")
            if on_output is not None and text:
                on_output(text)
            return rc, text, err.read().decode("utf-8", "replace")


@pytest.fixture(autouse=True)
def pod_env(monkeypatch):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    pods._WARNED.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()


@needs_setsid
def test_mutations_run_at_once_with_stdin_left_open(tmp_path):
    root = _init_repo(tmp_path / "proj")
    wt, _base, _new = workspaces.create(root, STORY)
    wt = Path(wt)
    (wt / "calc.py").write_text(CALC)
    (wt / "check.py").write_text(CHECK)
    kube = OpenStdinKube(tmp_path / "pod")
    ex = pods.PodExecutor(
        STORY, {**SETTINGS, "run_executor": "pod"}, kube_factory=lambda: kube, mode="pod"
    )
    pod_calc = tmp_path / "pod" / "repo" / "calc.py"
    command = "python3 check.py"
    try:
        ex.sync_workspace(wt)
        assert pod_calc.read_text() == CALC

        rc, output = ex.run(command, "", None, 60.0)
        assert rc == 0, output  # the baseline is green

        mutations = [
            ("def add(a, b):\n    return a - b\n", review_evidence.KILLED),
            ("def add(a, b):\n    # same behaviour\n    return b + a\n", review_evidence.SURVIVED),
        ]
        for mutated, want in mutations:
            start = time.monotonic()
            rc, output = ex.run_mutation("calc.py", mutated.encode(), command, 60.0)
            elapsed = time.monotonic() - start
            assert rc != 124, output
            assert elapsed < 10.0, f"mutation run took {elapsed:.1f}s"
            assert review_evidence.mutation_status(rc) == want, (rc, output)
            assert pod_calc.read_text() == CALC  # the trap restored the file
        assert (wt / "calc.py").read_text() == CALC
    finally:
        ex.close()


@needs_setsid
def test_mutation_frame_writes_an_empty_file_and_rejects_a_short_stream(tmp_path):
    repo = tmp_path / "pod" / "repo"
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text(CALC)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo, check=True,
    )  # fmt: skip
    kube = OpenStdinKube(tmp_path / "pod")
    probe = "[ -s calc.py ] && exit 1; exit 0"  # the mutated file is empty
    argv = ["sh", "-c", pods._MUTATE_SCRIPT, "_", pods.REPO_DIR, "calc.py", probe, "30", "1"]

    # an empty mutated file is a mutation run, not a framing error
    rc, _out, err = kube.exec("pod", argv, b"0\n", None, 30.0)
    assert rc == 0, err
    assert (repo / "calc.py").read_text() == CALC

    # a stream cut off mid-file (EOF before <N> bytes) never counts as a run
    real = [a.replace("/work", str(kube.root)) for a in argv]
    res = subprocess.run(real, input=b"10\nshort", capture_output=True, env=kube.env, timeout=30)
    assert res.returncode == 125, res.stderr
    assert (repo / "calc.py").read_text() == CALC


def test_spill_with_stdin_left_open(tmp_path):
    kube = OpenStdinKube(tmp_path / "pod")
    ex = pods.PodExecutor(
        STORY, {**SETTINGS, "run_executor": "pod"}, kube_factory=lambda: kube, mode="pod"
    )
    data = ("line \u00e9\u4e2d\U0001f600\n" * (pods.SPILL_BYTES // 8)).encode()
    assert len(data) > pods.SPILL_BYTES + 1
    try:
        ex.prepare()
        t0 = time.monotonic()
        ex._spill("/work/.exec/1.prompt", data)
        assert time.monotonic() - t0 < 5
        assert (tmp_path / "pod" / ".exec" / "1.prompt").read_bytes() == data
    finally:
        ex.close()


def test_spill_short_stream_exits_nonzero(tmp_path):
    f = tmp_path / "out"
    r = subprocess.run(
        ["sh", "-c", pods._SPILL_SCRIPT.replace("/work/.exec", str(tmp_path)), "_", str(f)],
        input=b"10\nshort",
        capture_output=True,
    )
    assert r.returncode == 125


# ---- per-process memory cap ----------------------------------------------------

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="needs /proc and util-linux setsid")
# touches every page (a bytearray(n) would stay lazy and keep RSS flat)
HOG = "x = b'x' * (300 << 20)\nimport time\ntime.sleep(30)\n"


@linux_only
def test_mutation_over_memory_cap_is_killed_alone_and_the_next_one_runs(tmp_path):
    root = _init_repo(tmp_path / "proj")
    wt, _base, _new = workspaces.create(root, STORY)
    wt = Path(wt)
    (wt / "calc.py").write_text(CALC)
    (wt / "check.py").write_text(CHECK)
    kube = OpenStdinKube(tmp_path / "pod")
    ex = pods.PodExecutor(
        STORY,
        {**SETTINGS, "run_executor": "pod", "worker_test_memory_cap": "64Mi"},
        kube_factory=lambda: kube,
        mode="pod",
    )
    try:
        ex.sync_workspace(wt)
        rc, output = ex.run_mutation("calc.py", (HOG + CALC).encode(), "python3 check.py", 60.0)
        assert rc != 0 and rc != 124, output
        assert ex.memcap_hit
        assert "memory cap exceeded: python3" in output, output
        assert "FUBALA-MEMCAP" not in output
        assert "worker pod lost" not in output
        assert ex.pod_name is not None  # nothing deleted the pod
        # the runner records it as killed with reason "memory cap"
        run = review_evidence.MutationRun(
            mutation=review_evidence.Mutation("calc.py", 2, "a", "b"),
            status=review_evidence.KILLED,
            rc=rc,
            reason="memory cap",
        )
        ledger = review_evidence.Ledger(mutations=[run])
        assert "**killed** (memory cap)" in review_evidence.render_section(ledger)

        rc, output = ex.run_mutation("calc.py", CALC.encode(), "python3 check.py", 60.0)
        assert rc == 0, output  # mutation 2 has its own result
        assert not ex.memcap_hit
        assert (tmp_path / "pod" / "repo" / "calc.py").read_text() == CALC
    finally:
        ex.close()


@linux_only
def test_verify_over_memory_cap_fails_with_a_memory_cap_note(tmp_path):
    kube = OpenStdinKube(tmp_path / "pod")
    ex = pods.PodExecutor(
        STORY,
        {**SETTINGS, "run_executor": "pod", "worker_test_memory_cap": "64Mi"},
        kube_factory=lambda: kube,
        mode="pod",
    )
    try:
        ex.prepare()
        (tmp_path / "pod" / "repo").mkdir(exist_ok=True)
        (tmp_path / "pod" / "repo" / "hog.py").write_text(HOG)
        rc, output = ex.run("python3 hog.py", "", None, 60.0)
        assert rc != 0
        assert "memory cap exceeded" in output
        assert "worker pod lost" not in output
        from app import runner

        assert "memory cap exceeded" in runner._first_failure_line("FAILED x\n" + output)
    finally:
        ex.close()


@linux_only
def test_memcap_never_kills_the_watcher_or_the_wrapper(tmp_path):
    # a 1 KiB cap is below every process: only the exclusion keeps the wrapper alive
    (tmp_path / "home").mkdir()
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(tmp_path / "home")}
    argv_outer = pods.exec_argv("echo ok", str(tmp_path), 30, 1, 1)
    argv_mutate = [
        "sh", "-c", pods._MUTATE_SCRIPT, "_", str(tmp_path), "f.txt", "echo ok", "30", "2",
        pods.MEMCAP_SCRIPT, "1",
    ]  # fmt: skip
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "f.txt").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"],
        cwd=tmp_path, check=True,
    )  # fmt: skip
    for argv, stdin in ((argv_outer, b""), (argv_mutate, b"2\nx\n")):
        argv = list(argv)
        argv[2] = argv[2].replace("/work/", f"{tmp_path}/")
        res = subprocess.run(
            argv, input=stdin, capture_output=True, timeout=120, env=env, start_new_session=True
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.decode() == "ok\n"
