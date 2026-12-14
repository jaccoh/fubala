"""Graceful drain on SIGTERM: StoryRunner.stop() finishes rounds that hold a
slot (up to FUBALA_DRAIN_SECONDS), notes the stories still in flight, then
tears down. Rounds are real tasks holding real pool slots; every wait is an
asyncio.Event or one awaited stop() timed by monotonic deltas."""

from __future__ import annotations

import asyncio
import json
import time

from conftest import FakeGateway
from sqlmodel import Session, select
from test_slots import add_story, make_runner

from app.models import Story, StoryEvent, StoryStatus


def notes(runner, story_id: str) -> list[dict]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(
                StoryEvent.story_id == story_id, StoryEvent.kind == "note"
            )
        ).all()
    return [d for d in (json.loads(r.data) for r in rows) if d.get("kind") == "interrupted"]


def status_of(runner, story_id: str) -> str:
    with Session(runner.engine) as db:
        return db.get(Story, story_id).status


def start_round(runner, story_id: str, body) -> asyncio.Task:
    """Register `body(story_id)` the way the scheduler registers a pipeline."""
    runner._running.add(story_id)
    task = asyncio.get_running_loop().create_task(body(story_id))
    runner._tasks[story_id] = task
    return task


def test_round_released_during_drain_records_and_is_noted(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "5")

    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = add_story(runner, "s", StoryStatus.IN_PROGRESS)
        gate = asyncio.Event()
        held = asyncio.Event()
        output: list[str] = []

        async def body(story_id):
            await runner._model_pool.acquire(story_id)
            held.set()
            await gate.wait()
            output.append("round output")
            runner._model_pool.release(story_id)
            # the next round parks: the pool is paused
            await runner._model_pool.acquire(story_id)

        task = start_round(runner, sid, body)
        await held.wait()
        stopper = asyncio.create_task(runner.stop())
        while not runner._draining:
            await asyncio.sleep(0)
        assert not stopper.done()
        gate.set()
        await asyncio.wait_for(stopper, 10)
        assert output == ["round output"]
        assert task.cancelled()
        assert status_of(runner, sid) == StoryStatus.IN_PROGRESS
        found = notes(runner, sid)
        assert len(found) == 1
        assert found[0]["stage"] == StoryStatus.IN_PROGRESS
        assert found[0]["boot_id"] == runner._boot_id

    asyncio.run(scenario())


def test_round_that_never_finishes_is_cancelled_within_bound(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "5")

    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = add_story(runner, "s", StoryStatus.IN_PROGRESS)
        held = asyncio.Event()

        async def body(story_id):
            await runner._model_pool.acquire(story_id)
            held.set()
            await asyncio.Event().wait()

        task = start_round(runner, sid, body)
        await held.wait()
        t0 = time.monotonic()
        await runner.stop()
        assert time.monotonic() - t0 < 10
        assert task.cancelled()
        assert len(notes(runner, sid)) == 1

    asyncio.run(scenario())


def test_tick_while_draining_does_no_pickup_or_sweeps(tmp_path, monkeypatch):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = add_story(runner, "queued", StoryStatus.QUEUED)
        calls: list[str] = []

        async def landing():
            calls.append("land")

        async def reconcile():
            calls.append("reconcile")

        async def heartbeat():
            calls.append("heartbeat")

        monkeypatch.setattr(runner, "_poll_landing", landing)
        monkeypatch.setattr(runner, "_reconcile_failed", reconcile)
        monkeypatch.setattr(runner, "_pod_heartbeat", heartbeat)
        await runner.drain(1)
        await runner._tick(2)
        assert calls == ["heartbeat"]
        assert runner._tasks == {}
        assert runner._running == set()
        assert status_of(runner, sid) == StoryStatus.QUEUED

    asyncio.run(scenario())


def test_paused_pool_grants_nothing_until_resumed():
    from app.runner import SlotPool

    async def scenario():
        pool = SlotPool("t", 2)
        await pool.acquire("holder")
        pool.paused = True
        waiter = asyncio.create_task(pool.acquire("late"))
        await asyncio.sleep(0)
        assert pool.holders() == ["holder"]
        pool.release("holder")
        await asyncio.sleep(0)
        assert pool.holders() == []
        assert not waiter.done()
        pool.paused = False
        pool.resize(3)
        await asyncio.wait_for(waiter, 5)
        assert pool.holders() == ["late"]

    asyncio.run(scenario())


def test_zero_drain_cancels_at_once_with_no_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")

    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = add_story(runner, "s", StoryStatus.IN_PROGRESS)
        held = asyncio.Event()

        async def body(story_id):
            await runner._model_pool.acquire(story_id)
            held.set()
            await asyncio.Event().wait()

        task = start_round(runner, sid, body)
        await held.wait()
        await asyncio.wait_for(runner.stop(), 4)
        assert task.cancelled()
        assert not runner._draining
        assert not runner._model_pool.paused
        assert notes(runner, sid) == []

    asyncio.run(scenario())


def test_tasks_resisting_cancellation_do_not_stack_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "1")

    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        ids = [add_story(runner, f"s{i}", StoryStatus.IN_PROGRESS) for i in range(3)]
        runner._model_pool.resize(3)
        started = [asyncio.Event() for _ in ids]
        release = asyncio.Event()

        def body_for(i):
            async def body(story_id):
                await runner._model_pool.acquire(story_id)
                started[i].set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()  # blocks again after the first cancel

            return body

        tasks = [start_round(runner, sid, body_for(i)) for i, sid in enumerate(ids)]
        for ev in started:
            await ev.wait()
        t0 = time.monotonic()
        await runner.stop()
        elapsed = time.monotonic() - t0
        assert elapsed < 6, elapsed
        for sid in ids:
            assert len(notes(runner, sid)) == 1
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
