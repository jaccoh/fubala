"""Memory sweeps run on their own thread, one at a time, from one table."""

from __future__ import annotations

import asyncio
import logging
import math
import threading

import pytest

from app import memory_capture, memory_index, memory_repeats, memory_sources
from app import runner as runner_module
from app.runner import StoryRunner

SWEEPS = (
    "memory",
    "memory_sources",
    "memory_landings",
    "memory_capture",
    "memory_repeats",
)
# sweep name -> the module function it ends up in
TARGETS = {
    "memory": (memory_index, "index_batch"),
    "memory_sources": (memory_sources, "sweep"),
    "memory_landings": (memory_capture, "accept_landings"),
    "memory_capture": (memory_capture, "sweep"),
    "memory_repeats": (memory_repeats, "sweep"),
}


@pytest.fixture
def runner(memory_pg, client):
    """A runner of its own; the app's is stopped so it records no calls."""
    client.portal.call(client.app.state.story_runner.stop)
    own = StoryRunner(
        client.app.state.engine,
        client.app.state.gateway,
        registry=client.app.state.registry,
    )
    yield own
    asyncio.run(own.stop())


def _record(monkeypatch, calls, name, then=lambda: 0):
    module, attr = TARGETS[name]

    def fake(*_args, **_kwargs):
        calls.append(name)
        return then()

    monkeypatch.setattr(module, attr, fake)


async def _release(runner, release):
    """Let the blocked sweeps end while their loop is still there: a future
    left open would hold `stop()` in its drain."""
    release.set()
    await asyncio.gather(*(fut for fut, _ in runner._sweeps_inflight.values()))


def test_blocked_memory_sweeps_do_not_block_landing(runner, monkeypatch):
    release = threading.Event()
    calls: list[str] = []
    landed: list[bool] = []
    for name in ("memory", "memory_sources"):
        _record(monkeypatch, calls, name, lambda: release.wait(30) and 0)
    for cap in ("MEMORY_SWEEP_CAP", "REVIEW_SWEEP_CAP", "LAND_SWEEP_CAP"):
        monkeypatch.setattr(runner_module, cap, 0.5)
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)

    async def scenario() -> None:
        try:
            await runner._tick(model_slots=1)
            monkeypatch.setattr(
                runner, "_poll_landing_sync", lambda: landed.append(release.is_set())
            )
            await runner._poll_landing()
            assert landed == [False]
        finally:
            await _release(runner, release)

    asyncio.run(scenario())


def test_a_stuck_sweep_holds_back_the_rest_until_it_ends(runner, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    release = threading.Event()
    calls: list[str] = []
    _record(monkeypatch, calls, "memory", lambda: release.wait(30) and 0)
    for name in SWEEPS[1:]:
        _record(monkeypatch, calls, name)
    monkeypatch.setattr(runner_module, "MEMORY_SWEEP_CAP", 0.2)

    def logged(part: str) -> list[str]:
        messages = (r.getMessage() for r in caplog.records)
        return [m for m in messages if m.startswith("memory") and part in m]

    async def scenario() -> None:
        try:
            await runner._tick(model_slots=1)
            assert calls == ["memory"]
            assert len(logged("sweep exceeded")) == 1
            assert len(logged("sweep still running")) == 1
            await runner._tick(model_slots=1)
            assert calls == ["memory"]
            assert len(logged("sweep exceeded")) == 1
        finally:
            await _release(runner, release)
        await runner._tick(model_slots=1)
        assert calls == list(SWEEPS)

    asyncio.run(scenario())


def test_a_failing_sweep_does_not_stop_the_next(runner, monkeypatch):
    calls: list[str] = []

    def boom():
        raise ValueError("boom")

    for name in SWEEPS:
        _record(monkeypatch, calls, name, boom)
    monkeypatch.setattr(memory_sources, "pending", lambda: False)

    async def scenario() -> None:
        await runner._tick(model_slots=1)
        assert calls == list(SWEEPS)
        calls.clear()
        await runner._tick(model_slots=1)
        assert calls == ["memory", "memory_landings"]

    asyncio.run(scenario())


def test_sources_use_git_only_when_due_by_time(runner, monkeypatch):
    seen: list[bool] = []
    changed = threading.Event()
    monkeypatch.setattr(memory_sources, "sweep", lambda _engine, git: seen.append(git))
    monkeypatch.setattr(memory_sources, "pending", changed.is_set)
    runner._memory_due.update(dict.fromkeys(SWEEPS, math.inf), memory_sources=0.0)

    async def scenario() -> None:
        await runner._memory_sweeps()
        next_full = runner._memory_due["memory_sources"]
        await runner._memory_sweeps()  # neither due nor pending
        changed.set()
        await runner._memory_sweeps()
        assert runner._memory_due["memory_sources"] == next_full

    asyncio.run(scenario())
    assert seen == [True, False]
