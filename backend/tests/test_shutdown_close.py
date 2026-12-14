"""Shutdown closes worker pods off the event loop under one deadline: a hung
kube delete never holds StoryRunner.stop() past FUBALA_DRAIN_SECONDS + 5 s."""

from __future__ import annotations

import asyncio
import logging
import threading
import time

import pytest
from conftest import FakeGateway
from test_slots import make_runner

from app import pods

SETTINGS = {"run_executor": "verify", "worker_image": "20261102-1"}


class HangingKube:
    namespace = "fubala"

    def __init__(self, release: threading.Event):
        self.release = release
        self.deleted: list[str] = []
        self._lock = threading.Lock()

    def create_pod(self, body):
        pass

    def read_pod(self, name):
        return {"phase": "Running", "node": "dev1"}

    def delete_pod(self, name):
        with self._lock:
            self.deleted.append(name)
        self.release.wait(10)

    def list_pods(self, label_selector):
        return []

    def exec(self, name, argv, stdin_bytes, on_output, timeout):
        return (0, "", "")


@pytest.fixture(autouse=True)
def pod_env(monkeypatch):
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()


@pytest.fixture
def release():
    ev = threading.Event()
    yield ev
    ev.set()  # no close thread outlives the test


def live_executors(kube, n: int) -> list[pods.PodExecutor]:
    out = []
    for i in range(n):
        ex = pods.PodExecutor(
            f"story{i}", dict(SETTINGS), kube_factory=lambda: kube, sleep=lambda s: None
        )
        ex.prepare()
        assert ex.pod_name
        out.append(ex)
    return out


def test_stop_returns_within_drain_bound_with_hanging_deletes(
    tmp_path, monkeypatch, caplog, release
):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "1")
    kube = HangingKube(release)
    runner = make_runner(tmp_path, FakeGateway([]))
    exs = live_executors(kube, 3)
    names = [ex.pod_name for ex in exs]
    for ex in exs:  # both live and runner-owned: closed once only
        runner._executors[ex.story_id] = ex

    async def scenario():
        ticks = 0
        stopped = False

        async def ticker():
            nonlocal ticks
            while not stopped:
                await asyncio.sleep(0.05)
                ticks += 1

        tick_task = asyncio.create_task(ticker())
        started = time.monotonic()
        await runner.stop()
        elapsed = time.monotonic() - started
        stopped = True
        await tick_task
        return elapsed, ticks

    with caplog.at_level(logging.WARNING, logger="app.pods"):
        elapsed, ticks = asyncio.run(scenario())
    assert elapsed < 1 + 5
    assert ticks >= 2  # the loop kept running while the deletes hung
    assert sorted(kube.deleted) == sorted(names)
    assert runner._executors == {}
    warnings = [r.getMessage() for r in caplog.records if "boot sweep" in r.getMessage()]
    assert len(warnings) == 1
    assert all(name in warnings[0] for name in names)


def test_loop_stays_responsive_during_stop(tmp_path, monkeypatch, release):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "1")
    kube = HangingKube(release)
    runner = make_runner(tmp_path, FakeGateway([]))
    live_executors(kube, 3)

    async def scenario():
        order: list[str] = []

        async def nap():
            await asyncio.sleep(0.05)
            order.append("sleep")

        async def stop():
            await runner.stop()
            order.append("stop")

        await asyncio.gather(stop(), nap())
        return order

    assert asyncio.run(scenario()) == ["sleep", "stop"]


class FakeExecutor:
    def __init__(self, name: str, *, boom: bool = False):
        self.pod_name = name
        self.story_id = f"story-{name}"
        self.boom = boom
        self.closed = 0

    def close(self):
        self.closed += 1
        if self.boom:
            raise RuntimeError("apiserver said no")


def test_close_executors_bounded_survives_a_raising_close(caplog):
    good1, bad, good2 = FakeExecutor("a"), FakeExecutor("b", boom=True), FakeExecutor("c")
    with caplog.at_level(logging.WARNING, logger="app.pods"):
        left = pods.close_executors_bounded([good1, bad, good2, good1], 2.0)
    assert left == ["b"]
    assert (good1.closed, bad.closed, good2.closed) == (1, 1, 1)
    assert any("boot sweep" in r.getMessage() and "b" in r.getMessage() for r in caplog.records)


def test_close_executors_bounded_names_story_without_pod():
    ex = FakeExecutor("x", boom=True)
    ex.pod_name = None
    assert pods.close_executors_bounded([ex], 1.0) == ["story-x"]
