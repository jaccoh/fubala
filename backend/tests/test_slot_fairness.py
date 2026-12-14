"""Fair-share grants of SlotPool, pinned case by case.

Pure pool tests: no runner, no DB. Each test fills the pool with holders,
queues waiters with explicit project ids, weights and caps, frees one slot by
releasing the filler holder "x" (project None) and asserts which waiter was
granted. Every wait is event-based (`Signal.until`).

Mutation note: replacing the held/weight comparison in `SlotPool._grant`
(`lhs`, `rhs`) with a constant (`lhs = rhs = 0`) makes
`test_base_single_waiter_project_beats_deep_queue` fail, because the tie-break
then picks the oldest waiter, which belongs to project A.
"""

from __future__ import annotations

import asyncio

from app.runner import SlotPool

WAIT = 30.0  # guard only: every wait below returns on an event


class Signal:
    def __init__(self) -> None:
        self.event = asyncio.Event()

    def poke(self) -> None:
        self.event.set()

    async def until(self, cond, timeout: float = WAIT) -> None:
        async def wait() -> None:
            while True:
                self.event.clear()
                if cond():
                    return
                await self.event.wait()

        await asyncio.wait_for(wait(), timeout)


async def _queue(pool: SlotPool, sig: Signal, sid: str, granted: list[str], **kw) -> asyncio.Task:
    async def take() -> None:
        await pool.acquire(sid, **kw)
        granted.append(sid)
        sig.poke()

    task = asyncio.create_task(take())
    await sig.until(lambda: sid in pool.waiting() or sid in granted)
    return task


async def _fill(pool: SlotPool, holders: list[tuple[str, dict]]) -> None:
    for sid, kw in holders:
        await pool.acquire(sid, **kw)


async def _finish(sig: Signal, tasks: list[asyncio.Task]) -> None:
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def test_base_single_waiter_project_beats_deep_queue():
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await _fill(pool, [("a1", {"project_id": "A"}), ("x", {})])
        granted: list[str] = []
        tasks = [await _queue(pool, sig, f"a{n}", granted, project_id="A") for n in range(2, 12)]
        tasks.append(await _queue(pool, sig, "b1", granted, project_id="B"))
        pool.release("x")
        await sig.until(lambda: len(granted) == 1)
        await _finish(sig, tasks)
        return granted

    assert asyncio.run(scenario()) == ["b1"]


def test_lower_held_project_first_equal_weight():
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 5, sig.poke)
        await _fill(
            pool,
            [(f"a{n}", {"project_id": "A"}) for n in range(3)]
            + [("b0", {"project_id": "B"}), ("x", {})],
        )
        granted: list[str] = []
        tasks = [
            await _queue(pool, sig, "a-new", granted, project_id="A"),
            await _queue(pool, sig, "b-new", granted, project_id="B"),
        ]
        pool.release("x")
        await sig.until(lambda: len(granted) == 1)
        await _finish(sig, tasks)
        return granted

    assert asyncio.run(scenario()) == ["b-new"]


def _ratio_tie(older: str) -> list[str]:
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 4, sig.poke)
        await _fill(
            pool,
            [(f"a{n}", {"project_id": "A", "weight": 2}) for n in range(2)]
            + [("b0", {"project_id": "B", "weight": 1}), ("x", {})],
        )
        granted: list[str] = []
        order = [("a-new", "A", 2), ("b-new", "B", 1)]
        if older == "B":
            order.reverse()
        tasks = [
            await _queue(pool, sig, sid, granted, project_id=pid, weight=w) for sid, pid, w in order
        ]
        pool.release("x")
        await sig.until(lambda: len(granted) == 1)
        await _finish(sig, tasks)
        return granted

    return asyncio.run(scenario())


def test_decision_ab_ratio_tie_older_waiter_a():
    assert _ratio_tie("A") == ["a-new"]


def test_decision_ab_ratio_tie_older_waiter_b():
    assert _ratio_tie("B") == ["b-new"]


def test_decision_c_capped_urgent_waits():
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await _fill(pool, [("a1", {"project_id": "A", "max_slots": 1}), ("x", {})])
        granted: list[str] = []
        tasks = [
            await _queue(pool, sig, "a-urgent", granted, project_id="A", max_slots=1, urgent=True),
            await _queue(pool, sig, "b1", granted, project_id="B"),
        ]
        pool.release("x")
        await sig.until(lambda: len(granted) == 1)
        waiting = pool.waiting()
        await _finish(sig, tasks)
        return granted, waiting

    assert asyncio.run(scenario()) == (["b1"], ["a-urgent"])


def test_urgent_below_cap_beats_normal():
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await _fill(pool, [("a1", {"project_id": "A", "max_slots": 2}), ("x", {})])
        granted: list[str] = []
        tasks = [
            await _queue(pool, sig, "b1", granted, project_id="B"),
            await _queue(pool, sig, "a-urgent", granted, project_id="A", max_slots=2, urgent=True),
        ]
        pool.release("x")
        await sig.until(lambda: len(granted) == 1)
        await _finish(sig, tasks)
        return granted

    assert asyncio.run(scenario()) == ["a-urgent"]


def test_decision_d_stories_without_slot_count_zero():
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 1, sig.poke)
        await _fill(pool, [("x", {})])
        granted: list[str] = []
        tasks = [await _queue(pool, sig, "c1", granted, project_id="C")]
        tasks.append(await _queue(pool, sig, "d1", granted, project_id="D"))
        tasks.append(await _queue(pool, sig, "c2", granted, project_id="C"))
        tasks.append(await _queue(pool, sig, "c3", granted, project_id="C"))
        assert "C" not in [pid for _, pid in pool._holders]
        pool.release("x")
        await sig.until(lambda: len(granted) == 1)
        await _finish(sig, tasks)
        return granted

    assert asyncio.run(scenario()) == ["c1"]


def test_concurrency_two_projects_single_waiter_gets_next_slot():
    async def scenario():
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await _fill(pool, [("a1", {"project_id": "A"}), ("a2", {"project_id": "A"})])
        granted: list[str] = []
        names = [f"a{n}" for n in range(3, 13)]
        tasks = [await _queue(pool, sig, sid, granted, project_id="A") for sid in names]
        tasks.append(await _queue(pool, sig, "b1", granted, project_id="B"))
        pool.release("a1")
        await sig.until(lambda: len(granted) == 1)
        first, waiting = list(granted), pool.waiting()
        await _finish(sig, tasks)
        return first, waiting, names

    first, waiting, names = asyncio.run(scenario())
    assert first == ["b1"]
    assert waiting == names
