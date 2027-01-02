"""Concurrency as slots, not stories.

Two pools: model_slots caps LLM calls that are generating, test_slots caps
verify runs. Any number of stories is in flight; a story holds a model slot
only while a model call runs. Every test here drives the real call sites
(spec writer, coder round, headless run, verify, reviewers) with fake
providers, and every wait is event-based: a pool change, a fake call entering
or leaving, or a bus event pokes the waiter, which re-checks its condition.
No sleep-plus-deadline polling.
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC
from headless_helpers import cli_prompts, install_fake_claude, on_path
from sqlmodel import Session, select
from test_execution import init_repo, phase_of

from app import headless as headless_exec
from app import pods, review_evidence
from app import runner as runner_mod
from app.config import Settings
from app.db import init_db, make_engine
from app.events import bus
from app.models import Project, Story, StoryEvent, StoryStatus
from app.providers import Delta, GatewayError, Usage
from app.registry import ProviderRegistry
from app.runner import SlotPool, StoryRunner
from app.settings_store import save_settings

SPEC = "=== SPEC REQUEST ==="
AI_REVIEW = "=== AI REVIEW REQUEST ==="
CODE_REVIEW = "=== CODE REVIEW REQUEST ==="
WAIT = 30.0  # guard only: every wait below returns on an event


class Signal:
    """One wake-up flag for `until`: anything that may change a condition
    pokes it (from another thread through the loop)."""

    def __init__(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self.event = asyncio.Event()
        self.loop = loop

    def poke(self) -> None:
        self.event.set()

    def poke_threadsafe(self) -> None:
        assert self.loop is not None
        self.loop.call_soon_threadsafe(self.event.set)

    async def until(self, cond, timeout: float = WAIT) -> None:
        async def wait() -> None:
            while True:
                self.event.clear()
                if cond():
                    return
                await self.event.wait()

        await asyncio.wait_for(wait(), timeout)


def watch(runner: StoryRunner, sig: Signal) -> None:
    """Poke `sig` on every grant, queue and release of both pools."""
    for pool in (runner._model_pool, runner._test_pool):
        inner = pool.on_change

        def hook(inner=inner) -> None:
            if inner is not None:
                inner()
            sig.poke()

        pool.on_change = hook


class SlotGateway:
    """Fake provider: counts overlapping calls (the peak counter), blocks the
    phases in `block` until `release` is set, raises a 429 for prompts that
    name a title in `fail_429`."""

    def __init__(self, block: tuple[str, ...] = ()) -> None:
        self.block = block
        self.release = asyncio.Event()
        # reviewer phases (AI review, code review) block here when set
        self.review_gate: asyncio.Event | None = None
        self.gates: dict[str, asyncio.Event] = {}
        self.fail_429: set[str] = set()
        self.active = 0
        self.peak = 0
        self.entered: list[tuple[str | None, str]] = []
        self.sig: Signal | None = None

    def _poke(self) -> None:
        if self.sig is not None:
            self.sig.poke()

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None, **kw):
        phase = phase_of(messages)
        text = "\n".join(m["content"] for m in messages if isinstance(m.get("content"), str))
        title = next((t for t in self.gates if t in text), "")
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.entered.append((phase, title or text[:80]))
        self._poke()
        try:
            if title:
                await self.gates[title].wait()
            elif phase in self.block:
                await self.release.wait()
            elif phase in (AI_REVIEW, CODE_REVIEW) and self.review_gate is not None:
                await self.review_gate.wait()
            if any(t in text for t in self.fail_429):
                raise GatewayError("429 Too Many Requests: rate limit exceeded")
            if phase == SPEC:
                yield Delta(text=MINIMAL_SPEC)
            else:
                yield Delta(text="looks right\n\nVERDICT: APPROVED")
            yield Usage(prompt_tokens=1, completion_tokens=1)
        finally:
            self.active -= 1
            self._poke()

    def calls(self, phase: str) -> int:
        return sum(1 for p, _ in self.entered if p == phase)


def make_runner(tmp_path: Path, gateway, **settings) -> StoryRunner:
    """A runner whose scheduler loop is NOT started: the tests drive the
    pipeline entry points themselves."""
    engine = make_engine(Settings(database_path=str(tmp_path / "slots.db")))
    init_db(engine)
    registry = ProviderRegistry(engine)
    registry.seed_if_empty()
    if settings:
        save_settings(engine, settings)
    return StoryRunner(engine, gateway, registry=registry)


def add_story(runner: StoryRunner, title: str, status: str, **fields) -> str:
    with Session(runner.engine) as db:
        story = Story(title=title, status=status, model="echo/dev", **fields)
        db.add(story)
        db.commit()
        return story.id


def status_of(runner: StoryRunner, story_id: str) -> str:
    with Session(runner.engine) as db:
        return db.get(Story, story_id).status


def coder_settings(tmp_path: Path, **extra) -> dict:
    return {
        "project_root": init_repo(tmp_path),
        "write_tools_enabled": True,
        "verify_command": "",
        **extra,
    }


def launch_coders(runner: StoryRunner, story_ids: list[str]) -> None:
    """The real pickup path for executing stories (_tick's launch)."""
    with Session(runner.engine) as db:
        for sid in story_ids:
            runner._launch(runner_mod.story_payload(db.get(Story, sid)), True)


async def drain(runner: StoryRunner) -> None:
    tasks = list(runner._tasks.values())
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), WAIT)


# ---- the pool ---------------------------------------------------------------


def test_grants_follow_the_order_of_acquire_calls():
    async def scenario() -> list[str]:
        sig = Signal()
        pool = SlotPool("model", 1, sig.poke)
        await pool.acquire("a")
        granted: list[str] = []

        async def take(sid: str) -> None:
            await pool.acquire(sid)
            granted.append(sid)
            sig.poke()

        tasks = []
        for sid in ("d", "b", "c"):
            tasks.append(asyncio.create_task(take(sid)))
            # this request is queued before the next one asks
            await sig.until(lambda sid=sid: sid in pool.waiting())
        assert pool.waiting() == ["d", "b", "c"]
        # a request that asks now queues behind all three, even though it
        # would be "first" by name
        late = asyncio.create_task(take("0-late"))
        await sig.until(lambda: "0-late" in pool.waiting())
        for n, holder in enumerate(("a", "d", "b", "c"), 1):
            pool.release(holder)
            await sig.until(lambda n=n: len(granted) == n)
            assert len(pool.holders()) == 1
        await asyncio.gather(*tasks, late)
        return granted

    assert asyncio.run(scenario()) == ["d", "b", "c", "0-late"]


def test_try_acquire_only_takes_a_free_slot_nobody_waits_for():
    async def scenario() -> None:
        pool = SlotPool("model", 1)
        assert pool.try_acquire("batch")
        assert not pool.try_acquire("other")
        waiter = asyncio.create_task(pool.acquire("story"))
        await asyncio.sleep(0)
        pool.release("batch")
        await asyncio.wait_for(waiter, WAIT)
        assert pool.holders() == ["story"] and not pool.try_acquire("batch")
        pool.release("story")
        pool.paused = True
        assert not pool.try_acquire("batch")

    asyncio.run(scenario())


def test_try_acquire_gives_no_slot_while_a_capped_story_waits():
    async def scenario() -> None:
        pool = SlotPool("model", 2)
        await pool.acquire("a", project_id="p", max_slots=1)
        waiter = asyncio.create_task(pool.acquire("b", project_id="p", max_slots=1))
        await asyncio.sleep(0)
        assert pool.holders() == ["a"] and pool.waiting() == ["b"]
        assert not pool.free() and not pool.try_acquire("batch")
        pool.release("a")
        await asyncio.wait_for(waiter, WAIT)
        assert pool.try_acquire("batch")

    asyncio.run(scenario())


def test_shrinking_never_interrupts_a_holder_and_only_blocks_new_grants():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await pool.acquire("a")
        await pool.acquire("b")
        pool.resize(1)
        assert pool.holders() == ["a", "b"]  # nobody is interrupted
        waiter = asyncio.create_task(pool.acquire("c"))
        await sig.until(lambda: pool.waiting() == ["c"])
        pool.release("a")
        assert pool.holders() == ["b"] and pool.waiting() == ["c"]
        pool.release("b")
        await asyncio.wait_for(waiter, WAIT)
        assert pool.holders() == ["c"]
        # growing grants at once
        nxt = asyncio.create_task(pool.acquire("d"))
        await sig.until(lambda: pool.waiting() == ["d"])
        pool.resize(2)
        await asyncio.wait_for(nxt, WAIT)
        assert pool.holders() == ["c", "d"]

    asyncio.run(scenario())


def test_a_cancelled_waiter_leaves_the_queue():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("test", 1, sig.poke)
        await pool.acquire("a")
        gone = asyncio.create_task(pool.acquire("b"))
        await sig.until(lambda: pool.waiting() == ["b"])
        gone.cancel()
        await asyncio.gather(gone, return_exceptions=True)
        assert pool.waiting() == []
        pool.release("a")
        assert pool.holders() == []

    asyncio.run(scenario())


async def _queue(pool: SlotPool, sig: Signal, sid: str, granted: list[str], **kw) -> asyncio.Task:
    async def take() -> None:
        await pool.acquire(sid, **kw)
        granted.append(sid)
        sig.poke()

    task = asyncio.create_task(take())
    await sig.until(lambda: sid in pool.waiting() or sid in granted)
    return task


def test_one_project_stays_fifo():
    async def scenario() -> list[str]:
        sig = Signal()
        pool = SlotPool("model", 1, sig.poke)
        await pool.acquire("a", project_id="p1")
        granted: list[str] = []
        for sid in ("x", "y", "z"):
            await _queue(pool, sig, sid, granted, project_id="p1")
        for n, holder in enumerate(("a", "x", "y"), 1):
            pool.release(holder)
            await sig.until(lambda n=n: len(granted) == n)
        return granted

    assert asyncio.run(scenario()) == ["x", "y", "z"]


def test_a_capped_project_is_skipped_for_a_later_project():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await pool.acquire("h1", project_id="p1", max_slots=1)
        await pool.acquire("h2", project_id="p3")
        granted: list[str] = []
        await _queue(pool, sig, "w1", granted, project_id="p1", max_slots=1)
        await _queue(pool, sig, "w2", granted, project_id="p2")
        pool.release("h2")
        await sig.until(lambda: granted == ["w2"])
        assert pool.waiting() == ["w1"]
        assert pool.holders() == ["h1", "w2"]

    asyncio.run(scenario())


def test_the_fast_path_respects_max_slots():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("model", 3, sig.poke)
        await pool.acquire("h1", project_id="p1", max_slots=1)
        granted: list[str] = []
        await _queue(pool, sig, "w1", granted, project_id="p1", max_slots=1)
        assert pool.waiting() == ["w1"] and granted == []
        # another project still gets a free slot at once
        await pool.acquire("o", project_id="p2")
        assert pool.holders() == ["h1", "o"]

    asyncio.run(scenario())


def test_cancelling_a_waiter_leaks_no_slot_and_regrants():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("model", 2, sig.poke)
        await pool.acquire("h1", project_id="p1", max_slots=1)
        await pool.acquire("h2", project_id="p3")
        granted: list[str] = []
        first = await _queue(pool, sig, "w1", granted, project_id="p1", max_slots=1)
        await _queue(pool, sig, "w2", granted, project_id="p2")
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert pool.waiting() == ["w2"]
        pool.release("h2")
        await sig.until(lambda: granted == ["w2"])
        assert pool.holders() == ["h1", "w2"]

    asyncio.run(scenario())


def test_an_urgent_waiter_beats_an_earlier_normal_one():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("model", 1, sig.poke)
        await pool.acquire("h")
        granted: list[str] = []
        await _queue(pool, sig, "normal", granted, project_id="p1")
        await _queue(pool, sig, "urgent", granted, project_id="p2", urgent=True)
        pool.release("h")
        await sig.until(lambda: granted == ["urgent"])
        assert pool.waiting() == ["normal"]

    asyncio.run(scenario())


def test_the_weighted_project_gets_the_next_slot():
    async def scenario() -> None:
        sig = Signal()
        pool = SlotPool("model", 3, sig.poke)
        await pool.acquire("a1", project_id="a", weight=2)
        await pool.acquire("b1", project_id="b", weight=1)
        await pool.acquire("x")
        granted: list[str] = []
        # b queued first, but a holds 1/2 < b's 1/1
        await _queue(pool, sig, "wb", granted, project_id="b", weight=1)
        await _queue(pool, sig, "wa", granted, project_id="a", weight=2)
        pool.release("x")
        await sig.until(lambda: granted == ["wa"])

    asyncio.run(scenario())


@pytest.mark.parametrize("which", ["_model_slot", "_test_slot"])
def test_slot_helpers_pass_project_inputs_to_acquire(tmp_path, monkeypatch, which):
    runner = make_runner(tmp_path, SlotGateway())
    with Session(runner.engine) as db:
        project = Project(name="p", root=str(tmp_path), weight=3, max_slots=2)
        db.add(project)
        db.commit()
        pid = project.id
    with_project = add_story(runner, "s1", StoryStatus.QUEUED, project_id=pid, priority="urgent")
    without = add_story(runner, "s2", StoryStatus.QUEUED)
    landing = add_story(runner, "s3", StoryStatus.LANDING)
    pool = runner._model_pool if which == "_model_slot" else runner._test_pool
    seen: list[tuple[str, dict]] = []

    async def fake_acquire(story_id, **kw) -> None:
        seen.append((story_id, kw))

    monkeypatch.setattr(pool, "acquire", fake_acquire)

    async def scenario() -> None:
        for sid in (with_project, without, landing):
            async with getattr(runner, which)(sid):
                pass

    asyncio.run(scenario())
    plain = {"project_id": None, "weight": 1, "max_slots": None, "urgent": False,
             "waited_s": 0}

    def flag(value: bool) -> dict:
        return {"landing": value, "short": False} if which == "_test_slot" else {}

    assert seen == [
        (with_project, {"project_id": pid, "weight": 3, "max_slots": 2, "urgent": True,
                        "waited_s": 0, **flag(False)}),
        (without, {**plain, **flag(False)}),
        (landing, {**plain, **flag(True)}),
    ]


# ---- the scheduler: many stories in flight, N model calls ------------------


def test_model_slots_cap_overlapping_calls_with_six_eligible_stories(tmp_path, monkeypatch):
    """6 queued stories, model_slots=2: the scheduler starts all six, at most
    two fake-provider calls overlap (peak counter), the other four wait for a
    slot; the board shows the slot state of each."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "six.db"))
    gw = SlotGateway(block=(SPEC,))
    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings", json={"story_poll_interval": 0.05, "model_slots": 2}
        )
        runner = client.app.state.story_runner
        ids = [
            client.post("/api/v1/stories", json={"title": f"six {i}"}).json()["id"]
            for i in range(6)
        ]

        async def scenario() -> None:
            sig = Signal()
            gw.sig = sig
            watch(runner, sig)
            q = await bus.subscribe()
            try:
                await asyncio.gather(
                    *(asyncio.to_thread(client.post, f"/api/v1/stories/{sid}/queue") for sid in ids)
                )
                pool = runner._model_pool
                await sig.until(lambda: len(pool.waiting()) == 4 or gw.active > 2)
                assert gw.active == 2 and len(pool.holders()) == 2
                assert set(pool.holders()) | set(pool.waiting()) == set(ids)
                assert all(runner.is_running(sid) for sid in ids)
                states = {sid: runner_mod.slot_state(sid) for sid in ids}
                assert sorted(states.values()) == ["waiting_slot"] * 4 + ["working"] * 2
                gw.release.set()
                parked: set[str] = set()
                slot_events: list[dict] = []
                while parked != set(ids):
                    msg = json.loads(await asyncio.wait_for(q.get(), WAIT))
                    if msg["kind"] == "story_slot":
                        slot_events.append(msg["data"])
                    story = msg["data"].get("story") or {}
                    if msg["kind"] == "story" and story.get("status") == "human_review":
                        parked.add(story["id"])
                assert {e["slot_state"] for e in slot_events} >= {"working", None}
            finally:
                bus.unsubscribe(q)

        client.portal.call(scenario)
        assert gw.calls(SPEC) == 6
        assert gw.peak == 2
        # API carries slot_state; parked stories hold none
        for sid in ids:
            body = client.get(f"/api/v1/stories/{sid}").json()
            assert body["status"] == "human_review"
            assert "slot_state" in body and body["slot_state"] is None


def test_a_story_parked_at_a_human_gate_holds_no_slot(tmp_path):
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw)
    sid = add_story(runner, "parked", StoryStatus.IN_PROGRESS)

    async def scenario() -> None:
        runner._model_pool.resize(1)
        await runner._run_story(sid)  # spec, then AI review approves
        assert status_of(runner, sid) == StoryStatus.HUMAN_REVIEW
        assert runner._model_pool.holders() == [] and runner._test_pool.holders() == []
        assert runner_mod.slot_state(sid) is None
        # the next story gets the single slot straight away
        other = add_story(runner, "next", StoryStatus.IN_PROGRESS)
        await asyncio.wait_for(runner._generate_spec(other), WAIT)
        assert status_of(runner, other) == StoryStatus.AI_REVIEW

    asyncio.run(scenario())
    assert gw.calls(SPEC) == 2


def test_a_429_frees_the_model_slot_for_a_waiting_story(tmp_path):
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw)
    a = add_story(runner, "alpha-429", StoryStatus.IN_PROGRESS)
    b = add_story(runner, "bravo-waits", StoryStatus.IN_PROGRESS)

    async def scenario() -> None:
        sig = Signal()
        gw.sig = sig
        watch(runner, sig)
        gw.gates = {"alpha-429": asyncio.Event(), "bravo-waits": asyncio.Event()}
        gw.fail_429 = {"alpha-429"}
        runner._model_pool.resize(1)
        runner._running.update({a, b})
        ta = asyncio.create_task(runner._run_story(a))
        await sig.until(lambda: runner._model_pool.holders() == [a] and gw.active == 1)
        tb = asyncio.create_task(runner._run_story(b))
        await sig.until(lambda: runner._model_pool.waiting() == [b])
        assert runner_mod.slot_state(b) == "waiting_slot"
        gw.gates["alpha-429"].set()  # alpha's call answers 429
        await asyncio.wait_for(ta, WAIT)
        await sig.until(lambda: runner._model_pool.holders() == [b])
        assert runner_mod.slot_state(a) is None
        assert runner_mod.slot_state(b) == "working"
        assert a in runner._backoff  # the normal rate-limit requeue
        gw.gates["bravo-waits"].set()
        await asyncio.wait_for(tb, WAIT)

    asyncio.run(scenario())
    assert status_of(runner, a) == StoryStatus.QUEUED
    assert status_of(runner, b) == StoryStatus.HUMAN_REVIEW
    assert gw.peak == 1


def test_ai_reviews_hold_a_model_slot_per_call(tmp_path):
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw)
    ids = [
        add_story(runner, f"review {i}", StoryStatus.AI_REVIEW, spec=MINIMAL_SPEC)
        for i in range(2)
    ]

    async def scenario() -> None:
        sig = Signal()
        gw.sig = sig
        gw.review_gate = asyncio.Event()
        watch(runner, sig)
        runner._model_pool.resize(1)
        tasks = [asyncio.create_task(runner._run_ai_review(sid)) for sid in ids]
        await sig.until(
            lambda: gw.active >= 2 or (gw.active == 1 and runner._model_pool.waiting() == [ids[1]])
        )
        assert gw.active == 1 and runner._model_pool.holders() == [ids[0]]
        gw.review_gate.set()
        await asyncio.wait_for(asyncio.gather(*tasks), WAIT)

    asyncio.run(scenario())
    assert gw.calls(AI_REVIEW) == 2 and gw.peak == 1
    assert {status_of(runner, sid) for sid in ids} == {StoryStatus.HUMAN_REVIEW}


# ---- verify: test slots, and no model slot while verifying -----------------


class FakeVerify:
    """Stands in for _run_verify_command (the real _verify_and_fix calls it in
    a worker thread): counts overlapping runs and blocks until released."""

    def __init__(self, sig: Signal) -> None:
        self.sig = sig
        self.gate = threading.Event()
        self.lock = threading.Lock()
        self.running = 0
        self.peak = 0
        self.started: list[str] = []
        self.model_holders_seen: list[list[str]] = []
        self.runner: StoryRunner | None = None

    def __call__(
        self, ws, command, timeout, project_root=None, story_id=None, executor=None, **kw
    ):
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.started.append(story_id)
            if self.runner is not None:
                self.model_holders_seen.append(self.runner._model_pool.holders())
        self.sig.poke_threadsafe()
        try:
            assert self.gate.wait(WAIT)
            return 0, "1 passed in 0.01s\n"
        finally:
            with self.lock:
                self.running -= 1
            self.sig.poke_threadsafe()


async def no_round(prompt: str) -> None:  # pragma: no cover - verify passes
    raise AssertionError("no fix round expected")


def test_a_story_in_verify_holds_no_model_slot_and_another_story_generates(
    tmp_path, monkeypatch
):
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw, verify_command="true")
    a = add_story(runner, "in verify", StoryStatus.EXECUTING)
    b = add_story(runner, "generating", StoryStatus.IN_PROGRESS)

    async def scenario() -> None:
        sig = Signal(asyncio.get_running_loop())
        gw.sig = sig
        watch(runner, sig)
        verify = FakeVerify(sig)
        verify.runner = runner
        monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
        runner._model_pool.resize(1)
        runner._test_pool.resize(1)
        ta = asyncio.create_task(
            runner._verify_and_fix(a, str(tmp_path), tmp_path, no_round, "t", MINIMAL_SPEC)
        )
        await sig.until(lambda: verify.started == [a])
        assert runner._model_pool.holders() == []
        assert runner._test_pool.holders() == [a]
        assert runner_mod.slot_state(a) == "waiting_tests"
        # the single model slot is free: another story's spec call runs now,
        # while the verify is still in flight
        tb = asyncio.create_task(runner._generate_spec(b))
        await sig.until(lambda: gw.calls(SPEC) == 1, timeout=10)
        assert verify.running == 1
        await asyncio.wait_for(tb, WAIT)
        verify.gate.set()
        result = await asyncio.wait_for(ta, WAIT)
        assert result["passed"] is True
        assert verify.model_holders_seen == [[]]

    asyncio.run(scenario())
    assert status_of(runner, b) == StoryStatus.AI_REVIEW


def test_test_slots_one_never_overlaps_two_verify_runs(tmp_path, monkeypatch):
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw, verify_command="true")
    a = add_story(runner, "verify a", StoryStatus.EXECUTING)
    b = add_story(runner, "verify b", StoryStatus.EXECUTING)

    async def scenario() -> FakeVerify:
        sig = Signal(asyncio.get_running_loop())
        watch(runner, sig)
        verify = FakeVerify(sig)
        monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
        runner._test_pool.resize(1)
        runner._model_pool.resize(16)
        tasks = [
            asyncio.create_task(
                runner._verify_and_fix(sid, str(tmp_path), tmp_path, no_round, "t", MINIMAL_SPEC)
            )
            for sid in (a, b)
        ]
        # the second either queues for the test slot or (a broken pool)
        # starts alongside the first
        await sig.until(
            lambda: len(verify.started) >= 2
            or (len(verify.started) == 1 and len(runner._test_pool.waiting()) == 1)
        )
        # which task wins the single slot is scheduler-dependent
        first = verify.started[0]
        second = b if first == a else a
        assert verify.started == [first] and runner._test_pool.waiting() == [second]
        assert runner_mod.slot_state(second) == "waiting_tests"
        verify.gate.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), WAIT)
        assert all(r["passed"] for r in results)
        return verify

    verify = asyncio.run(scenario())
    assert sorted(verify.started) == sorted([a, b])
    assert verify.peak == 1


class GatedVerify(FakeVerify):
    """FakeVerify with one gate per story; the story in `fail` raises once
    its gate opens (a crashed verify run)."""

    def __init__(self, sig: Signal, fail: str | None = None) -> None:
        super().__init__(sig)
        self.fail = fail
        self.gates: dict[str, threading.Event] = {}

    def __call__(
        self, ws, command, timeout, project_root=None, story_id=None, executor=None, **kw
    ):
        gate = self.gates.setdefault(story_id, threading.Event())
        with self.lock:
            self.started.append(story_id)
        self.sig.poke_threadsafe()
        assert gate.wait(WAIT)
        if story_id == self.fail:
            raise RuntimeError("verify crashed")
        return 0, "1 passed in 0.01s\n"


@pytest.mark.parametrize("ending", ["raises", "cancelled"])
def test_a_verify_that_raises_or_is_cancelled_frees_the_only_test_slot(
    tmp_path, monkeypatch, ending
):
    """A watchdog cancel of a hung verify (or a crashed one) must not leak
    the only test slot: the next story's queued verify starts at once."""
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw, verify_command="true")
    a = add_story(runner, "verify ends badly", StoryStatus.EXECUTING)
    b = add_story(runner, "verify queued", StoryStatus.EXECUTING)

    async def scenario() -> None:
        sig = Signal(asyncio.get_running_loop())
        watch(runner, sig)
        verify = GatedVerify(sig, fail=a if ending == "raises" else None)
        verify.gates = {a: threading.Event(), b: threading.Event()}
        monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
        runner._test_pool.resize(1)
        runner._model_pool.resize(16)

        def start(sid: str) -> asyncio.Task:
            return asyncio.create_task(
                runner._verify_and_fix(sid, str(tmp_path), tmp_path, no_round, "t", MINIMAL_SPEC)
            )

        ta = start(a)
        await sig.until(lambda: verify.started == [a])
        tb = start(b)
        await sig.until(lambda: runner._test_pool.waiting() == [b])
        assert runner._test_pool.holders() == [a]
        if ending == "raises":
            verify.gates[a].set()
            with pytest.raises(RuntimeError, match="verify crashed"):
                await asyncio.wait_for(ta, WAIT)
        else:
            ta.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ta
        assert a not in runner._test_pool.holders()
        await sig.until(lambda: verify.started == [a, b])
        assert runner._test_pool.holders() == [b]
        verify.gates[b].set()
        verify.gates[a].set()  # let the cancelled run's thread finish
        result = await asyncio.wait_for(tb, WAIT)
        assert result["passed"] is True
        assert runner._test_pool.holders() == []
        assert runner._test_pool.waiting() == []

    asyncio.run(scenario())


# ---- bounded waiting --------------------------------------------------------


class PoolClock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize(
    ("waited", "first"),
    [(runner_mod.SLOT_WAIT_LIMIT_S, "normal"), (runner_mod.SLOT_WAIT_LIMIT_S - 1, "u0")],
    ids=["past-the-limit", "below-the-limit"],
)
def test_a_normal_waiter_goes_before_newer_urgent_ones_only_past_the_limit(waited, first):
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("model", 1, sig.poke, clock=clock)
        await pool.acquire("holder")
        tasks = [await _queue(pool, sig, "normal", granted)]
        clock.now = 1
        tasks.append(await _queue(pool, sig, "u0", granted, urgent=True))
        clock.now = waited
        holder = "holder"
        for i in range(1, 4):  # the urgent supply never runs dry
            tasks.append(await _queue(pool, sig, f"u{i}", granted, urgent=True))
            done = len(granted)
            pool.release(holder)
            await sig.until(lambda done=done: len(granted) > done)
            holder = granted[-1]
        assert granted[0] == first
        assert ("normal" in granted) == (first == "normal")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_an_aged_waiter_at_max_slots_is_skipped():
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("test", 2, sig.poke, clock=clock)
        await pool.acquire("p1", project_id="p")
        await pool.acquire("holder", project_id="q")
        capped = await _queue(pool, sig, "capped", granted, project_id="p", max_slots=1)
        clock.now = runner_mod.SLOT_WAIT_LIMIT_S
        later = await _queue(pool, sig, "later", granted, project_id="q", urgent=True)
        pool.release("holder")
        await asyncio.wait_for(later, WAIT)
        assert granted == ["later"] and pool.waiting() == ["capped"]
        assert [sid for sid, _ in pool.take_long_waits()] == ["capped"]
        capped.cancel()
        await asyncio.gather(capped, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("replaced", [True, False], ids=["new-pod", "same-pod"])
def test_a_replaced_pod_starts_a_fresh_session_with_the_test_result(
    tmp_path, monkeypatch, replaced
):
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="true")
    )
    a = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    segments: list[tuple[str, tuple[str, str] | None]] = []

    class StubPod:
        is_pod = True
        mode = "pod"
        disabled = False
        pod_name = None
        settings: dict = {}

        def run_headless(self, prompt, config, on_event, *, workspace, resume=None, **kw):
            self.pod_name = self.pod_name or "pod-1"
            segments.append((prompt, resume))
            (Path(workspace) / "feature.py").write_text("x = 1\n")
            return headless_exec.HeadlessOutcome(
                outcome="run_tests" if len(segments) == 1 else "ok",
                num_turns=1, duration_ms=1, session_id="sid", config_dir="/work/.claude/1",
            )

        def close(self) -> None:
            pass

    stub = StubPod()

    def verify(*args, **kw):
        if replaced:
            stub.pod_name = "pod-2"
        return 0, "1 passed in 0.01s\n"

    monkeypatch.setattr(runner, "_make_executor", lambda story_id, loop: stub)
    monkeypatch.setattr(runner_mod, "_run_verify_command", verify)

    async def scenario() -> None:
        launch_coders(runner, [a])
        await drain(runner)

    asyncio.run(scenario())
    (first, _), (second, resume) = segments[:2]
    assert "=== TEST RESULT ===" in second
    if replaced:
        assert resume is None and second.startswith(first)
    else:
        assert resume == ("sid", "/work/.claude/1") and first not in second


# ---- coder rounds: pump and headless ---------------------------------------


def test_headless_coder_rounds_and_code_reviews_share_the_model_slots(
    tmp_path, monkeypatch, legacy_review
):
    log = tmp_path / "prompts.jsonl"
    bindir = install_fake_claude(
        tmp_path,
        "script",
        env={
            "FAKE_CLAUDE_WRITE_PATH": "feature.py",
            "FAKE_CLAUDE_WRITE_CONTENT": "x\n",
            "FAKE_CLAUDE_PROMPT_LOG": str(log),
        },
    )
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw, **coder_settings(tmp_path))
    ids = [
        add_story(
            runner, f"headless {i}", StoryStatus.EXECUTING, spec=MINIMAL_SPEC,
            execution="headless",
        )
        for i in range(2)
    ]
    gate = threading.Event()
    lock = threading.Lock()
    state = {"active": 0}
    real_run_code_stage = headless_exec.run_code_stage

    async def scenario() -> None:
        sig = Signal(asyncio.get_running_loop())
        gw.sig = sig
        watch(runner, sig)

        def gated_run_code_stage(**kw):
            with lock:
                state["active"] += 1
            sig.poke_threadsafe()
            try:
                assert gate.wait(WAIT)
                return real_run_code_stage(**kw)
            finally:
                with lock:
                    state["active"] -= 1

        monkeypatch.setattr(headless_exec, "run_code_stage", gated_run_code_stage)
        runner._model_pool.resize(1)
        with on_path(bindir):
            launch_coders(runner, ids)
            await sig.until(
                lambda: state["active"] >= 2
                or (state["active"] == 1 and len(runner._model_pool.waiting()) == 1)
            )
            # one CLI run holds the slot, the other story waits for it
            pool = runner._model_pool
            assert state["active"] == 1 and sorted(pool.holders() + pool.waiting()) == sorted(ids)
            gw.review_gate = asyncio.Event()
            gate.set()
            # the code reviews (the reviewer's stream) share the slot as well
            await sig.until(
                lambda: gw.active >= 2
                or (gw.calls(CODE_REVIEW) == 1 and len(pool.waiting()) == 1)
            )
            assert gw.active == 1
            gw.review_gate.set()
            await drain(runner)

    asyncio.run(scenario())
    assert gw.calls(CODE_REVIEW) == 2
    assert len(cli_prompts(log, "code")) == 2  # one CLI run per story
    assert gw.peak == 1
    assert {status_of(runner, sid) for sid in ids} == {StoryStatus.HUMAN_REVIEW}


def test_headless_runs_hold_a_model_slot_for_the_whole_cli_run(tmp_path, monkeypatch):
    gw = SlotGateway()
    runner = make_runner(tmp_path, gw, **coder_settings(tmp_path))
    ids = [
        add_story(
            runner, f"headless {i}", StoryStatus.EXECUTING, spec=MINIMAL_SPEC,
            execution="headless",
        )
        for i in range(2)
    ]

    async def scenario() -> None:
        sig = Signal(asyncio.get_running_loop())
        gw.sig = sig
        watch(runner, sig)
        gate = threading.Event()
        lock = threading.Lock()
        state = {"active": 0, "peak": 0, "runs": 0}

        def fake_code_stage(*, story_id, worktree, prompt, config, on_event):
            with lock:
                state["active"] += 1
                state["runs"] += 1
                state["peak"] = max(state["peak"], state["active"])
            sig.poke_threadsafe()
            try:
                assert gate.wait(WAIT)
                (Path(worktree) / f"{story_id}.txt").write_text("x\n")
                return headless_exec.HeadlessOutcome(outcome="ok", num_turns=1, duration_ms=1)
            finally:
                with lock:
                    state["active"] -= 1
                sig.poke_threadsafe()

        monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
        runner._model_pool.resize(1)
        launch_coders(runner, ids)
        await sig.until(
            lambda: state["active"] >= 2
            or (state["active"] == 1 and len(runner._model_pool.waiting()) == 1)
        )
        pool = runner._model_pool
        assert state["active"] == 1 and sorted(pool.holders() + pool.waiting()) == sorted(ids)
        assert runner_mod.slot_state(pool.holders()[0]) == "working"
        assert runner_mod.slot_state(pool.waiting()[0]) == "waiting_slot"
        gate.set()
        await drain(runner)
        assert state["runs"] == 2 and state["peak"] == 1

    asyncio.run(scenario())
    assert gw.peak == 1  # the code reviews take the slot one at a time too


def test_headless_suite_runs_outside_the_model_slot_and_resumes_the_session(
    tmp_path, monkeypatch
):
    from test_headless import install_fake_claude, on_path

    capture = tmp_path / "capture.txt"
    bindir = install_fake_claude(
        tmp_path, "runtests", env={"FAKE_CLAUDE_CAPTURE": str(capture)}
    )
    gw = SlotGateway()
    runner = make_runner(
        tmp_path, gw, **coder_settings(tmp_path, verify_command="true")
    )
    a = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    b = add_story(runner, "generating", StoryStatus.IN_PROGRESS)

    async def scenario() -> None:
        sig = Signal(asyncio.get_running_loop())
        gw.sig = sig
        watch(runner, sig)
        verify = FakeVerify(sig)
        verify.runner = runner
        monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
        runner._model_pool.resize(1)
        runner._test_pool.resize(1)
        with on_path(bindir):
            launch_coders(runner, [a])
            await sig.until(lambda: verify.started == [a])
            # the suite runs outside the session: no model slot, one test slot
            assert runner._model_pool.holders() == []
            assert runner._test_pool.holders() == [a]
            # the single model slot is free: another story's spec call runs
            tb = asyncio.create_task(runner._generate_spec(b))
            await sig.until(lambda: gw.calls(SPEC) == 1, timeout=10)
            assert verify.running == 1
            await asyncio.wait_for(tb, WAIT)
            verify.gate.set()
            await drain(runner)

    asyncio.run(scenario())
    calls = capture.read_text().split("--- end call ---")
    assert len([c for c in calls if c.strip()]) == 1
    resumed = calls[0].splitlines()
    assert resumed[resumed.index("--resume") + 1] == "sess-fake-1"
    prompt = (tmp_path / "capture.txt.prompt").read_text()
    assert "=== TEST RESULT ===" in prompt
    assert "Exit code: 0" in prompt
    assert "1 passed" in prompt
    assert status_of(runner, a) != StoryStatus.EXECUTING


def test_a_fourth_suite_request_ends_the_round_as_ok_and_cuts_are_logged(
    tmp_path, monkeypatch
):
    gw = SlotGateway()
    runner = make_runner(
        tmp_path, gw, **coder_settings(tmp_path, verify_command="true")
    )
    a = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    logs: list[str] = []
    real_publish = bus.publish

    def record(kind, payload, *a, **kw):
        if kind == "story_log":
            logs.append(payload["text"])
        return real_publish(kind, payload, *a, **kw)

    monkeypatch.setattr(bus, "publish", record)
    segments: list[dict] = []

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        segments.append(resume)
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        return headless_exec.HeadlessOutcome(
            outcome="run_tests", num_turns=1, duration_ms=1, session_id="sid",
            config_dir=str(tmp_path / "kept"), targeted_cuts=1,
        )

    suites: list[str] = []

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None, **kw):
        suites.append(story_id)
        return 0, "1 passed in 0.01s\n"

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
    (tmp_path / "kept").mkdir()

    async def scenario() -> None:
        launch_coders(runner, [a])
        await drain(runner)

    asyncio.run(scenario())
    # 1 first segment + 3 resumed ones; the 4th request is a finish
    assert len(segments) == 4 and segments[0] == {}
    assert all(seg["resume_session_id"] == "sid" for seg in segments[1:])
    assert any("test request cap (3) reached" in t for t in logs)
    assert sum("targeted test run cut at" in t for t in logs) == 4
    assert not (tmp_path / "kept").exists()
    assert status_of(runner, a) != StoryStatus.EXECUTING


@pytest.mark.parametrize(
    ("enabled", "builds_ok"),
    [
        ([True], [True, False]),
        ([True], [False, True]),
        ([False, True], [True]),
    ],
    ids=["build-then-fails", "build-fails-then-works", "setting-turned-on"],
)
def test_a_resumed_session_keeps_its_mcp_config(tmp_path, monkeypatch, enabled, builds_ok):
    """`enabled` and `builds_ok` give the value for the first segment, then
    for every later one."""
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="true")
    )
    a = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    seen: list[str | None] = []

    def build(worktree, out_dir):
        return out_dir if builds_ok[min(len(seen), len(builds_ok) - 1)] else None

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        seen.append(config.mcp_config)  # the value now: the object is mutable
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        return headless_exec.HeadlessOutcome(
            outcome="run_tests", num_turns=1, duration_ms=1, session_id="sid",
            config_dir=str(tmp_path / "kept"),
        )

    monkeypatch.setattr(
        runner,
        "_code_graph_project",
        lambda story_id: (None, enabled[min(len(seen), len(enabled) - 1)]),
    )
    monkeypatch.setattr(runner_mod.code_graph, "build", build)
    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **kw: (0, "1 passed\n"))
    (tmp_path / "kept").mkdir()

    async def scenario() -> None:
        launch_coders(runner, [a])
        await drain(runner)

    asyncio.run(scenario())
    assert len(seen) == 4 and seen == [seen[0]] * 4
    assert (seen[0] is not None) == (enabled[0] and builds_ok[0])


# ---- worker pods only inside a slot ----------------------------------------


@pytest.fixture
def in_cluster(monkeypatch):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    pods._WARNED.clear()
    pods._FALLBACK_HELD.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()
    pods._FALLBACK_HELD.clear()


def test_coder_pods_are_created_only_inside_a_model_slot(tmp_path, monkeypatch, in_cluster):
    """6 executing stories, model_slots=2, run_executor=pod: all six are in
    flight, but only the two holding a slot have a worker pod."""
    from test_pod_headless import LocalPodKube, kind_of

    class BlockingCoderKube(LocalPodKube):
        def __init__(self, *a, **kw) -> None:
            super().__init__(*a, **kw)
            self.gate = threading.Event()
            self.lock = threading.Lock()
            self.active = 0
            self.peak = 0
            self.sig: Signal | None = None

        def exec(self, name, argv, stdin_bytes, on_output, timeout):
            # one /work per pod: concurrent pods must not share a checkout
            pod = copy.copy(self)
            pod.root = self.root / name
            pod.root.mkdir(parents=True, exist_ok=True)
            run = super(BlockingCoderKube, pod).exec
            if kind_of(argv) != "headless":
                return run(name, argv, stdin_bytes, on_output, timeout)
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            self.sig.poke_threadsafe()
            try:
                assert self.gate.wait(WAIT)
                return run(name, argv, stdin_bytes, on_output, timeout)
            finally:
                with self.lock:
                    self.active -= 1
                self.sig.poke_threadsafe()

    bindir = install_fake_claude(
        tmp_path,
        "script",
        env={"FAKE_CLAUDE_WRITE_PATH": "feature.py", "FAKE_CLAUDE_WRITE_CONTENT": "x\n"},
    )
    # the per-round CLAUDE_CONFIG_DIR travels in the stdin frame, where the
    # fake cannot remap /work: point it at the fake pod root directly
    monkeypatch.setattr(pods, "CLAUDE_DIR", str(tmp_path / "pod" / ".claude"))
    kube = BlockingCoderKube(tmp_path / "pod", bindir)
    pods.set_kube_factory(lambda: kube)
    gw = SlotGateway()
    runner = make_runner(
        tmp_path, gw, run_executor="pod", worker_image="20261102-1",
        **coder_settings(tmp_path),
    )
    ids = [
        add_story(
            runner, f"pod {i}", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
        )
        for i in range(6)
    ]

    async def scenario() -> None:
        sig = Signal(asyncio.get_running_loop())
        kube.sig = sig
        gw.sig = sig
        watch(runner, sig)
        runner._model_pool.resize(2)
        launch_coders(runner, ids)
        assert len(runner._executors) == 6  # executor objects only, no pods
        await sig.until(
            lambda: (kube.active == 2 and len(runner._model_pool.waiting()) == 4)
            or len(kube.created) > 2
        )
        assert len(kube.created) == 2
        assert sorted(p["metadata"]["labels"][pods.story_label()] for p in kube.created) == sorted(
            runner._model_pool.holders()
        )
        kube.gate.set()
        await drain(runner)

    asyncio.run(scenario())
    assert len(kube.created) == 6  # every run got its pod, each inside its slot
    assert kube.peak == 2


def test_spec_pod_sessions_build_their_pod_only_inside_a_model_slot(
    tmp_path, monkeypatch, in_cluster
):
    from test_claude_code_phases import MODEL, TOKEN
    from test_headless import _init_repo
    from test_pod_spec import SpecKube, cli_json, pod_client

    class BlockingSpecKube(SpecKube):
        def __init__(self) -> None:
            super().__init__([cli_json()])
            self.gate = threading.Event()
            self.lock = threading.Lock()
            self.active = 0
            self.peak = 0
            self.sig: Signal | None = None

        def exec(self, name, argv, stdin_bytes, on_output, timeout):
            if not (argv[:2] == ["sh", "-c"] and argv[2] == pods.HEADLESS_SCRIPT):
                return super().exec(name, argv, stdin_bytes, on_output, timeout)
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            self.sig.poke_threadsafe()
            try:
                assert self.gate.wait(WAIT)
                return super().exec(name, argv, stdin_bytes, on_output, timeout)
            finally:
                with self.lock:
                    self.active -= 1
                self.sig.poke_threadsafe()

    kube = BlockingSpecKube()
    from conftest import FakeGateway

    client = pod_client(tmp_path, monkeypatch, FakeGateway(), kube, model_slots=2)
    try:
        runner = client.app.state.story_runner
        client.post("/api/v1/providers/claude-max/key", json={"key": TOKEN})
        proj = client.post(
            "/api/v1/projects", json={"name": "slots", "root": _init_repo(tmp_path / "proj")}
        ).json()
        ids = [
            client.post(
                "/api/v1/stories",
                json={"title": f"spec {i}", "project_id": proj["id"], "model": MODEL},
            ).json()["id"]
            for i in range(6)
        ]

        async def scenario() -> None:
            sig = Signal(asyncio.get_running_loop())
            kube.sig = sig
            watch(runner, sig)
            await asyncio.gather(
                *(asyncio.to_thread(client.post, f"/api/v1/stories/{sid}/queue") for sid in ids)
            )
            pool = runner._model_pool
            await sig.until(
                lambda: (kube.active == 2 and len(pool.waiting()) == 4) or len(kube.created) > 2
            )
            assert len(kube.created) == 2
            kube.gate.set()
            await sig.until(lambda: len(kube.frames) == 6 and kube.active == 0)

        client.portal.call(scenario)
        assert kube.peak == 2
        assert len(kube.frames) == 6
    finally:
        client.__exit__(None, None, None)


def test_one_tick_starts_every_orphan_and_they_queue_for_the_slot(tmp_path):
    """No max_parallel early return: one tick starts a task for every
    eligible story; with model_slots=1 one generates, the rest wait. (Grant
    order is the order of acquire() calls; each run's thread-side prep before
    its first call decides that, see the pool tests for the FIFO rule.)"""
    gw = SlotGateway(block=(SPEC,))
    runner = make_runner(tmp_path, gw)
    ids = [add_story(runner, f"orphan {i}", StoryStatus.IN_PROGRESS) for i in range(3)]

    async def scenario() -> None:
        sig = Signal()
        gw.sig = sig
        watch(runner, sig)
        runner._next_proc_sweep = float("inf")
        await runner._tick(1)
        assert set(runner._tasks) == set(ids)
        await sig.until(lambda: len(runner._model_pool.waiting()) == 2)
        pool = runner._model_pool
        assert gw.active == 1 and sorted(pool.holders() + pool.waiting()) == sorted(ids)
        gw.release.set()
        await drain(runner)

    asyncio.run(scenario())
    with Session(runner.engine) as db:
        rows = db.exec(select(Story)).all()
    assert {r.status for r in rows} == {StoryStatus.HUMAN_REVIEW}


def test_one_tick_gives_the_first_model_slot_to_an_urgent_story(tmp_path, monkeypatch):
    """With model_slots=1, one _tick hands the first model slot to the
    newest queued story when it is urgent, ahead of older normal ones; the
    normals queue behind it in fair order (oldest first)."""
    gw = SlotGateway(block=(SPEC,))
    runner = make_runner(tmp_path, gw)
    now = runner_mod.utcnow()
    oldest = add_story(
        runner, "normal oldest", StoryStatus.QUEUED, queued_at=now - timedelta(seconds=300)
    )
    older = add_story(
        runner, "normal older", StoryStatus.QUEUED, queued_at=now - timedelta(seconds=200)
    )
    urgent = add_story(
        runner,
        "urgent newest",
        StoryStatus.QUEUED,
        priority="urgent",
        queued_at=now - timedelta(seconds=10),
    )

    async def no_sync(*args) -> None:
        # the push-root sync hops to a thread before the spec writer asks
        # for its slot; without it a task asks in launch (= tick) order
        return None

    monkeypatch.setattr(runner, "_sync_push_root_async", no_sync)

    async def scenario() -> None:
        sig = Signal()
        gw.sig = sig
        watch(runner, sig)
        runner._next_proc_sweep = float("inf")
        await runner._tick(1)
        await sig.until(lambda: len(runner._model_pool.waiting()) == 2)
        assert runner._model_pool.holders() == [urgent]
        assert runner._model_pool.waiting() == [oldest, older]
        assert gw.active == 1
        gw.release.set()
        await drain(runner)

    asyncio.run(scenario())


# ---- the start wait brought into the model slot queue ------------------------


@pytest.mark.parametrize(
    ("waited", "first"),
    [(runner_mod.SLOT_WAIT_LIMIT_S, "normal"), (runner_mod.SLOT_WAIT_LIMIT_S - 1, "urgent")],
    ids=["past-the-limit", "below-the-limit"],
)
def test_the_start_wait_counts_towards_the_slot_limit(waited, first):
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("model", 1, sig.poke, clock=clock)
        await pool.acquire("holder")
        tasks = [
            await _queue(pool, sig, "urgent", granted, urgent=True),
            await _queue(pool, sig, "normal", granted, waited_s=waited),
        ]
        pool.release("holder")
        await sig.until(lambda: granted)
        assert granted == [first]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_the_longest_start_wait_goes_first_and_is_noted_by_queue_time():
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("model", 1, sig.poke, clock=clock)
        await pool.acquire("holder")
        limit = runner_mod.SLOT_WAIT_LIMIT_S
        newer = await _queue(pool, sig, "newer", granted, waited_s=limit + 1)
        older = await _queue(pool, sig, "older", granted, waited_s=limit + 2)
        assert pool.take_long_waits() == []  # nothing has queued that long here
        pool.release("holder")
        await asyncio.wait_for(older, WAIT)
        assert granted == ["older"]
        newer.cancel()
        await asyncio.gather(newer, return_exceptions=True)

    asyncio.run(scenario())


def test_past_the_limit_urgent_goes_first_then_the_longest_wait():
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("test", 1, sig.poke, clock=clock)
        await pool.acquire("holder")
        tasks = [
            await _queue(pool, sig, "normal", granted, waited_s=6000),
            await _queue(pool, sig, "u4000", granted, urgent=True, waited_s=4000),
            await _queue(pool, sig, "u5000", granted, urgent=True, waited_s=5000),
        ]
        pool.release("holder")
        await sig.until(lambda: granted)
        assert granted == ["u5000"]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


# ---- landing stories go first in the test pool -------------------------------


@pytest.mark.parametrize(
    ("which", "landing_first"), [("_test_slot", True), ("_model_slot", False)]
)
def test_a_landing_story_goes_before_aged_waiters_in_the_test_pool_only(
    tmp_path, which, landing_first
):
    runner = make_runner(tmp_path, SlotGateway())
    pool = runner._test_pool if which == "_test_slot" else runner._model_pool
    clock = pool.clock = PoolClock()
    pool.resize(1)
    aged = [add_story(runner, f"s{i}", StoryStatus.EXECUTING) for i in range(3)]
    landing = add_story(runner, "landing", StoryStatus.LANDING)

    async def scenario() -> list[str]:
        sig, granted = Signal(), []
        watch(runner, sig)
        await pool.acquire("holder")

        async def take(sid: str) -> None:
            async with getattr(runner, which)(sid):
                granted.append(sid)

        tasks = []
        for sid in (*aged, landing):
            if sid == landing:
                clock.now = runner_mod.SLOT_WAIT_LIMIT_S + 1
            tasks.append(asyncio.create_task(take(sid)))
            await sig.until(lambda sid=sid: sid in pool.waiting())
        pool.release("holder")
        await asyncio.wait_for(asyncio.gather(*tasks), WAIT)
        return granted

    expected = [landing, *aged] if landing_first else [*aged, landing]
    assert asyncio.run(scenario()) == expected


@pytest.mark.parametrize("newer_urgent", [False, True], ids=["normal", "urgent"])
def test_of_two_landing_waiters_the_longest_wait_goes_first(newer_urgent):
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("test", 1, sig.poke, clock=clock)
        await pool.acquire("holder")
        older = await _queue(pool, sig, "older", granted, landing=True)
        clock.now = 1
        newer = await _queue(
            pool, sig, "newer", granted, landing=True, urgent=newer_urgent
        )
        pool.release("holder")
        await asyncio.wait_for(older, WAIT)
        assert granted == ["older"]
        newer.cancel()
        await asyncio.gather(newer, return_exceptions=True)

    asyncio.run(scenario())


def test_a_landing_waiter_at_max_slots_is_skipped():
    async def scenario() -> None:
        sig, granted = Signal(), []
        pool = SlotPool("test", 2, sig.poke)
        await pool.acquire("p1", project_id="p")
        await pool.acquire("holder", project_id="q")
        capped = await _queue(
            pool, sig, "capped", granted, project_id="p", max_slots=1, landing=True
        )
        later = await _queue(pool, sig, "later", granted, project_id="q")
        pool.release("holder")
        await asyncio.wait_for(later, WAIT)
        assert granted == ["later"] and pool.waiting() == ["capped"]
        capped.cancel()
        await asyncio.gather(capped, return_exceptions=True)

    asyncio.run(scenario())


def test_a_spec_run_without_a_gate_clears_the_start_clock(tmp_path):
    runner = make_runner(tmp_path, SlotGateway())
    since = runner_mod.utcnow() - timedelta(seconds=runner_mod.SLOT_WAIT_LIMIT_S + 1)
    sid = add_story(runner, "s", StoryStatus.QUEUED, startable_since=since)
    assert runner._slot_inputs(sid)["waited_s"] > runner_mod.SLOT_WAIT_LIMIT_S

    async def scenario() -> None:
        runner._next_proc_sweep = float("inf")
        await runner._tick(1)
        await drain(runner)

    asyncio.run(scenario())
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        assert story.status == StoryStatus.HUMAN_REVIEW and story.startable_since is None


# ---- short reviewer runs go before full verify runs ------------------------


def _evidence(runner: StoryRunner, sid: str, worktree: Path):
    return runner._review_evidence(
        sid,
        review_evidence.Ledger(changed_tests=["tests/test_calc.py"]),
        [],
        worktree=worktree,
        project_root=str(worktree),
        test_command="pytest",
        deny_globs=(),
        budget=60.0,
        settings={},
    )


def test_a_queued_evidence_run_starts_before_an_earlier_full_verify(tmp_path, monkeypatch):
    runner = make_runner(tmp_path, SlotGateway(), verify_command="true")
    full = add_story(runner, "full verify", StoryStatus.EXECUTING)
    short = add_story(runner, "mutation run", StoryStatus.AI_REVIEW)

    async def scenario() -> list[str]:
        sig = Signal(asyncio.get_running_loop())
        watch(runner, sig)
        verify = FakeVerify(sig)
        verify.gate.set()
        monkeypatch.setattr(runner_mod, "_run_verify_command", verify)

        def fake_review(story_id, *args) -> None:
            assert runner._test_pool.holders() == [story_id]
            verify.started.append(story_id)

        monkeypatch.setattr(runner, "_review_commands", fake_review)
        runner._test_pool.resize(1)
        await runner._test_pool.acquire("holder")
        tv = asyncio.create_task(
            runner._verify_and_fix(full, str(tmp_path), tmp_path, no_round, "t", MINIMAL_SPEC)
        )
        await sig.until(lambda: runner._test_pool.waiting() == [full])
        te = asyncio.create_task(_evidence(runner, short, tmp_path))
        await sig.until(lambda: runner._test_pool.waiting() == [full, short])
        runner._test_pool.release("holder")
        await asyncio.wait_for(asyncio.gather(tv, te), WAIT)
        return verify.started

    assert asyncio.run(scenario()) == [short, full]


def test_cancelling_a_waiting_short_run_frees_its_place(tmp_path):
    runner = make_runner(tmp_path, SlotGateway())
    short = add_story(runner, "mutation run", StoryStatus.AI_REVIEW)

    async def scenario() -> None:
        sig, granted = Signal(), []
        watch(runner, sig)
        pool = runner._test_pool
        pool.resize(1)
        await pool.acquire("holder")
        full = await _queue(pool, sig, "full", granted)
        task = asyncio.create_task(_evidence(runner, short, tmp_path))
        runner._tasks[short] = task
        await sig.until(lambda: pool.waiting() == ["full", short])
        assert await runner.cancel(short) is True
        assert task.cancelled() and pool.waiting() == ["full"]
        assert pool.holders() == ["holder"]
        pool.release("holder")
        await asyncio.wait_for(full, WAIT)
        assert pool.holders() == ["full"]
        pool.release("full")
        assert pool.holders() == [] and pool.waiting() == []

    asyncio.run(scenario())


@pytest.mark.parametrize("waited", [0.0, runner_mod.SLOT_WAIT_LIMIT_S], ids=["fresh", "aged"])
def test_short_runs_overtake_a_full_verify_at_most_twice(waited):
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("test", 1, sig.poke, clock=clock)
        await pool.acquire("holder")
        tasks = [await _queue(pool, sig, "full", granted)]
        clock.now = waited
        tasks.append(await _queue(pool, sig, "s0", granted, short=True))
        holder = "holder"
        for i in range(1, 4):  # the short supply never runs dry
            tasks.append(await _queue(pool, sig, f"s{i}", granted, short=True))
            done = len(granted)
            pool.release(holder)
            await sig.until(lambda done=done: len(granted) > done)
            holder = granted[-1]
            assert pool.holders() == [holder]
        assert granted == ["s0", "s1", "full"]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("first", ["urgent", "landing"])
def test_a_normal_short_run_does_not_overtake_urgent_or_landing(first):
    async def scenario() -> None:
        sig, granted = Signal(), []
        pool = SlotPool("test", 1, sig.poke)
        await pool.acquire("holder")
        kw = {first: True}
        tasks = [
            await _queue(pool, sig, first, granted, **kw),
            await _queue(pool, sig, "short", granted, short=True),
        ]
        pool.release("holder")
        await sig.until(lambda: granted == [first])
        assert pool.holders() == [first] and pool.waiting() == ["short"]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_a_short_run_at_max_slots_is_skipped():
    async def scenario() -> None:
        sig, granted = Signal(), []
        pool = SlotPool("test", 2, sig.poke)
        await pool.acquire("p1", project_id="p")
        await pool.acquire("holder", project_id="q")
        full = await _queue(pool, sig, "full", granted, project_id="q")
        capped = await _queue(
            pool, sig, "capped", granted, project_id="p", max_slots=1, short=True
        )
        pool.release("holder")
        await asyncio.wait_for(full, WAIT)
        assert pool.holders() == ["p1", "full"] and pool.waiting() == ["capped"]
        capped.cancel()
        await asyncio.gather(capped, return_exceptions=True)

    asyncio.run(scenario())


# ---- backpressure and the order at the test slots --------------------------


def _held_setup(tmp_path, monkeypatch, waiting, **settings):
    """A runner whose test pool reports `waiting` and whose launches are only
    recorded."""
    runner = make_runner(tmp_path, SlotGateway(), **{"test_slots": 1, **settings})
    monkeypatch.setattr(runner._test_pool, "waiting", lambda: list(waiting))
    launched: list[str] = []
    monkeypatch.setattr(runner, "_launch", lambda payload, coder: launched.append(payload["id"]))
    return runner, launched


def _story(runner: StoryRunner, story_id: str) -> Story:
    with Session(runner.engine) as db:
        return db.get(Story, story_id)


def _hold_notes(runner: StoryRunner, story_id: str) -> int:
    with Session(runner.engine) as db:
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id == story_id)).all()
    return sum("test_queue_hold" in e.data for e in events)


def test_a_long_test_queue_holds_new_normal_coder_runs_and_says_why(tmp_path, monkeypatch):
    waiting = ["w1", "w2", "postmerge:p"]
    runner, launched = _held_setup(tmp_path, monkeypatch, waiting)
    approved = add_story(runner, "approved", StoryStatus.EXECUTING, spec=MINIMAL_SPEC)
    rejected = add_story(
        runner, "rejected", StoryStatus.QUEUED, spec=MINIMAL_SPEC, base_ref="abc"
    )
    urgent = add_story(
        runner, "urgent", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, priority="urgent"
    )
    spec_run = add_story(runner, "spec", StoryStatus.QUEUED)
    interrupted = add_story(
        runner, "interrupted", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, base_ref="abc"
    )
    before = _story(runner, approved).updated_at

    asyncio.run(runner._tick(8))
    asyncio.run(runner._tick(8))

    assert set(launched) == {urgent, spec_run, interrupted}
    for sid, status in ((approved, StoryStatus.EXECUTING), (rejected, StoryStatus.QUEUED)):
        story = _story(runner, sid)
        assert (story.status, story.error) == (status, "waits: 2 stories queue for tests")
        assert _hold_notes(runner, sid) == 1
    assert _story(runner, approved).updated_at == before
    with Session(runner.engine) as db:
        assert not runner._could_be_picked_up(db, db.get(Story, rejected))

    waiting.remove("w2")  # below the limit again
    launched.clear()
    asyncio.run(runner._tick(8))
    assert {approved, rejected} <= set(launched)
    assert _story(runner, approved).error is None
    assert _story(runner, rejected).error is None


@pytest.mark.parametrize(
    ("settings", "held"),
    [
        ({}, True),  # 2 x test_slots = 2
        ({"test_slots": 2}, False),  # the default follows: 4
        ({"max_waiting_for_tests": 0}, False),
        ({"max_waiting_for_tests": 3}, False),
        ({"max_waiting_for_tests": 1}, True),
    ],
)
def test_the_queue_limit_setting(tmp_path, monkeypatch, settings, held):
    runner, launched = _held_setup(tmp_path, monkeypatch, ["w1", "w2"], **settings)
    sid = add_story(
        runner, "s", StoryStatus.EXECUTING, spec=MINIMAL_SPEC,
        error="waits: 9 stories queue for tests",
    )
    asyncio.run(runner._tick(8))
    assert (launched == []) == held
    assert (_story(runner, sid).error is not None) == held


def test_the_test_pool_grants_urgent_first_then_the_longest_waiting():
    async def scenario() -> None:
        sig, granted = Signal(), []
        pool = SlotPool("test", 1, sig.poke)
        await pool.acquire("holder", project_id="p")
        for sid, urgent in (("old", False), ("new", False), ("urgent", True)):
            await _queue(pool, sig, sid, granted, project_id="p", urgent=urgent)
        for holder, count in (("holder", 1), ("urgent", 2), ("old", 3)):
            pool.release(holder)
            await sig.until(lambda count=count: len(granted) == count)
        assert granted == ["urgent", "old", "new"]

    asyncio.run(scenario())


# ---- urgent and aged normal waiters share the test pool ----------------------

LIMIT = runner_mod.SLOT_WAIT_LIMIT_S


def _grant_order(
    pool: SlotPool,
    waiters: list[tuple[str, dict]],
    grants: int,
    arriving: dict[int, tuple[str, dict]] | None = None,
) -> list[str]:
    """Queue `waiters` behind a holder on a one-slot pool, then release
    `grants` times. `arriving[n]` queues after the n-th grant."""

    async def scenario() -> list[str]:
        sig, granted = Signal(), []
        pool.on_change = sig.poke
        pool.clock = PoolClock()
        pool.resize(1)
        await pool.acquire("holder")
        tasks = [await _queue(pool, sig, sid, granted, **kw) for sid, kw in waiters]
        holder = "holder"
        for n in range(1, grants + 1):
            pool.release(holder)
            await sig.until(lambda n=n: len(granted) == n)
            holder = granted[-1]
            if arriving and n in arriving:
                sid, kw = arriving[n]
                tasks.append(await _queue(pool, sig, sid, granted, **kw))
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return granted

    return asyncio.run(scenario())


def _urgent(sid: str, waited_s: float = 0.0, **kw) -> tuple[str, dict]:
    return sid, {"urgent": True, "waited_s": waited_s, **kw}


def _normal(sid: str, waited_s: float = LIMIT, **kw) -> tuple[str, dict]:
    return sid, {"waited_s": waited_s, **kw}


@pytest.mark.parametrize("base", [0.0, LIMIT + 100], ids=["urgent-fresh", "urgent-aged"])
def test_one_in_four_test_grants_goes_to_an_aged_normal_waiter(tmp_path, base):
    pool = make_runner(tmp_path, SlotGateway())._test_pool
    # queue order differs from wait order; the normal ones waited longest
    waiters = [_normal(f"n{w}", LIMIT + 1000 + w) for w in (1, 3, 2)]
    waiters += [_urgent(f"u{w}", base + w) for w in (2, 7, 4, 1, 6, 3, 5)]
    assert _grant_order(pool, waiters, 8) == [
        "u7", "u6", "u5", "n3", "u4", "u3", "u2", "n2",
    ]  # fmt: skip


def test_without_urgent_waiters_both_pools_grant_in_the_same_order(tmp_path):
    runner = make_runner(tmp_path, SlotGateway())
    waiters = [
        _normal("fresh", 0, project_id="p"),
        _normal("aged", LIMIT + 1, project_id="p"),
        _normal("other", 5, project_id="q"),
        _normal("older", LIMIT + 2, project_id="q"),
    ]
    expected = ["older", "aged", "fresh", "other"]
    assert _grant_order(runner._test_pool, waiters, 4) == expected
    assert _grant_order(runner._model_pool, waiters, 4) == expected


@pytest.mark.parametrize("kw", [{"landing": True}, {"turn": 1.0}], ids=["landing", "turn"])
def test_a_landing_or_restart_waiter_does_not_count_for_the_share(tmp_path, kw):
    pool = make_runner(tmp_path, SlotGateway())._test_pool
    waiters = [_normal("n")] + [_urgent(f"u{i}") for i in range(4)]
    order = _grant_order(pool, waiters, 5, arriving={2: ("first", kw)})
    assert order == ["u0", "u1", "first", "u2", "n"]


def test_an_aged_normal_waiter_at_max_slots_is_skipped_on_its_turn(tmp_path):
    pool = make_runner(tmp_path, SlotGateway())._test_pool

    async def scenario() -> None:
        sig, granted = Signal(), []
        pool.on_change = sig.poke
        pool.clock = PoolClock()
        pool.resize(2)
        await pool.acquire("p1", project_id="p")
        await pool.acquire("holder", project_id="q")
        tasks = [
            await _queue(
                pool, sig, "n", granted, project_id="p", max_slots=1, waited_s=LIMIT
            )
        ]
        for i in range(5):
            sid, kw = _urgent(f"u{i}", project_id="q")
            tasks.append(await _queue(pool, sig, sid, granted, **kw))
        holder = "holder"
        for n in range(1, 5):
            pool.release(holder)
            await sig.until(lambda n=n: len(granted) == n)
            holder = granted[-1]
        assert granted == ["u0", "u1", "u2", "u3"]
        pool.release("p1")  # project p is free again: n goes next
        await sig.until(lambda: len(granted) == 5)
        assert granted[-1] == "n"
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_with_every_urgent_waiter_capped_the_aged_normal_one_is_granted(tmp_path):
    pool = make_runner(tmp_path, SlotGateway())._test_pool

    async def scenario() -> None:
        sig, granted = Signal(), []
        pool.on_change = sig.poke
        pool.clock = PoolClock()
        pool.resize(2)
        await pool.acquire("p1", project_id="p")
        await pool.acquire("holder", project_id="q")
        sid, kw = _urgent("u", project_id="p", max_slots=1)
        capped = await _queue(pool, sig, sid, granted, **kw)
        normal = await _queue(pool, sig, "n", granted, project_id="q", waited_s=LIMIT)
        pool.release("holder")
        await asyncio.wait_for(normal, WAIT)
        assert granted == ["n"] and pool.waiting() == ["u"]
        capped.cancel()
        await asyncio.gather(capped, return_exceptions=True)

    asyncio.run(scenario())


def test_urgent_short_runs_delay_the_normal_turn_at_most_twice(tmp_path):
    pool = make_runner(tmp_path, SlotGateway())._test_pool
    waiters = [_normal("full")] + [_urgent(f"s{i}", short=True) for i in range(7)]
    order = _grant_order(pool, waiters, 6)
    assert order == ["s0", "s1", "s2", "s3", "s4", "full"]


def test_the_model_pool_still_grants_every_aged_normal_waiter_first(tmp_path):
    pool = make_runner(tmp_path, SlotGateway())._model_pool
    waiters = [_urgent("u0", LIMIT - 1), _urgent("u1")]
    waiters += [_normal(f"n{i}") for i in range(5)]
    assert _grant_order(pool, waiters, 7) == ["n0", "n1", "n2", "n3", "n4", "u0", "u1"]


def test_turn_order_ranks_urgent_aged_capped_and_parked_waiters():
    async def scenario() -> None:
        sig, clock, granted = Signal(), PoolClock(), []
        pool = SlotPool("test", 2, sig.poke, clock=clock, aged_normal_every=4)
        await pool.acquire("parked")
        pool.park("parked")
        await pool.acquire("p1", project_id="p")
        await pool.acquire("holder")
        tasks = [
            await _queue(pool, sig, "capped-new", granted, project_id="p", max_slots=1),
            await _queue(pool, sig, "normal", granted),
            await _queue(pool, sig, "urgent", granted, urgent=True),
            await _queue(pool, sig, "aged", granted, waited_s=runner_mod.SLOT_WAIT_LIMIT_S),
            await _queue(
                pool, sig, "capped-old", granted, project_id="p", max_slots=1, waited_s=5
            ),
        ]

        def state():
            records = [(w.story_id, w.parked, w.overtaken) for w in pool._waiters]
            return records, pool.holders(), pool._urgent_run

        before = state()
        assert pool.turn_order() == ["urgent", "aged", "normal", "capped-old", "capped-new"]
        assert state() == before and granted == []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())
