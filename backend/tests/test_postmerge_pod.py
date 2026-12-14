"""Post-merge check 9: the run goes through a worker pod when run_executor is verify|pod."""
# ruff: noqa: F811

import asyncio
import threading

import pytest
from test_pod_executor import FakeKube
from test_postmerge_run import (  # noqa: F401
    add_story,
    drain,
    env,
    rows,
    set_command,
    state,
)

from app import pods
from app.pods import PodUnavailable
from app.settings_store import save_settings


@pytest.fixture(autouse=True)
def pod_env(monkeypatch):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setattr(pods, "preflight", lambda image: None)
    pods._WARNED.clear()
    pods._FALLBACK_HELD.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()
    pods._FALLBACK_HELD.clear()


def _use(engine, kube, mode="verify", **extra):
    save_settings(engine, {"run_executor": mode, "worker_image": "t1", **extra})
    pods.set_kube_factory(lambda: kube)


def _command_only(kube, engine, pid, result=None, error=None):
    """Only the post-merge command exec gets `result`/`error`; the workspace
    sync execs (same fake) succeed."""
    set_command(engine, pid, "echo PMCMD")
    kube.exec_result = (0, "ok\n", "")
    base = kube.exec

    def exec_(name, argv, stdin_bytes, on_output, timeout):
        if "PMCMD" not in " ".join(argv):
            return base(name, argv, stdin_bytes, on_output, timeout)
        if error:
            raise error
        kube.execs.append((argv, stdin_bytes))
        return result

    kube.exec = exec_


def _run(runner):
    async def go():
        runner._start_post_merge_runs()
        await drain(runner)

    asyncio.run(go())


def test_in_process_never_builds_executor(env, monkeypatch):
    runner, engine, root, pid = env
    add_story(engine, pid)
    save_settings(engine, {"run_executor": "in_process"})
    calls = []
    monkeypatch.setattr(pods, "build_executor", lambda *a, **k: calls.append(a))
    _run(runner)
    assert calls == []
    assert rows(engine)[0].status == "green"


@pytest.mark.parametrize("rc,status,after", [(0, "green", None), (3, "red", "red")])
def test_pod_run_records_result(env, rc, status, after):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    kube = FakeKube(node="dev1")
    _command_only(kube, engine, pid, result=(rc, "out\n", ""))
    _use(engine, kube)
    _run(runner)
    (row,) = rows(engine)
    assert (row.status, row.exit_code) == (status, rc)
    assert state(engine, sid) == after
    (body,) = kube.created
    assert f"postmerge-{pid}" in body["metadata"]["labels"].values()
    assert kube.execs
    assert len(kube.deleted) == 1


def test_pod_closed_on_exec_error(env):
    runner, engine, root, pid = env
    add_story(engine, pid)
    kube = FakeKube(node="dev1")
    _command_only(kube, engine, pid, error=RuntimeError("boom"))
    _use(engine, kube)
    _run(runner)
    assert len(kube.deleted) >= 1


def test_pod_closed_on_timeout(env):
    runner, engine, root, pid = env
    add_story(engine, pid)
    kube = FakeKube(node="dev1")
    _command_only(kube, engine, pid, result=(124, "timeout\n", ""))
    _use(engine, kube, verify_timeout=1)
    _run(runner)
    assert len(kube.deleted) == 1
    assert rows(engine)[0].status == "red"


def test_pod_unavailable_runs_in_process(env):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    kube = FakeKube(create_error=PodUnavailable("no pods"))
    _use(engine, kube)
    _run(runner)
    assert not kube.execs
    assert rows(engine)[0].status == "green"
    assert state(engine, sid) is None


def test_cap_zero_skips_and_retries(env):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    kube = FakeKube(node="stor01")
    _use(engine, kube, worker_fallback_parallel=0)
    _run(runner)
    assert rows(engine) == []
    assert state(engine, sid) == "pending"
    assert runner._postmerge_retry_at[pid] > 0
    assert len(kube.deleted) == 1
    # past the retry gap a new run starts
    runner._postmerge_retry_at[pid] = 0.0
    kube.node = "dev1"
    _run(runner)
    assert rows(engine)[0].status == "green"


def test_drain_deletes_pod(env):
    runner, engine, root, pid = env
    add_story(engine, pid)
    kube = FakeKube(node="dev1")
    entered, release = threading.Event(), threading.Event()
    orig = kube.exec

    def blocking_exec(*a, **k):
        entered.set()
        release.wait(10)
        return orig(*a, **k)

    kube.exec = blocking_exec
    _use(engine, kube)

    async def go():
        runner._start_post_merge_runs()
        assert await asyncio.to_thread(entered.wait, 10), "post-merge exec never entered"
        await runner.drain(0.1)
        assert kube.deleted
        release.set()
        await drain(runner)

    asyncio.run(go())
