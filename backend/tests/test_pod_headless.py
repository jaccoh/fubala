"""Worker pods 3: the headless `claude -p` round runs in the worker pod.

`LocalPodKube` is a fake KubeApi that really executes every exec argv on this
machine with `/work` remapped to a temp dir: the stdin frame parsing, the
in-pod commit and the bundle pull-back all run for real against git, with the
fake `claude` from headless_fake_claude.py as the CLI.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
from db_rows import write_sql
from headless_helpers import wait_for_condition, wait_for_status
from sqlmodel import Session, select
from test_headless import (
    SECRET_KEY,
    PromptRecordingGateway,
    _events,
    _headless_client,
    _headless_conflict_story,
    _init_repo,
    _no_key_anywhere,
    _run_headless_story,
    _seed_provider,
    install_fake_claude,
    make_config,
    on_path,
)
from test_pod_executor import SETTINGS, FakeKube
from test_pod_spec import parse_frame
from test_slots import SlotGateway, coder_settings, make_runner

from app import code_graph, pods, procs, runner, workspaces
from app import headless as hx
from app.models import Story, StoryEvent, StoryNote, StoryStatus

needs_setsid = pytest.mark.skipif(
    not (shutil.which("setsid") and shutil.which("timeout")),
    reason="needs util-linux `setsid --wait` and coreutils `timeout`: the pod exec scripts in "
    "app/pods.py exec them; production pods are Linux",
)

STORY = "abc123"


def kind_of(argv: list[str]) -> str:
    if argv[0] == "git":
        return "git"
    if argv[:2] == ["sh", "-c"]:
        return {
            pods.HEADLESS_SCRIPT: "headless",
            pods.SYNC_SCRIPT: "sync",
            pods.PULL_SCRIPT: "pull",
            pods.MANIFEST_SCRIPT: "manifest",
            pods.TREE_SCRIPT: "tree",
            pods.TRANSCRIPT_SCRIPT: "transcript",
            pods.KILL_SCRIPT: "kill",
            pods.REAP_SCRIPT: "reap",
            pods._SPILL_SCRIPT: "spill",
        }.get(argv[2], "run")
    return argv[0]


class LocalPodKube(FakeKube):
    """Runs the exec argv locally; `/work` is `root`. stdout reaches
    `on_output` in `chunk`-sized pieces (lines split across calls)."""

    def __init__(self, root: Path, bindir: Path, *, chunk: int = 7, **kw):
        super().__init__(**kw)
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.env = {
            "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
            "HOME": str(root / "cache" / "home"),
        }
        self.chunk = chunk
        self.order: list[str] = []
        self.run_codes: list[int] = []  # exit codes of the verify execs
        self.hooks: dict[str, object] = {}

    def delete_pod(self, name):
        self.order.append("delete")
        super().delete_pod(name)

    def exec(self, name, argv, stdin_bytes, on_output, timeout):
        kind = kind_of(argv)
        self.order.append(kind)
        self.execs.append((list(argv), stdin_bytes))
        hook = self.hooks.get(kind)
        if hook is not None:
            return hook(argv, stdin_bytes, on_output)
        if kind in ("kill", "reap"):  # never signal host processes
            return 0, "", ""
        real = [a.replace("/work", str(self.root)) for a in argv]
        if kind == "headless":
            # a spilled prompt's path is part of the CLI argv inside the frame
            env, child = parse_frame(stdin_bytes)
            child = [a.replace("/work/.exec", f"{self.root}/.exec") for a in child]
            stdin_bytes = pods.headless_frame(int(stdin_bytes.split()[0]), env, child)
        try:
            res = subprocess.run(
                real, input=stdin_bytes or b"", capture_output=True,
                timeout=timeout, env=self.env,
            )  # fmt: skip
        except subprocess.TimeoutExpired as e:
            raise TimeoutError(f"exec exceeded {timeout}") from e
        if kind == "run":
            self.run_codes.append(res.returncode)
        out = res.stdout.decode("utf-8", "replace")
        if on_output is not None:
            for i in range(0, len(out), self.chunk):
                on_output(out[i : i + self.chunk])
        return res.returncode, out, res.stderr.decode("utf-8", "replace")


@pytest.fixture(autouse=True)
def pod_env(monkeypatch, tmp_path):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    # the per-round CLAUDE_CONFIG_DIR travels in the stdin frame, where the
    # fake cannot remap /work: point it at the fake pod root directly
    monkeypatch.setattr(pods, "CLAUDE_DIR", str(tmp_path / "pod" / ".claude"))
    pods._WARNED.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout


def story_worktree(tmp_path: Path) -> tuple[str, Path]:
    root = _init_repo(tmp_path / "proj")
    wt, _base, _new = workspaces.create(root, STORY)
    return root, Path(wt)


def make_executor(kube, lines=None) -> pods.PodExecutor:
    return pods.PodExecutor(
        STORY,
        {**SETTINGS, "run_executor": "pod"},
        story_log=(lines.append if lines is not None else None),
        kube_factory=lambda: kube,
        mode="pod",
    )


def run(ex, root, wt, config, events=None, notes=None):
    return ex.run_headless(
        "=== CODE REQUEST === implement the feature",
        config,
        (events.append if events is not None else None),
        workspace=wt,
        project_root=root,
        commit_message=f"story {STORY}: coder output",
        on_artefacts=(notes.extend if notes is not None else None),
    )


def refs(repo: str) -> dict[str, str]:
    out = git(Path(repo), "for-each-ref", "--format=%(refname) %(objectname)")
    return dict(line.split(" ", 1) for line in out.splitlines())


# ---- the exec contract --------------------------------------------------------------


@needs_setsid
def test_cli_exec_carries_neither_token_nor_prompt_and_work_comes_back(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    root, wt = story_worktree(tmp_path)
    (wt / "README.md").write_text("# demo\nlocal uncommitted edit\n")
    (wt / "notes.txt").write_text("untracked local file\n")
    start = git(wt, "rev-parse", "HEAD").strip()
    before = refs(root)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))
    lines: list[str] = []
    events: list[dict] = []
    config = make_config(artifacts_dir=str(tmp_path / "artifacts"))

    outcome = run(make_executor(kube, lines), root, wt, config, events)

    assert outcome.outcome == "ok", outcome.reason
    headless_execs = [(a, s) for a, s in kube.execs if kind_of(a) == "headless"]
    assert len(headless_execs) == 1
    argv, stdin = headless_execs[0]
    assert argv == ["sh", "-c", pods.HEADLESS_SCRIPT, "_", pods.REPO_DIR, argv[5]]
    for a, _s in kube.execs:
        assert SECRET_KEY not in " ".join(a) and "implement the feature" not in " ".join(a)
    assert SECRET_KEY.encode() in stdin and b"implement the feature" not in stdin
    spilled = [s for a, s in kube.execs if kind_of(a) == "spill"]
    assert len(spilled) == 1 and b"implement the feature" in spilled[0]
    assert SECRET_KEY not in repr(kube.created)
    assert SECRET_KEY not in caplog.text
    assert not any(SECRET_KEY in line for line in lines)
    assert SECRET_KEY not in repr(events)
    kept = Path(outcome.transcript_path)
    assert kept.is_file() and SECRET_KEY not in kept.read_text()
    assert "[REDACTED" in kept.read_text()

    # one commit on top of start, carrying the CLI's work AND the local
    # uncommitted state; the local worktree is clean and fast-forwarded
    assert git(wt, "rev-parse", "HEAD~1").strip() == start
    assert git(wt, "log", "-1", "--format=%s").strip() == f"story {STORY}: coder output"
    files = git(wt, "show", "--name-only", "--format=", "HEAD").split()
    assert sorted(files) == ["README.md", "feature.py", "notes.txt"]
    assert git(wt, "status", "--porcelain") == ""
    assert workspaces.commit(root, STORY, f"story {STORY}: coder output") == ""
    # no snapshot commit in the branch, no ref changed but the branch
    assert "fubala snapshot" not in git(wt, "log", "--format=%s")
    after = refs(root)
    changed = {r for r in before.keys() | after.keys() if before.get(r) != after.get(r)}
    assert changed == {f"refs/heads/fubala/{STORY}"}


@needs_setsid
def test_frame_survives_awkward_values(tmp_path):
    """Newlines, quotes and a trailing newline in prompt and env values reach
    the CLI byte for byte (the frame is length-prefixed, not line-based)."""
    capture = tmp_path / "argv.txt"
    bindir = install_fake_claude(tmp_path, "capture", env={"FAKE_CLAUDE_CAPTURE": str(capture)})
    kube = LocalPodKube(tmp_path / "pod", bindir)
    root, wt = story_worktree(tmp_path)
    prompt = "line one\n'quoted' \"double\" $HOME `x`\n\n"
    ex = make_executor(kube)
    outcome = ex.run_headless(
        prompt, make_config(), None, workspace=wt, project_root=root, commit_message="m"
    )
    assert outcome.outcome == "ok", outcome.reason
    assert capture.read_text() == "\n".join(hx.child_argv(make_config())[1:])
    assert Path(f"{capture}.prompt").read_bytes() == prompt.encode()


@needs_setsid
def test_chunked_stream_relays_match_the_local_path(tmp_path):
    config = make_config()
    local_events: list[dict] = []
    bindir = install_fake_claude(tmp_path, "ok")
    local_wt = Path(_init_repo(tmp_path / "local"))
    with on_path(bindir):
        local = hx.run_code_stage(
            story_id=STORY, worktree=local_wt, prompt="go", config=config,
            on_event=local_events.append,
        )  # fmt: skip
    root, wt = story_worktree(tmp_path)
    pod_events: list[dict] = []
    kube = LocalPodKube(tmp_path / "pod", bindir, chunk=5)
    remote = run(make_executor(kube), root, wt, config, pod_events)
    assert pod_events == local_events and pod_events
    for field in ("outcome", "reason", "num_turns", "usage", "summary", "exit_code"):
        assert getattr(remote, field) == getattr(local, field), field


@needs_setsid
def test_unchanged_head_skips_the_pull(tmp_path):
    root, wt = story_worktree(tmp_path)
    before = refs(root)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "capture"))
    outcome = run(make_executor(kube), root, wt, make_config())
    assert outcome.outcome == "ok"
    pulls = [i for i, k in enumerate(kube.order) if k == "pull"]
    assert len(pulls) == 1
    assert refs(root) == before


def test_pull_bundle_refuses_when_local_head_moved(tmp_path):
    root, wt = story_worktree(tmp_path)
    start = git(wt, "rev-parse", "HEAD").strip()
    pod = tmp_path / "fakepod"
    subprocess.run(["git", "clone", "-q", str(wt), str(pod)], check=True)
    (pod / "x.txt").write_text("pod\n")
    git(pod, "add", "-A")
    git(pod, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "pod work")
    new = git(pod, "rev-parse", "HEAD").strip()
    git(pod, "bundle", "create", str(tmp_path / "b.bundle"), f"{start}..HEAD")
    bundle = (tmp_path / "b.bundle").read_bytes()
    (wt / "y.txt").write_text("local\n")
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "local moved")
    moved = git(wt, "rev-parse", "HEAD").strip()
    before = refs(root)
    with pytest.raises(workspaces.WorkspaceError, match="moved"):
        workspaces.pull_bundle(wt, STORY, bundle, start, new)
    assert git(wt, "rev-parse", "HEAD").strip() == moved
    assert refs(root) == before  # the temporary ref is gone again
    # and the happy round trip from the same bundle
    git(wt, "reset", "-q", "--hard", start)
    workspaces.pull_bundle(wt, STORY, bundle, start, new)
    assert git(wt, "rev-parse", "HEAD").strip() == new
    assert (wt / "x.txt").read_text() == "pod\n"
    assert not [r for r in refs(root) if r.startswith(workspaces.PULL_REF_PREFIX)]


@needs_setsid
def test_artefact_guard_applies_to_the_pod_commit(tmp_path):
    bindir = tmp_path / "artefact-bin"
    bindir.mkdir()
    cli = bindir / "claude"
    cli.write_text(
        "#!/bin/sh\nmkdir -p build/lib && echo x > build/lib/x.py\n"
        "echo 'V = 1' > feature.py\n"
        'echo \'{"type": "result", "result": "done", "num_turns": 1}\'\n'
    )
    cli.chmod(0o755)
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", bindir)
    notes: list[str] = []
    outcome = run(make_executor(kube), root, wt, make_config(), notes=notes)
    assert outcome.outcome == "ok", outcome.reason
    assert notes == ["build/lib/x.py"]
    assert git(wt, "show", "--name-only", "--format=", "HEAD").split() == ["feature.py"]
    assert not (wt / "build").exists()  # the untracked artefact stays in the pod
    assert any(a[:3] == ["git", "-C", pods.REPO_DIR] for a, _ in kube.execs)


@needs_setsid
def test_pod_round_keeps_a_base_tracked_venv(tmp_path):
    bindir = tmp_path / "venv-bin"
    bindir.mkdir()
    cli = bindir / "claude"
    cli.write_text(
        "#!/bin/sh\necho 'V = 1' > feature.py\n"
        'echo \'{"type": "result", "result": "done", "num_turns": 1}\'\n'
    )
    cli.chmod(0o755)
    root = _init_repo(tmp_path / "proj")
    (Path(root) / ".gitignore").write_text(".venv/\n")
    (Path(root) / ".venv").mkdir()
    (Path(root) / ".venv" / "x.py").write_text("vendored = True\n")
    git(Path(root), "add", "-A")
    git(Path(root), "add", "-f", ".venv/x.py")
    git(Path(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "venv")
    wt, base, _new = workspaces.create(root, STORY)
    kube = LocalPodKube(tmp_path / "pod", bindir)
    outcome = make_executor(kube).run_headless(
        "=== CODE REQUEST === implement the feature",
        make_config(),
        workspace=Path(wt),
        project_root=root,
        commit_message=f"story {STORY}: coder output",
        base_ref=base,
    )
    assert outcome.outcome == "ok", outcome.reason
    assert (tmp_path / "pod" / "repo" / ".venv" / "x.py").exists()
    assert git(Path(wt), "show", "--name-only", "--format=", "HEAD").split() == ["feature.py"]
    tree = git(Path(root), "ls-tree", "-r", "--name-only", f"fubala/{STORY}").split()
    assert ".venv/x.py" in tree


@needs_setsid
def test_resume_exec_reuses_the_first_config_dir_and_passes_resume(tmp_path):
    root, wt = story_worktree(tmp_path)
    capture = tmp_path / "capture.txt"
    bindir = install_fake_claude(
        tmp_path, "runtests", env={"FAKE_CLAUDE_CAPTURE": str(capture)}
    )
    kube = LocalPodKube(tmp_path / "pod", bindir)
    ex = make_executor(kube)
    first = run(ex, root, wt, make_config())
    assert first.outcome == "run_tests", first.reason
    assert first.session_id == "sess-fake-1" and first.config_dir
    second = ex.run_headless(
        "=== TEST RESULT ===",
        make_config(),
        None,
        workspace=wt,
        project_root=root,
        commit_message=f"story {STORY}: coder output",
        resume=(first.session_id, first.config_dir),
    )
    assert second.outcome == "ok", second.reason
    execs = [s for a, s in kube.execs if kind_of(a) == "headless"]
    assert len(execs) == 2
    cfg = f"CLAUDE_CONFIG_DIR {len(first.config_dir.encode())}\n{first.config_dir}".encode()
    assert cfg in execs[0] and cfg in execs[1]
    assert b"--resume" not in execs[0]
    assert b"--resume" in execs[1] and b"sess-fake-1" in execs[1]
    assert b"BASH_MAX_TIMEOUT_MS 6\n120000" in execs[1]
    assert "--resume\nsess-fake-1" in capture.read_text()


# ---- timeout, cancel, failures ------------------------------------------------------


def test_exec_timeout_kills_copies_the_transcript_then_deletes(tmp_path):
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))

    def hang(argv, stdin, on_output):
        raise TimeoutError(f"exec timed out; stdin {stdin!r}")

    kube.hooks["headless"] = hang
    ex = make_executor(kube)
    outcome = run(ex, root, wt, make_config(artifacts_dir=str(tmp_path / "a")))
    assert outcome.outcome == "fix" and outcome.timed_out
    tail = kube.order[kube.order.index("headless") :]
    assert tail.index("kill") < tail.index("transcript") < tail.index("delete")
    assert ex.pod_name is None


def test_in_pod_timeout_rc_124_is_the_timeout_outcome(tmp_path):
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))
    kube.hooks["headless"] = lambda argv, stdin, on_output: (124, "", "")
    ex = make_executor(kube)
    outcome = run(ex, root, wt, make_config())
    assert outcome.outcome == "fix" and outcome.timed_out
    assert ex.pod_name is not None  # the pod itself is healthy


def test_cancel_kills_copies_the_transcript_then_deletes(tmp_path):
    root, wt = story_worktree(tmp_path)
    start = git(wt, "rev-parse", "HEAD").strip()
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))
    entered, killed = threading.Event(), threading.Event()
    session = Path(pods.CLAUDE_DIR) / "1" / "projects" / "p" / "s.jsonl"

    def block(argv, stdin, on_output):
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text(f'{{"type": "user", "text": "{SECRET_KEY}"}}\n')
        entered.set()
        killed.wait(10)
        return 143, "", ""

    def kill(argv, stdin, on_output):
        killed.set()
        return 0, "", ""

    kube.hooks.update(headless=block, kill=kill)
    ex = make_executor(kube)
    errors: list[Exception] = []

    def target():
        try:
            run(ex, root, wt, make_config(artifacts_dir=str(tmp_path / "a")))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    assert entered.wait(10)
    ex.close()
    t.join(10)
    tail = kube.order[kube.order.index("headless") :]
    assert tail[1:5] == ["kill", "transcript", "reap", "delete"], tail
    assert len(errors) == 1 and isinstance(errors[0], pods.PodRunLost)
    kept = list((tmp_path / "a").rglob("*.jsonl"))
    assert len(kept) == 1 and SECRET_KEY not in kept[0].read_text()
    assert git(wt, "rev-parse", "HEAD").strip() == start
    assert "git" not in tail and "pull" not in tail


def test_failure_before_exec_is_unavailable_after_start_is_lost(tmp_path):
    root, wt = story_worktree(tmp_path)
    bindir = install_fake_claude(tmp_path, "ok")
    failing = LocalPodKube(tmp_path / "pod1", bindir, create_error=RuntimeError("403"))
    lines: list[str] = []
    with pytest.raises(pods.PodUnavailable):
        run(make_executor(failing, lines), root, wt, make_config())
    assert len([x for x in lines if "unavailable" in x]) == 1

    kube = LocalPodKube(tmp_path / "pod2", bindir)

    def broken(argv, stdin, on_output):
        raise RuntimeError(f"websocket closed; stdin was {stdin!r}")

    kube.hooks["headless"] = broken
    start = git(wt, "rev-parse", "HEAD").strip()
    with pytest.raises(pods.PodRunLost) as info:
        run(make_executor(kube), root, wt, make_config())
    assert SECRET_KEY not in str(info.value) and "[REDACTED" in str(info.value)
    assert git(wt, "rev-parse", "HEAD").strip() == start
    assert git(wt, "status", "--porcelain") == ""


def test_pod_deadline_counts_headless_once_per_round():
    assert pods.pod_deadline(SETTINGS, "pod") == 2400 * 3 + 600 * 3
    assert pods.pod_deadline(SETTINGS, "verify") == 2400 + 600 * 3


def test_pod_env_is_claude_only():
    env = hx.pod_child_env(make_config(), "/work/.claude/3")
    assert env["CLAUDE_CONFIG_DIR"] == "/work/.claude/3"
    assert env["ANTHROPIC_AUTH_TOKEN"] == SECRET_KEY
    assert not {"PATH", "HOME", "TMPDIR"} & env.keys()
    assert {k: v for k, v in hx._child_env(make_config()).items() if k in env} == {
        k: v for k, v in env.items() if k != "CLAUDE_CONFIG_DIR"
    }


# ---- runner wiring ----------------------------------------------------------------


def _pod_client(tmp_path, monkeypatch, gateway, mode, kube_factory):
    pods.set_kube_factory(kube_factory)
    return _headless_client(
        tmp_path, monkeypatch, gateway, "ok", run_executor=mode, worker_image="20261103-1"
    )


@needs_setsid
def test_runner_runs_the_cli_in_the_pod(tmp_path, monkeypatch, gateway):
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")

    def no_local(**kw):
        raise AssertionError("the round must run in the pod")

    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)
    monkeypatch.setattr(hx, "run_code_stage", no_local)
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "In pod")
        final = wait_for_status(client, sid, "human_review")
        assert not final.get("error"), final
        assert "headless" in kube.order
        assert SECRET_KEY not in repr(kube.created)
        wt = Path(
            next(e for e in _events(client, sid, "note") if e["data"].get("worktree"))[
                "data"
            ]["worktree"]
        )
        assert "feature.py" in git(wt, "ls-files")
        assert _events(client, sid, "headless_stream")
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


@pytest.mark.parametrize("graph", [False, True])
def test_runner_pod_round_carries_the_graph_only_when_the_setting_is_on(
    tmp_path, monkeypatch, gateway, graph
):
    """Off: no --mcp-config and no graph-build wrapper in the coder exec argv.
    On (positive control): both."""
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")
    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)
    # the review's impact report runs locally: no real code-review-graph binary
    monkeypatch.setattr(code_graph, "build", lambda wt, out: None)
    try:
        model = _seed_provider(client)
        proj = client.post(
            "/api/v1/projects",
            json={
                "name": "demo", "root": _init_repo(tmp_path / "repo-dir"),
                "code_graph_enabled": graph,
            },
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "In pod", "project_id": proj["id"],
                "execution": "headless", "model": model,
            },
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and "headless" not in kube.order:
            time.sleep(0.1)
        assert "headless" in kube.order
        frames = [s for a, s in kube.execs if kind_of(a) == "headless"]
        _env, argv = parse_frame(frames[0])
        assert "claude" in " ".join(argv)
        assert ("--mcp-config" in argv) is graph
        assert (argv[:2] == ["sh", "-c"] and "CRG_DATA_DIR" in argv[2]) is graph
    finally:
        client.__exit__(None, None, None)


def _requeue_events(client, sid):
    return [
        e
        for e in _events(client, sid, "status")
        if e["data"].get("pod_lost_requeue")
    ]


def _requeue_notes(client, sid):
    notes = client.get(f"/api/v1/stories/{sid}").json()["notes"]
    return [n for n in notes if "worker pod lost mid-run" in n["body"]]


def test_runner_exec_lost_requeues_once_then_fails_infrastructure(
    tmp_path, monkeypatch, gateway
):
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")
    calls: list[int] = []

    def broken(argv, stdin, on_output):
        calls.append(1)
        raise RuntimeError(f"stream reset {stdin!r}")

    kube.hooks["headless"] = broken

    local_calls: list[dict] = []
    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)
    monkeypatch.setattr(hx, "run_code_stage", lambda **kw: local_calls.append(kw))
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Lost")
        final = wait_for_status(client, sid, "failed")
        assert final["error"].startswith("infrastructure: worker pod lost mid-run: ")
        assert SECRET_KEY not in final["error"]
        assert len(calls) == 2
        assert local_calls == []
        assert len(_requeue_events(client, sid)) == 1
        assert len(_requeue_notes(client, sid)) == 1
        _no_key_anywhere(client, sid)
    finally:
        client.__exit__(None, None, None)


@needs_setsid
def test_runner_exec_lost_once_requeues_and_the_rerun_succeeds(
    tmp_path, monkeypatch, gateway
):
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")

    def broken_once(argv, stdin, on_output):
        del kube.hooks["headless"]
        raise RuntimeError("stream reset")

    kube.hooks["headless"] = broken_once
    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Lost once")
        final = wait_for_status(client, sid, "human_review")
        assert not final.get("error"), final
        events = _requeue_events(client, sid)
        assert len(events) == 1 and events[0]["data"]["to"] == "queued"
        notes = _requeue_notes(client, sid)
        assert len(notes) == 1
        assert re.search(r"worker pod lost mid-run: .*; requeued 1/1", notes[0]["body"])
    finally:
        client.__exit__(None, None, None)


def test_runner_cancel_during_a_pod_run_is_never_requeued(tmp_path, monkeypatch, gateway):
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")
    entered, release = threading.Event(), threading.Event()

    def block(argv, stdin, on_output):
        entered.set()
        release.wait(30)
        return 143, "", ""

    kube.hooks["headless"] = block
    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Cancel")
        assert entered.wait(60)
        resp = client.post(f"/api/v1/stories/{sid}/cancel", json={"by": "t"})
        assert resp.status_code < 300, resp.text
        release.set()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            story = client.get(f"/api/v1/stories/{sid}").json()
            assert story["status"] == "failed", story
            assert story["error"].startswith("cancelled by"), story
            time.sleep(0.1)
        assert _requeue_events(client, sid) == []
        assert _requeue_notes(client, sid) == []
    finally:
        release.set()
        client.__exit__(None, None, None)


def test_pod_lost_requeue_count_survives_a_restart(tmp_path, monkeypatch, gateway):
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")
    calls: list[int] = []

    def broken(argv, stdin, on_output):
        calls.append(1)
        raise RuntimeError("stream reset")

    kube.hooks["headless"] = broken
    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)
    proj = client.post(
        "/api/v1/projects",
        json={"name": "demo", "root": _init_repo(tmp_path / "repo-dir")},
    ).json()
    story = client.post(
        "/api/v1/stories",
        json={
            "title": "Restart",
            "project_id": proj["id"],
            "execution": "headless",
            "model": _seed_provider(client),
        },
    ).json()
    sid = story["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    wait_for_status(client, sid, "human_review")
    client.__exit__(None, None, None)

    db = tmp_path / "headless-ok.db"
    write_sql(
        db,
        "INSERT INTO story_events (story_id, kind, data, created_at)"
        " VALUES (:sid, 'status', :data, :created_at)",
        sid=sid,
        data=json.dumps({"to": "queued", "pod_lost_requeue": True, "attempt": 1}),
        created_at=datetime(2026, 11, 3),
    )

    from fastapi.testclient import TestClient

    from app.main import create_app

    fresh = TestClient(create_app(gateway=gateway))
    fresh.__enter__()
    try:
        fresh.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        final = wait_for_status(fresh, sid, "failed")
        assert final["error"].startswith("infrastructure: worker pod lost mid-run: ")
        assert len(calls) == 1
    finally:
        fresh.__exit__(None, None, None)


def test_runner_create_failure_waits_and_never_runs_locally(
    tmp_path, monkeypatch, gateway, caplog
):
    caplog.set_level(logging.WARNING)
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0", create_error=RuntimeError("403"))
    client = _pod_client(tmp_path, monkeypatch, gateway, "pod", lambda: kube)

    def no_local(*a, **k):
        raise AssertionError("the coder ran locally")

    monkeypatch.setattr(hx, "run_code_stage", no_local)
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Local")
        def waiting():
            final = client.get(f"/api/v1/stories/{sid}").json()
            return final if "waiting for a worker pod: " in json.dumps(final["events"]) else None

        final = wait_for_condition(waiting, "the worker pod wait note")
        notes = json.dumps(final["events"])
        assert "403" in notes and final["status"] in ("queued", "executing"), final
        assert "headless" not in kube.order and not kube.created
        warnings = [r for r in caplog.records if "worker pod fallback (create)" in r.getMessage()]
        assert len(warnings) == 1
    finally:
        client.__exit__(None, None, None)


def test_runner_verify_mode_keeps_headless_local(tmp_path, monkeypatch, gateway):
    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-ok-0")
    client = _pod_client(tmp_path, monkeypatch, gateway, "verify", lambda: kube)
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Verify")
        final = wait_for_status(client, sid, "human_review")
        assert not final.get("error"), final
        rounds = [e for e in _events(client, sid, "round") if e["data"].get("executor")]
        assert rounds and rounds[0]["data"]["outcome"] == "ok"
        assert "headless" not in kube.order  # the pod (lazy) serves verify only
    finally:
        client.__exit__(None, None, None)


# ---- end-of-run reaping ---------------------------------------------------------------


@pytest.fixture
def reports():
    got: list[tuple[str, str, list]] = []
    procs.set_reporter(lambda sid, reason, entries: got.append((sid, reason, entries)))
    yield got
    procs.set_reporter(None)


@needs_setsid
def test_headless_round_reaps_before_the_commit_and_reports_redacted(tmp_path, reports):
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))
    kube.hooks["reap"] = lambda argv, stdin, on_output: (
        0,
        f"77\t30\tsleep\tcurl {SECRET_KEY}\n",
        "",
    )
    ex = make_executor(kube)
    outcome = run(ex, root, wt, make_config(artifacts_dir=str(tmp_path / "a")))
    assert outcome.outcome == "ok", outcome.reason
    tail = kube.order[kube.order.index("headless") :]
    assert tail.index("transcript") < tail.index("reap") < tail.index("git")
    assert len(reports) == 1 and reports[0][:2] == (STORY, "round_end")
    entry = reports[0][2][0]
    assert entry["pid"] == 77 and entry["age_s"] == 30
    assert SECRET_KEY not in repr(reports)


def test_headless_timeout_reports_the_timeout_reason(tmp_path, reports):
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))
    kube.hooks["headless"] = lambda argv, stdin, on_output: (124, "", "")
    kube.hooks["reap"] = lambda argv, stdin, on_output: (0, "5\t1\tsleep\tsleep\n", "")
    outcome = run(make_executor(kube), root, wt, make_config())
    assert outcome.timed_out
    assert [r[1] for r in reports] == ["timeout"]


@needs_setsid
@pytest.mark.parametrize("failure", ["raises", "rc", "garbage"])
def test_a_failing_reap_does_not_change_the_round(tmp_path, reports, failure):
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))

    def reap(argv, stdin, on_output):
        if failure == "raises":
            raise RuntimeError("stream reset")
        return (1, "", "") if failure == "rc" else (0, "not\ta\tproc\tline\n\x00", "")

    kube.hooks["reap"] = reap
    outcome = run(make_executor(kube), root, wt, make_config())
    assert outcome.outcome == "ok", outcome.reason
    assert reports == []
    assert git(wt, "log", "-1", "--format=%s").strip() == f"story {STORY}: coder output"



@needs_setsid
def test_runner_pod_headless_fail_block_is_a_deliberate_fail(tmp_path, monkeypatch, gateway):
    from test_failfast import assert_deliberate

    kube = LocalPodKube(tmp_path / "pod", tmp_path / "bin-failblock-0")
    pods.set_kube_factory(lambda: kube)
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "failblock",
        run_executor="pod", worker_image="20261103-1",
    )
    try:
        sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Pod fail")
        wait_for_status(client, sid, "failed")
        assert "headless" in kube.order
        assert_deliberate(client, sid, tokens=240, phase="coder")
    finally:
        client.__exit__(None, None, None)


# ---- conflict round in the pod ------------------------------------------------------


def _conflicting_take_in(tmp_path):
    root, wt = story_worktree(tmp_path)
    (wt / "a.txt").write_text("story\n")
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "story side")
    (Path(root) / "a.txt").write_text("main\n")
    git(Path(root), "add", "-A")
    git(Path(root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main side")
    main_sha = git(Path(root), "rev-parse", "HEAD").strip()
    with pytest.raises(subprocess.CalledProcessError):
        git(wt, "merge", "--no-ff", "--no-commit", main_sha)
    assert workspaces.merge_head_sha(wt) == main_sha
    return root, wt, main_sha


def test_conflict_round_runs_in_the_pod_and_lands_a_two_parent_commit(tmp_path):
    root, wt, main_sha = _conflicting_take_in(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "capture"))
    pod_repo = tmp_path / "pod" / "repo"

    def resolve(argv, stdin, on_output):
        kube.hooks.pop("headless")
        assert (pod_repo / ".git" / "MERGE_HEAD").exists()
        assert "<<<<<<<" in (pod_repo / "a.txt").read_text()
        (pod_repo / "a.txt").write_text("resolved\n")
        git(pod_repo, "add", "a.txt")
        return kube.exec("p", argv, stdin, on_output, 60)

    kube.hooks["headless"] = resolve
    ex = make_executor(kube)
    ex.run_headless(
        "=== CODE REQUEST === resolve",
        make_config(),
        None,
        workspace=wt,
        project_root=root,
        commit_message=f"story {STORY}: coder output",
        merge_head=main_sha,
    )
    assert workspaces.merge_head_sha(wt) is None
    assert (wt / "a.txt").read_text() == "resolved\n"
    assert git(wt, "rev-list", "--parents", "-n1", "HEAD").split()[1:] == [
        git(wt, "rev-parse", "HEAD^1").strip(),
        main_sha,
    ]


def test_conflict_round_with_other_conflicts_in_the_pod_is_lost(tmp_path):
    root, wt, main_sha = _conflicting_take_in(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "capture"))
    ex = make_executor(kube)
    # the local merge reports a different conflict set than the pod will
    (wt / "other.txt").write_text("x\n")
    real = workspaces._conflicted_paths
    workspaces._conflicted_paths = lambda w: ["other.txt"]
    try:
        with pytest.raises(pods.PodRunLost, match="differ"):
            ex.run_headless(
                "p",
                make_config(),
                None,
                workspace=wt,
                project_root=root,
                commit_message="m",
                merge_head=main_sha,
            )
    finally:
        workspaces._conflicted_paths = real


@needs_setsid
def test_runner_conflict_round_runs_in_the_pod_with_fallback_cap_zero(
    tmp_path, monkeypatch, gateway
):
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "conflict_resolve"))
    seen: list[tuple[bool, str]] = []

    pods.set_kube_factory(lambda: kube)
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "conflict_resolve",
        run_executor="pod", worker_image="20261103-1", worker_fallback_parallel=0,
    )
    real_exec = kube.exec

    def exec_watch(name, argv, stdin_bytes, on_output, timeout):
        if kind_of(argv) == "headless":
            seen.append(((tmp_path / "pod" / "repo" / ".git" / "MERGE_HEAD").exists(), "h"))
        return real_exec(name, argv, stdin_bytes, on_output, timeout)

    kube.exec = exec_watch
    try:
        sid, repo = _headless_conflict_story(client, tmp_path)
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "conflicts" not in (final.get("error") or "")
        assert any(merging for merging, _ in seen), seen
        assert not [n for n in _requeue_notes(client, sid) if "fallback cap" in n["body"]]
        assert not [
            e for e in _events(client, sid, "note")
            if "fallback cap" in json.dumps(e["data"])
        ]
        wt = Path(
            next(e for e in _events(client, sid, "note") if e["data"].get("worktree"))[
                "data"
            ]["worktree"]
        )
        assert workspaces.merge_head_sha(wt) is None
        main_sha = git(Path(repo), "rev-parse", "HEAD").strip()
        merges = git(wt, "rev-list", "--merges", "--parents", "HEAD").splitlines()
        assert any(main_sha in line.split()[1:] for line in merges), merges
    finally:
        client.__exit__(None, None, None)


def test_requeue_with_a_pending_merge_aborts_it_and_redoes_the_take_in(
    tmp_path, monkeypatch, gateway
):
    client = _headless_client(tmp_path, monkeypatch, gateway, "conflict_resolve")
    try:
        sid, repo = _headless_conflict_story(client, tmp_path)
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        wt = Path(
            next(e for e in _events(client, sid, "note") if e["data"].get("worktree"))[
                "data"
            ]["worktree"]
        )
        takeins = lambda: [  # noqa: E731
            e for e in _events(client, sid, "note")
            if e["data"].get("phase") == "merge-with-main" and "conflicts" in e["data"]
        ]
        before = len(takeins())
        # main moves again, the story is left in a half-done take-in
        (Path(repo) / "feature.py").write_text("VALUE = 'main2'\n")
        git(Path(repo), "add", "-A")
        git(Path(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main2")
        main_sha = git(Path(repo), "rev-parse", "HEAD").strip()
        with pytest.raises(subprocess.CalledProcessError):
            git(wt, "merge", "--no-ff", "--no-commit", main_sha)
        assert workspaces.merge_head_sha(wt) == main_sha
        head = git(wt, "rev-parse", "HEAD")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and len(takeins()) <= before:
            assert client.get(f"/api/v1/stories/{sid}").json()["status"] != "failed"
            time.sleep(0.1)
        assert len(takeins()) > before, "the take-in was not redone"
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "conflict markers" not in (final.get("error") or "")
        assert workspaces.merge_head_sha(wt) is None
        # no commit with markers: the half merge was never committed as is
        assert "<<<<<<<" not in git(wt, "log", "-p", f"{head.strip()}..HEAD")
    finally:
        client.__exit__(None, None, None)


@needs_setsid
@pytest.mark.parametrize("main_file", ["feature.py", "other.py"], ids=["conflicting", "clean"])
def test_full_quota_waits_before_any_merge_with_main(tmp_path, monkeypatch, gateway, main_file):
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "conflict_resolve"))
    used = {"pods": "0"}
    reads: list[str] = []

    def read_resource_quota(name):
        reads.append(name)
        return {"hard": {"pods": "18"}, "used": dict(used)}

    kube.read_resource_quota = read_resource_quota
    monkeypatch.setattr(runner, "FALLBACK_WAIT_SECONDS", 0)
    pods.set_kube_factory(lambda: kube)
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "conflict_resolve",
        run_executor="pod", worker_image="20261103-1",
    )
    try:
        model = _seed_provider(client)
        repo = Path(_init_repo(tmp_path / "repo-dir"))
        proj = client.post("/api/v1/projects", json={"name": "demo", "root": str(repo)}).json()
        sid = client.post(
            "/api/v1/stories",
            json={
                "title": "Conflicting",
                "project_id": proj["id"],
                "execution": "headless",
                "model": model,
            },
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        wait_for_status(client, sid, "human_review")
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        wait_for_status(client, sid, "human_review")

        (repo / main_file).write_text("VALUE = 'main'\n")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "main moves")
        wt = _story_wt(client, sid)

        def branch_state():
            base_ref = client.get(f"/api/v1/stories/{sid}").json()["base_ref"]
            assert base_ref
            return git(repo, "rev-parse", f"fubala/{sid}").strip(), base_ref

        def conflict_notes():
            return [
                e for e in _events(client, sid, "note")
                if e["data"].get("phase") == "merge-with-main" and "conflicts" in e["data"]
            ]

        before = branch_state()
        takeins: list[str] = []
        real_take_in = workspaces.take_in_main

        def spy(project_root, story_id):
            takeins.append(story_id)
            return real_take_in(project_root, story_id)

        monkeypatch.setattr(workspaces, "take_in_main", spy)
        if main_file == "other.py":
            # the fake coder rewrites the same feature.py: give the rerun a change
            def rework(argv, stdin, on_output):
                kube.hooks.pop("headless")
                (tmp_path / "pod" / "repo" / "rework.py").write_text("x = 1\n")
                return kube.exec("p", argv, stdin, on_output, 60)

            kube.hooks["headless"] = rework
        used["pods"] = "18"
        created, read = len(kube.created), len(reads)
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and len(reads) < read + 3:
            time.sleep(0.05)
        assert len(reads) >= read + 3, "the story was not picked up again"

        assert takeins == []
        assert conflict_notes() == []
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "queued"
        assert len(kube.created) == created
        waits = [
            e for e in _events(client, sid)
            if "waiting: namespace quota full" in e["raw"]
        ]
        assert len(waits) == 1, waits
        assert branch_state() == before
        assert workspaces.merge_head_sha(wt) is None

        used["pods"] = "0"
        final = wait_for_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert not final.get("error"), final
        assert takeins
        main_sha = git(repo, "rev-parse", "HEAD").strip()
        git(wt, "merge-base", "--is-ancestor", main_sha, "HEAD")
    finally:
        client.__exit__(None, None, None)


# ---- the pod's work reaches the story branch ----------------------------------------


def _fail_status(kube, *, always: bool = False) -> None:
    """`git status --porcelain` in the pod answers rc 0 and nothing: once (the
    first one after the CLI exec), or every time."""
    real, left = kube.exec, [1]

    def exec_(name, argv, stdin, on_output, timeout):
        if (
            argv[0] == "git"
            and argv[-2:] == ["status", "--porcelain"]
            and "headless" in kube.order
            and (always or left[0])
        ):
            left[0] = 0
            return 0, "", ""
        return real(name, argv, stdin, on_output, timeout)

    kube.exec = exec_


def _shell_env(shell: str, *, edit: str = "", run_tests: bool = False) -> dict[str, str]:
    env = {"FAKE_CLAUDE_SHELL": shell, "FAKE_CLAUDE_EDIT": edit}
    if run_tests:
        env["FAKE_CLAUDE_RUN_TESTS"] = "1"
    return env


def _shell_story(
    tmp_path,
    monkeypatch,
    gateway,
    shell: str,
    *,
    edit: str = "",
    verify: str = "",
    fault: str = "",
    hooks: dict | None = None,
):
    """Run one pod story whose coder runs `shell`; `{repo}` in `verify` is the
    project root. Returns (client, kube, sid, final story, review gateway)."""
    bindir = install_fake_claude(
        tmp_path, "shell", env=_shell_env(shell, edit=edit, run_tests=bool(verify))
    )
    kube = LocalPodKube(tmp_path / "pod", bindir)
    kube.hooks.update(hooks or {})
    if fault:
        _fail_status(kube, always=fault == "always")
    pods.set_kube_factory(lambda: kube)
    review = PromptRecordingGateway()
    client = _headless_client(
        tmp_path, monkeypatch, gateway, "shell", app_gateway=review,
        run_executor="pod", worker_image="20261103-1",
    )  # fmt: skip
    if verify:
        repo = str(tmp_path / "repo-dir" / "repo")
        client.patch("/api/v1/settings", json={"verify_command": verify.replace("{repo}", repo)})
    sid = _run_headless_story(client, tmp_path, _seed_provider(client), "Work")
    final = wait_for_status(client, sid, ("human_review", "failed"))
    return client, kube, sid, final, review


def _story_wt(client, sid) -> Path:
    event = next(e for e in _events(client, sid, "note") if e["data"].get("worktree"))
    return Path(event["data"]["worktree"])


def _note_bodies(client, sid, prefix: str) -> list[str]:
    notes = client.get(f"/api/v1/stories/{sid}").json()["notes"]
    return [n["body"] for n in notes if n["body"].startswith(prefix)]


def _data_events(client, sid, key: str) -> list[dict]:
    return [e["data"] for e in _events(client, sid, "note") if e["data"].get(key)]


SIDE_NOTE = "Input for the reviewer: side work, not on the branch"
TWO_FILES = "echo 'V = 1' > feature.py && echo 'T = 1' > test_feature.py"
# the target branch moves while the in-round suite runs; the suite then checks
# that it sees both files
MOVE_TARGET = (
    "[ -f {repo}/moved.txt ] || { echo m > {repo}/moved.txt && git -C {repo} add moved.txt "
    "&& git -C {repo} -c user.name=t -c user.email=t@t commit -qm moved; }; "
    "test -f feature.py && test -f test_feature.py"
)


@needs_setsid
@pytest.mark.parametrize("fault", ["", "once"])
def test_replay_round_with_verify_request_and_moved_target(
    tmp_path, monkeypatch, gateway, fault
):
    client, kube, sid, final, _review = _shell_story(
        tmp_path, monkeypatch, gateway, TWO_FILES, verify=MOVE_TARGET, fault=fault
    )
    try:
        assert final["status"] == "human_review", final.get("error")
        assert not final.get("error"), final
        # the in-round verify saw both files
        assert kube.run_codes[0] == 0, kube.run_codes
        wt = _story_wt(client, sid)
        files = git(wt, "ls-files").split()
        assert {"feature.py", "test_feature.py", "moved.txt"} <= set(files), files
        in_round = next(i for i, k in enumerate(kube.order) if k == "run")
        assert in_round < len(kube.order) - 1 - kube.order[::-1].index("headless")
        assert kube.order.count("headless") == 2
        assert kube.order.count("pull") == (3 if fault else 2)
        assert not _note_bodies(client, sid, SIDE_NOTE)
    finally:
        client.__exit__(None, None, None)


@needs_setsid
def test_persistent_mismatch_fails_infrastructure_with_the_diff(
    tmp_path, monkeypatch, gateway
):
    client, kube, sid, final, review = _shell_story(
        tmp_path, monkeypatch, gateway, TWO_FILES, verify="true", fault="always"
    )
    try:
        assert final["status"] == "failed"
        assert final["error"].startswith("infrastructure: coder work did not reach")
        assert not _requeue_events(client, sid)
        assert "run" not in kube.order[kube.order.index("headless") :]
        assert not [p for p in review.prompts if "CODE REVIEW REQUEST" in p]
        (lost,) = [
            e for e in _data_events(client, sid, "kind") if e["kind"] == "coder_work_lost"
        ]
        assert lost["files"] == ["feature.py", "test_feature.py"]
        patch = Path(lost["patch_path"]).read_text()
        assert "+V = 1" in patch and "+T = 1" in patch
        (body,) = _note_bodies(client, sid, "Coder work did not reach")
        assert lost["patch_path"] in body and "+V = 1" in body
        assert len(body.encode()) <= 8192
    finally:
        client.__exit__(None, None, None)


GIT_ID = "git -c user.name=t -c user.email=t@t"


@needs_setsid
@pytest.mark.parametrize(
    "side",
    [
        # forgotten stash, with an untracked file
        f"echo 'S = 1' >> README.md && echo u > side.txt && {GIT_ID} stash -qu",
        "git worktree add -q ../base HEAD && echo 'S = 1' >> ../base/README.md "
        "&& echo u > ../base/side.txt",
        "git worktree add -q ../base HEAD && echo 'S = 1' >> ../base/README.md "
        f"&& echo u > ../base/side.txt && git -C ../base add -A && {GIT_ID} -C ../base "
        "commit -qm side",
    ],
    ids=["stash", "worktree-uncommitted", "worktree-committed"],
)
def test_side_work_is_reported_and_never_landed(tmp_path, monkeypatch, gateway, side):
    client, _kube, sid, final, review = _shell_story(
        tmp_path, monkeypatch, gateway, f"{side} && echo 'V = 1' > feature.py", verify="true"
    )
    try:
        assert final["status"] == "human_review", final.get("error")
        (body,) = _note_bodies(client, sid, SIDE_NOTE)
        assert "- README.md" in body and "- side.txt" in body
        (event,) = _data_events(client, sid, "coder_side_work")
        patch = Path(event["patch_path"]).read_text()
        assert "+S = 1" in patch and "+u" in patch
        wt = _story_wt(client, sid)
        assert not (wt / "side.txt").exists()
        assert "S = 1" not in (wt / "README.md").read_text()
        prompts = [p for p in review.prompts if "CODE REVIEW REQUEST" in p]
        assert prompts and all(body in p for p in prompts)
    finally:
        client.__exit__(None, None, None)


@needs_setsid
@pytest.mark.parametrize(
    "shell",
    [
        f"echo 'V = 1' > feature.py && {GIT_ID} stash -qu && git stash pop -q",
        # a clean worktree on an older commit, holding copies of the new tests
        "git worktree add -q ../base HEAD && echo 'T = 1' > test_feature.py "
        f"&& git add -A && {GIT_ID} commit -qm t && cp test_feature.py ../base/",
        # its file differs from main now and equals an older version in history
        "git worktree add -q ../base HEAD && echo 'V = 1' > feature.py && git add -A "
        f"&& {GIT_ID} commit -qm one && cp feature.py ../base/ && echo 'V = 2' > feature.py "
        f"&& {GIT_ID} commit -qam two",
    ],
    ids=["stash-pop", "old-worktree", "old-version"],
)
def test_no_side_note_without_side_work(tmp_path, shell):
    root, wt = story_worktree(tmp_path)
    bindir = install_fake_claude(tmp_path, "shell", env=_shell_env(shell))
    ex = make_executor(LocalPodKube(tmp_path / "pod", bindir))
    outcome = run(ex, root, wt, make_config())
    assert outcome.outcome == "ok", outcome.reason
    assert list(ex.side_work.values()) == [[]]


@needs_setsid
def test_failing_side_scan_does_not_change_the_round(tmp_path):
    root, wt = story_worktree(tmp_path)
    bindir = install_fake_claude(tmp_path, "shell", env=_shell_env("echo 'V = 1' > feature.py"))
    kube = LocalPodKube(tmp_path / "pod", bindir)
    real = kube.exec

    def exec_(name, argv, stdin, on_output, timeout):
        if argv[0] == "git" and "stash" in argv:
            raise RuntimeError("stream reset")
        return real(name, argv, stdin, on_output, timeout)

    kube.exec = exec_
    ex = make_executor(kube)
    outcome = run(ex, root, wt, make_config())
    assert outcome.outcome == "ok", outcome.reason
    assert ex.side_work == {} and (wt / "feature.py").exists()


@needs_setsid
@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut-once"])
def test_manifest_frame_is_retried_once_and_a_normal_round_pulls_once(tmp_path, cut):
    root, wt = story_worktree(tmp_path)
    bindir = install_fake_claude(tmp_path, "shell", env=_shell_env("echo 'V = 1' > feature.py"))
    kube = LocalPodKube(tmp_path / "pod", bindir)
    if cut:
        def once(argv, stdin, on_output):
            del kube.hooks["manifest"]
            return 0, "len 99\nabc", ""

        kube.hooks["manifest"] = once
    outcome = run(make_executor(kube), root, wt, make_config())
    assert outcome.outcome == "ok", outcome.reason
    assert kube.order.count("manifest") == (2 if cut else 1)
    assert kube.order.count("headless") == 1 and kube.order.count("pull") == 1


@needs_setsid
def test_manifest_cut_twice_is_a_lost_run(tmp_path):
    root, wt = story_worktree(tmp_path)
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "ok"))
    kube.hooks["manifest"] = lambda argv, stdin, on_output: (0, "", "")
    with pytest.raises(pods.PodRunLost, match="listing"):
        run(make_executor(kube), root, wt, make_config())


@needs_setsid
@pytest.mark.parametrize(
    ("shell", "edit", "reported"),
    [
        (":", "/work/repo/feature.py", True),
        (":", "", False),
        ("echo 'V = 1' > feature.py", "/work/repo/feature.py", False),
    ],
    ids=["edit-lost", "no-edit", "edit-landed"],
)
def test_round_without_a_change_is_reported(
    tmp_path, monkeypatch, gateway, shell, edit, reported
):
    client, _kube, sid, _final, _review = _shell_story(
        tmp_path, monkeypatch, gateway, shell, edit=edit
    )
    try:
        found = _data_events(client, sid, "coder_round_no_change")
        assert bool(found) is reported, found
        # one per empty round (the runner retries an empty one)
        assert all(f["files"] == [edit] for f in found)
        assert bool(_note_bodies(client, sid, "The coder edited files")) is reported
    finally:
        client.__exit__(None, None, None)


@needs_setsid
def test_round_without_a_change_is_reported_when_the_target_moved(
    tmp_path, monkeypatch, gateway
):
    """The first round lands; the retry round changes nothing while the target
    moves, so its coder_round_done head is the take-in's merge commit."""
    repo = str(tmp_path / "repo-dir" / "repo")
    move = (
        f"echo m > {repo}/moved.txt && git -C {repo} add moved.txt "
        f"&& {GIT_ID} -C {repo} commit -qm moved"
    )
    shell = f"if [ -f feature.py ]; then {move}; else echo 'V = 1' > feature.py; fi"
    client, _kube, sid, final, _review = _shell_story(
        tmp_path, monkeypatch, gateway, shell, edit="/work/repo/feature.py"
    )
    try:
        assert final["status"] == "human_review", final.get("error")
        assert not _data_events(client, sid, "coder_round_no_change")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not _data_events(
            client, sid, "coder_round_no_change"
        ):
            time.sleep(0.1)
        wait_for_status(client, sid, ("human_review", "failed"))
        assert _data_events(client, sid, "coder_round_no_change")
        wt = _story_wt(client, sid)
        heads = [
            e["head"]
            for e in _data_events(client, sid, "kind")
            if e["kind"] == "coder_round_done"
        ]
        assert any(
            len(git(wt, "rev-list", "--parents", "-n1", h).split()) == 3 for h in heads
        ), heads
    finally:
        client.__exit__(None, None, None)


# ---- a limit, refused markers and local work around a pod conflict round -------------


def _resolving_hook(kube, pod_repo):
    def resolve(argv, stdin, on_output):
        kube.hooks.pop("headless")
        (pod_repo / "a.txt").write_text("resolved\n")
        git(pod_repo, "add", "a.txt")
        return kube.exec("p", argv, stdin, on_output, 60)

    return resolve


@needs_setsid
def test_local_work_is_saved_before_the_pull_back(tmp_path):
    root, wt, main_sha = _conflicting_take_in(tmp_path)
    (wt / "README.md").write_text("local edit\n")
    (wt / "notes.txt").write_text("untracked\n")
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, "capture"))
    kube.hooks["headless"] = _resolving_hook(kube, tmp_path / "pod" / "repo")
    saved: list[str] = []
    ex = make_executor(kube)
    ex._on_pod_event = lambda kind, data: kind == "work_saved" and saved.append(data["ref"])
    ex.run_headless(
        "=== CODE REQUEST === resolve",
        make_config(),
        None,
        workspace=wt,
        project_root=root,
        commit_message="m",
        merge_head=main_sha,
    )
    (ref,) = saved
    assert git(wt, "show", f"{ref}:README.md") == "local edit\n"
    assert git(wt, "show", f"{ref}:notes.txt") == "untracked\n"
    assert main_sha in git(wt, "rev-list", "--parents", "-n1", "HEAD").split()[1:]


def _pod_conflict_run(tmp_path, monkeypatch, mode):
    """Run the coder of a story whose take-in conflicts, CLI in the pod."""
    settings = coder_settings(tmp_path)
    runner = make_runner(tmp_path, SlotGateway(), **settings)
    root = Path(settings["project_root"])
    with Session(runner.engine) as db:
        story = Story(
            title="s", status=StoryStatus.EXECUTING, model="zai-plan/glm-5.3", spec="do it"
        )
        db.add(story)
        db.commit()
        sid = story.id
    wt, base, _new = workspaces.create(str(root), sid)
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        story.base_ref = base
        db.add(story)
        db.commit()
    for cwd, text in ((wt, "story\n"), (root, "main\n")):
        (Path(cwd) / "a.txt").write_text(text)
        git(cwd, "add", "-A")
        git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "a")
    before = git(wt, "rev-list", "HEAD")
    kube = LocalPodKube(tmp_path / "pod", install_fake_claude(tmp_path, mode))
    runner._executors[sid] = pods.PodExecutor(
        sid,
        {**SETTINGS, "run_executor": "pod"},
        kube_factory=lambda: kube,
        mode="pod",
    )

    async def go() -> None:
        runner._running.add(sid)
        await runner._run_coder(sid)

    asyncio.run(go())
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        events = db.exec(select(StoryEvent.data).where(StoryEvent.story_id == sid)).all()
        notes = db.exec(select(StoryNote.body).where(StoryNote.story_id == sid)).all()
    return runner, story, Path(wt), before, "".join(events), list(notes)


@needs_setsid
def test_limit_in_a_pod_conflict_round_only_waits(tmp_path, monkeypatch):
    runner, story, wt, before, events, _notes = _pod_conflict_run(
        tmp_path, monkeypatch, "limit_conflict"
    )
    assert story.status == StoryStatus.QUEUED, story.error
    assert [h["provider_id"] for h in runner.provider_holds()] == ["zai-plan"]
    assert workspaces.merge_head_sha(wt) is None
    assert git(wt, "rev-list", "HEAD") == before
    assert "pod_lost_requeue" not in events


@needs_setsid
def test_markers_after_a_pod_conflict_round_are_named(tmp_path, monkeypatch):
    _runner, story, *_ = _pod_conflict_run(tmp_path, monkeypatch, "capture")
    assert story.status == StoryStatus.HUMAN_REVIEW, story.error
    assert "conflict markers in a.txt" in story.error
    assert "worker pod lost" not in story.error


@needs_setsid
def test_failed_save_at_the_pull_back_parks_and_keeps_the_pod_patch(tmp_path, monkeypatch):
    def fail(*_args):
        raise workspaces.WorkSaveFailed("uncommitted work could not be saved: disk full")

    monkeypatch.setattr(workspaces, "_save_uncommitted", fail)
    _runner, story, wt, _before, _events_, notes = _pod_conflict_run(
        tmp_path, monkeypatch, "conflict_resolve"
    )
    assert story.status == StoryStatus.HUMAN_REVIEW, story.error
    assert "uncommitted work could not be saved: disk full" in story.error
    assert any("refused commit/pull-back" in body for body in notes), notes
    assert workspaces.merge_in_progress(wt)


# ---- the prompt is in the pod before the CLI starts --------------------------


@needs_setsid
def test_a_late_frame_still_gives_the_cli_the_whole_prompt(tmp_path):
    capture = tmp_path / "argv.txt"
    bindir = install_fake_claude(tmp_path, "capture", env={"FAKE_CLAUDE_CAPTURE": str(capture)})
    kube = LocalPodKube(tmp_path / "pod", bindir)
    script = pods.HEADLESS_SCRIPT.replace("/work", str(kube.root))
    prompt = "the whole prompt\n"
    proc = subprocess.Popen(
        ["sh", "-c", script, "_", str(tmp_path), "1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=kube.env,
    )  # fmt: skip
    time.sleep(4)  # the late first bytes of a busy exec
    frame = pods.headless_frame(
        60, {"CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")}, ["claude", "-p", prompt]
    )
    _out, err = proc.communicate(frame, timeout=60)
    assert proc.returncode == 0, err
    assert capture.read_text() == f"-p\n{prompt}"


@needs_setsid
def test_a_spilled_prompt_file_is_gone_after_the_run(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text("#!/bin/sh\nwc -c\n")
    (bindir / "claude").chmod(0o755)
    kube = LocalPodKube(tmp_path / "pod", bindir)
    _root, wt = story_worktree(tmp_path)
    prompt = "x" * (pods.SPILL_BYTES + 1)

    rc, out, err = make_executor(kube).run_cli_session(["claude", "-p"], {}, prompt, 60.0, wt)

    assert rc == 0, err
    assert out.strip() == str(len(prompt))
    assert any(a[-1].endswith(".prompt") for a, _s in kube.execs)  # it was spilled
    assert not list((tmp_path / "pod").rglob("*.prompt"))
    for tree in (wt, tmp_path / "pod" / "repo"):
        assert git(tree, "status", "--porcelain") == ""


@needs_setsid
def test_a_code_round_prompt_of_300_kb_goes_through_a_file(tmp_path):
    capture = tmp_path / "capture.txt"
    bindir = install_fake_claude(tmp_path, "runtests", env={"FAKE_CLAUDE_CAPTURE": str(capture)})
    kube = LocalPodKube(tmp_path / "pod", bindir)
    root, wt = story_worktree(tmp_path)
    ex = make_executor(kube)
    first = run(ex, root, wt, make_config())
    assert first.outcome == "run_tests", first.reason
    prompt = "PROMPT-MARKER \u00e9\u4e2d\n" * 16_000
    assert len(prompt.encode()) >= 300_000
    second = ex.run_headless(
        prompt,
        make_config(),
        None,
        workspace=wt,
        project_root=root,
        commit_message="m",
        resume=(first.session_id, first.config_dir),
    )
    assert second.outcome == "ok", second.reason
    assert Path(f"{capture}.prompt").read_bytes() == prompt.encode()
    frames = [parse_frame(s)[1] for a, s in kube.execs if kind_of(a) == "headless"]
    assert len(frames) == 2
    assert not any("PROMPT-MARKER" in e or "=== CODE REQUEST" in e for f in frames for e in f)
    cli = frames[1][frames[1].index(hx.CLAUDE_BIN) :]
    assert cli == hx.child_argv(make_config(), first.session_id)
    assert not list((tmp_path / "pod").rglob("*.prompt"))


# ---- giving a pod back during a long test-slot wait ----------------------------------


class FreshKube(LocalPodKube):
    """A deleted pod takes its clone with it."""

    def delete_pod(self, name):
        super().delete_pod(name)
        shutil.rmtree(self.root / "repo")


def _waiting_pod(tmp_path, monkeypatch, wait_s=0.01):
    """A story with committed work and a synced `pod` mode pod."""
    root, wt = story_worktree(tmp_path)
    (wt / "work.txt").write_text("committed work\n")
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "work")
    r = make_runner(tmp_path, SlotGateway(), test_slots=1, project_root=root)
    with Session(r.engine) as db:
        db.add(Story(id=STORY, title="s", status=StoryStatus.EXECUTING, model="echo/dev"))
        db.commit()
    kube = FreshKube(tmp_path / "pod", tmp_path / "bin")
    ex = make_executor(kube)
    ex.sync_workspace(wt)
    r._executors[STORY] = ex
    monkeypatch.setattr(runner, "POD_RETURN_WAIT_S", wait_s)
    return r, root, wt, kube, ex


def _kept_notes(r) -> list[str]:
    with Session(r.engine) as db:
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id == STORY)).all()
    data = [json.loads(e.data) for e in events]
    return [d["message"] for d in data if d.get("kind") == "pod_note"]


async def _until(condition) -> None:
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0.01)


async def _queued_for_tests(r, verify=None) -> asyncio.Task:
    """STORY waits in `_test_slot` behind another holder."""
    r._test_pool.resize(1)
    await r._test_pool.acquire("other")

    async def take():
        async with r._test_slot(STORY):
            if verify is not None:
                verify()

    task = asyncio.create_task(take())
    await _until(lambda: STORY in r._test_pool.waiting())
    return task


def _pod_git(kube, *args):
    git(kube.root / "repo", "-c", "user.name=t", "-c", "user.email=t@t", *args)


def _uncommitted_in_pod(kube, wt):
    (kube.root / "repo" / "new.txt").write_text("only in the pod\n")


def _stash_in_pod(kube, wt):
    (kube.root / "repo" / "work.txt").write_text("stashed\n")
    _pod_git(kube, "stash")


def _worktree_in_pod(kube, wt):
    _pod_git(kube, "worktree", "add", "-q", "--detach", str(kube.root / "side"))


def _uncommitted_local(kube, wt):
    (wt / "new.txt").write_text("not committed\n")


def _head_off_the_branch(kube, wt):
    git(wt, "checkout", "-q", "--detach")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "x")


def _failing_check(kube, wt):
    def fail(*_args):
        raise TimeoutError("exec exceeded")

    kube.hooks["tree"] = fail


@needs_setsid
@pytest.mark.parametrize(
    "spoil",
    [
        _uncommitted_in_pod,
        _stash_in_pod,
        _worktree_in_pod,
        _uncommitted_local,
        _head_off_the_branch,
        _failing_check,
    ],
)
def test_a_pod_with_work_at_risk_is_never_given_back(tmp_path, monkeypatch, spoil):
    r, _root, wt, kube, ex = _waiting_pod(tmp_path, monkeypatch)
    spoil(kube, wt)
    pod = ex.pod_name

    async def scenario():
        task = await _queued_for_tests(r)
        await _until(lambda: _kept_notes(r))
        r._test_pool.release("other")
        await task

    asyncio.run(scenario())
    assert kube.deleted == [] and ex.pod_name == pod
    assert len(_kept_notes(r)) == 1


@needs_setsid
def test_a_returned_pod_is_replaced_and_continues_with_the_same_tree(tmp_path, monkeypatch):
    r, root, wt, kube, ex = _waiting_pod(tmp_path, monkeypatch)
    events: list = []
    ex._on_pod_event = lambda kind, data: events.append((kind, data))
    first, tree = ex.pod_name, ex._tree_of(pods.REPO_DIR)
    results = []

    async def scenario():
        task = await _queued_for_tests(
            r,
            lambda: results.append(
                runner._run_verify_command(
                    wt, "true", 60.0, root, STORY, ex, allow_local=False
                )
            ),
        )
        await _until(lambda: ex.pod_name is None)
        assert kube.deleted == [first]
        r._test_pool.release("other")
        await task

    asyncio.run(scenario())
    assert [d["reason"] for k, d in events if k == "pod_deleted"] == ["returned_in_wait"]
    assert results[0][0] == 0 and len(kube.created) == 2 and ex.pod_name != first
    assert ex._tree_of(pods.REPO_DIR) == tree
    assert r._test_pool.holders() == []


@needs_setsid
def test_a_short_wait_keeps_the_pod(tmp_path, monkeypatch):
    r, _root, _wt, kube, ex = _waiting_pod(tmp_path, monkeypatch, wait_s=1800.0)
    pod = ex.pod_name

    async def scenario():
        task = await _queued_for_tests(r)
        r._test_pool.release("other")
        await asyncio.wait_for(task, 10)

    asyncio.run(scenario())
    assert kube.deleted == [] and ex.pod_name == pod and _kept_notes(r) == []


@needs_setsid
def test_a_slot_granted_during_the_check_waits_for_it_and_keeps_the_pod(
    tmp_path, monkeypatch
):
    r, _root, _wt, kube, ex = _waiting_pod(tmp_path, monkeypatch)
    checking, go_on = threading.Event(), threading.Event()
    order: list[str] = []

    def slow_tree(argv, stdin, on_output):
        checking.set()
        go_on.wait(30)
        order.append("check ended")
        del kube.hooks["tree"]
        return kube.exec("pod", argv, stdin, on_output, 60)

    kube.hooks["tree"] = slow_tree

    async def scenario():
        task = await _queued_for_tests(r, lambda: order.append("verify"))
        await _until(checking.is_set)
        r._test_pool.release("other")
        await asyncio.sleep(0.05)
        assert order == []
        go_on.set()
        await task

    asyncio.run(scenario())
    assert order == ["check ended", "verify"]
    assert kube.deleted == [] and ex.pod_name is not None


@needs_setsid
@pytest.mark.parametrize("wait_s", [1800.0, 0.01], ids=["sleeping", "checking"])
def test_a_cancelled_wait_leaks_no_slot_and_no_timer(tmp_path, monkeypatch, wait_s):
    r, _root, _wt, kube, _ex = _waiting_pod(tmp_path, monkeypatch, wait_s=wait_s)
    checking, go_on = threading.Event(), threading.Event()

    def slow_tree(argv, stdin, on_output):
        checking.set()
        go_on.wait(30)
        return 0, "", ""

    kube.hooks["tree"] = slow_tree

    async def scenario():
        task = await _queued_for_tests(r)
        if wait_s < 1:
            await _until(checking.is_set)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        go_on.set()
        await _until(lambda: asyncio.all_tasks() == {asyncio.current_task()})
        assert r._test_pool.holders() == ["other"] and r._test_pool.waiting() == []

    asyncio.run(scenario())
    assert kube.deleted == []
