"""A story whose test slot is granted while its pod cannot be made parks: it
keeps its status and place, holds no slot, and nobody behind it takes the freed
pod room first."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC
from sqlmodel import Session, select
from test_pod_executor import SETTINGS, FakeKube
from test_restart_recovery import second_runner
from test_slots import (
    WAIT,
    SlotGateway,
    add_story,
    coder_settings,
    drain,
    launch_coders,
    make_runner,
    status_of,
)

from app import headless as headless_exec
from app import pods, review_evidence, workspaces
from app import runner as runner_mod
from app.models import Project, Story, StoryEvent, StoryPriority, StoryStatus

GREEN = (0, "1 passed in 0.01s\n", "")


@pytest.fixture(autouse=True)
def pod_env(monkeypatch):
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setattr(pods, "preflight", lambda image: None)
    monkeypatch.setattr(runner_mod, "POD_ROOM_POLL_S", 0.01, raising=False)
    monkeypatch.setattr(runner_mod, "FALLBACK_WAIT_SECONDS", 0.01)
    pods._WARNED.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()
    pods._FALLBACK_HELD.clear()


class RoomKube(FakeKube):
    """A namespace with room for `room` pods."""

    def __init__(self, room: int = 0) -> None:
        super().__init__()
        self.room = room
        self.ended: set[str] = set()
        self.exec_result = GREEN
        self.create_gate: threading.Event | None = None
        self.creating = threading.Event()

    def live(self) -> list[str]:
        names = [body["metadata"]["name"] for body in self.created]
        return [n for n in names if n not in self.deleted]

    def read_resource_quota(self, name):
        return {"hard": {"pods": str(self.room)}, "used": {"pods": str(len(self.live()))}}

    def create_pod(self, body):
        if self.create_gate is not None:
            self.creating.set()
            assert self.create_gate.wait(WAIT)
        super().create_pod(body)

    def read_pod(self, name):
        if name in self.ended:
            return {"phase": "Failed", "node": "dev1"}
        return super().read_pod(name)


def executor(runner, sid: str, kube: RoomKube, **settings) -> pods.PodExecutor:
    ex = pods.PodExecutor(sid, {**SETTINGS, **settings}, kube_factory=lambda: kube)
    runner._executors[sid] = ex
    return ex


async def until(cond) -> None:
    deadline = time.monotonic() + WAIT
    while not cond():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.005)


def parked(runner, *sids: str):
    pool = runner._test_pool
    return lambda: all(s in pool.waiting() and s not in pool.holders() for s in sids)


def events(runner, sid: str) -> list[tuple[str, dict]]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid).order_by(StoryEvent.id)
        ).all()
    return [(r.kind, json.loads(r.data)) for r in rows]


def room_notes(runner, sid: str) -> list[str]:
    return [
        d["message"]
        for k, d in events(runner, sid)
        if k == "note" and d.get("kind") == "pod_note"
    ]


def requeues(runner, sid: str) -> list[dict]:
    return [d for k, d in events(runner, sid) if k == "status" and d.get("to") == "queued"]


def setup(tmp_path, *, slots: int = 1, **settings):
    base = coder_settings(tmp_path, **{"verify_command": "pytest -q", **settings})
    runner = make_runner(tmp_path, SlotGateway(), test_slots=slots, **base)
    runner._test_pool.resize(slots)
    return runner, Path(base["project_root"])


def story(runner, root: Path, title: str, status=StoryStatus.EXECUTING, **fields):
    sid = add_story(runner, title, status, **fields)
    wt, base, _ = workspaces.create(str(root), sid)
    with Session(runner.engine) as db:
        db.get(Story, sid).base_ref = base
        db.commit()
    runner._running.add(sid)
    return sid, Path(wt)


async def no_round(prompt: str) -> None:
    raise AssertionError("no coder round may run")


async def use(runner, sid: str, ex, order: list, **kw) -> None:
    """One whole test-slot use; the pod is closed afterwards."""
    async with runner._test_slot(sid, executor=ex, **kw):
        assert ex.pod_name is not None
        order.append(sid)
        await asyncio.to_thread(ex.close)


# ---- the call sites ----------------------------------------------------------


def _verify_stage(runner, root, sid, wt):
    return runner._verify_and_fix(sid, str(root), wt, no_round, "t", MINIMAL_SPEC)


def _turn_cap(runner, root, sid, wt):
    (wt / "feature.py").write_text("x = 1\n")
    return runner._turn_cap_verify(sid, str(root), wt, "cap")


def _evidence(runner, root, sid, wt):
    (wt / "feature.py").write_text("x = 1\n")
    (wt / "test_feature.py").write_text("def test_x():\n    pass\n")
    ledger = review_evidence.Ledger(changed_tests=["test_feature.py"])
    entry = {
        "path": "feature.py",
        "line": 1,
        "original": "x = 1",
        "replacement": "x = 2",
        "tests": ["test_feature.py"],
    }

    async def run():
        await runner._review_evidence(
            sid,
            ledger,
            [entry],
            worktree=wt,
            project_root=str(root),
            test_command="pytest -q",
            deny_globs=(),
            budget=60.0,
            settings={},
        )
        assert len(ledger.mutations) == 1

    return run()


@pytest.mark.parametrize(
    ("call", "status"),
    [
        (_verify_stage, StoryStatus.EXECUTING),
        (_turn_cap, StoryStatus.EXECUTING),
        (_evidence, StoryStatus.AI_REVIEW),
    ],
    ids=["pipeline verify", "turn cap", "review mutations"],
)
def test_a_full_quota_at_the_grant_parks_the_story(tmp_path, call, status):
    runner, root = setup(tmp_path)
    sid, wt = story(runner, root, "a", status)
    other = add_story(runner, "with pod", StoryStatus.EXECUTING)
    kube = RoomKube(room=1)
    executor(runner, sid, kube)
    other_ex = executor(runner, other, kube)

    async def scenario() -> None:
        await asyncio.to_thread(other_ex.prepare)  # takes the only pod room
        task = asyncio.create_task(call(runner, root, sid, wt))
        await until(parked(runner, sid))
        assert status_of(runner, sid) == status
        # a later waiter with a live pod uses the slot meanwhile
        async with runner._test_slot(other, executor=other_ex):
            assert runner._test_pool.holders() == [other]
            assert runner._test_pool.waiting() == [sid]
        assert not task.done()
        await asyncio.to_thread(other_ex.close)  # room
        await asyncio.wait_for(task, WAIT)

    asyncio.run(scenario())

    assert status_of(runner, sid) == status
    assert requeues(runner, sid) == []
    assert len(room_notes(runner, sid)) == 1
    assert "namespace quota full (pods 1/1)" in room_notes(runner, sid)[0]
    assert runner._test_pool.holders() == [] == runner._test_pool.waiting()


def test_the_in_round_suite_parks_without_a_new_coder_round(tmp_path, monkeypatch):
    kube = RoomKube(room=1)
    pods.set_kube_factory(lambda: kube)
    runner, _root = setup(tmp_path, run_executor="pod", worker_image="t1")
    sid = add_story(
        runner, "suite", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    rounds: list[bool] = []  # True: the round got the test result

    def run_headless(self, prompt, config, on_event, *, workspace, **kw):
        tested = "=== TEST RESULT ===" in prompt
        rounds.append(tested)
        if not tested:
            (Path(workspace) / "feature.py").write_text("x = 1\n")
        return headless_exec.HeadlessOutcome(
            outcome="ok" if tested else "run_tests",
            num_turns=1,
            duration_ms=1,
            session_id="sid",
            config_dir=str(tmp_path),
        )

    async def no_review(story_id: str) -> None:
        return None

    monkeypatch.setattr(pods.PodExecutor, "run_headless", run_headless)
    monkeypatch.setattr(runner, "_run_code_review", no_review)

    async def scenario() -> None:
        await runner._test_pool.acquire("holder")
        launch_coders(runner, [sid])
        await until(lambda: sid in runner._test_pool.waiting())
        kube.ended.update(kube.live())  # its pod ends during the wait
        kube.room = 0
        runner._test_pool.release("holder")
        await until(lambda: room_notes(runner, sid) and parked(runner, sid)())
        assert status_of(runner, sid) == StoryStatus.EXECUTING
        assert rounds == [False]
        kube.room = 1
        await drain(runner)

    asyncio.run(scenario())

    # the session died with its pod: the same round goes on in the new one
    assert rounds == [False, True]
    assert requeues(runner, sid) == []


@pytest.mark.parametrize("when", ["before the slot", "by the attempt in the slot"])
def test_a_disabled_executor_with_cap_0_still_requeues(tmp_path, when):
    runner, root = setup(tmp_path)
    sid, wt = story(runner, root, "a")
    kube = RoomKube(room=1)
    ex = executor(runner, sid, kube, worker_fallback_parallel=0)
    if when == "before the slot":
        ex.disabled = True
    else:
        kube.create_error = RuntimeError("403")

    with pytest.raises(runner_mod._HeadlessRequeued):
        asyncio.run(_verify_stage(runner, root, sid, wt))

    assert ex.disabled and room_notes(runner, sid) == []
    assert status_of(runner, sid) == StoryStatus.QUEUED
    assert runner._test_pool.holders() == [] == runner._test_pool.waiting()


# ---- the line for pod room ---------------------------------------------------


@pytest.mark.parametrize("case", ["no pod", "pod ended in the wait", "short", "max_slots"])
def test_a_later_waiter_never_takes_the_room_of_a_parked_one(
    tmp_path, monkeypatch, case
):
    # A looks again only when the test says so: room appears before its poll
    monkeypatch.setattr(runner_mod, "POD_ROOM_POLL_S", 0.3)
    slots = 2 if case == "max_slots" else 1
    runner, _root = setup(tmp_path, slots=slots)
    fields = {}
    if case == "max_slots":
        with Session(runner.engine) as db:
            project = Project(name="p", root=str(tmp_path), max_slots=1)
            db.add(project)
            db.commit()
            fields = {"project_id": project.id}
    a = add_story(runner, "a", StoryStatus.EXECUTING, **fields)
    b = add_story(runner, "b", StoryStatus.EXECUTING, **fields)
    kube = RoomKube(room=0)
    a_ex, b_ex = executor(runner, a, kube), executor(runner, b, kube)
    order: list[str] = []

    async def scenario() -> None:
        kw = {"short": case == "short"}
        if case == "pod ended in the wait":
            kube.room = 1
            await asyncio.to_thread(b_ex.prepare)
            for i in range(slots):
                await runner._test_pool.acquire(f"x{i}")
            first = asyncio.create_task(use(runner, a, a_ex, order))
            await until(lambda: a in runner._test_pool.waiting())
            second = asyncio.create_task(use(runner, b, b_ex, order))
            await until(lambda: b in runner._test_pool.waiting())
            kube.ended.update(kube.live())
            # A parks on the full quota; B's grant drops its pod and frees it
            runner._test_pool.release("x0")
        else:
            first = asyncio.create_task(use(runner, a, a_ex, order))
            await until(parked(runner, a))
            kube.room = 1
            second = asyncio.create_task(use(runner, b, b_ex, order, **kw))
        await until(lambda: room_notes(runner, b) and parked(runner, b)())
        assert room_notes(runner, b) == [f"waiting for pod room: behind parked story {a}"]
        assert b_ex.pod_name is None
        await asyncio.wait_for(asyncio.gather(first, second), WAIT)

    asyncio.run(scenario())

    assert order == [a, b]


def test_an_urgent_newcomer_tries_before_a_normal_parked_story(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "POD_ROOM_POLL_S", 0.3)
    runner, _root = setup(tmp_path)
    a = add_story(runner, "a", StoryStatus.EXECUTING)
    b = add_story(runner, "b", StoryStatus.EXECUTING, priority=StoryPriority.URGENT)
    kube = RoomKube(room=0)
    a_ex, b_ex = executor(runner, a, kube), executor(runner, b, kube)
    order: list[str] = []

    async def scenario() -> None:
        first = asyncio.create_task(use(runner, a, a_ex, order))
        await until(parked(runner, a))
        kube.room = 1
        await asyncio.wait_for(use(runner, b, b_ex, order), WAIT)
        await asyncio.wait_for(first, WAIT)

    asyncio.run(scenario())

    assert order == [b, a]


def test_a_parked_story_at_its_cap_does_not_block_another_project(tmp_path):
    runner, _root = setup(tmp_path, slots=2)
    ids = []
    with Session(runner.engine) as db:
        for name in ("p", "q"):
            project = Project(name=name, root=str(tmp_path / name), max_slots=1)
            db.add(project)
            db.commit()
            ids.append(project.id)
    a = add_story(runner, "a", StoryStatus.EXECUTING, project_id=ids[0])
    c = add_story(runner, "c", StoryStatus.EXECUTING, project_id=ids[1])
    kube = RoomKube(room=0)
    a_ex, c_ex = executor(runner, a, kube), executor(runner, c, kube)
    order: list[str] = []

    async def scenario() -> None:
        first = asyncio.create_task(use(runner, a, a_ex, order))
        await until(parked(runner, a))
        await runner._test_pool.acquire("h", project_id=ids[0], max_slots=1)
        second = asyncio.create_task(use(runner, c, c_ex, order))
        await until(parked(runner, c))
        kube.room = 1
        await asyncio.wait_for(second, WAIT)
        assert order == [c]
        runner._test_pool.release("h")
        await asyncio.wait_for(first, WAIT)

    asyncio.run(scenario())

    assert order == [c, a]


# ---- cancel, drain, watchdog --------------------------------------------------


@pytest.mark.parametrize("when", ["sleeping", "mid-create"])
def test_cancel_while_parked_leaves_nothing_behind(tmp_path, when):
    runner, _root = setup(tmp_path)
    a = add_story(runner, "a", StoryStatus.EXECUTING)
    kube = RoomKube(room=0)
    ex = executor(runner, a, kube)

    async def scenario() -> None:
        task = asyncio.create_task(use(runner, a, ex, []))
        runner._tasks[a] = task
        await until(parked(runner, a))
        if when == "mid-create":
            kube.create_gate = threading.Event()
            kube.room = 1
            await until(kube.creating.is_set)
        await runner.cancel(a)
        with pytest.raises(asyncio.CancelledError):
            await task
        if kube.create_gate is not None:
            kube.create_gate.set()
            await until(lambda: kube.created and not kube.live())

    asyncio.run(scenario())

    assert runner._test_pool.holders() == [] == runner._test_pool.waiting()
    assert kube.live() == [] and a not in pods._LIVE


def test_drain_keeps_the_order_and_the_restart_runs_no_coder_round(tmp_path, monkeypatch):
    kube = RoomKube(room=2)
    pods.set_kube_factory(lambda: kube)
    old, _root = setup(tmp_path, run_executor="verify", worker_image="t1")
    sids = [
        add_story(old, t, StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless")
        for t in ("first", "second")
    ]
    rounds: list[str] = []

    def code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        rounds.append(story_id)
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        return headless_exec.HeadlessOutcome(outcome="ok", num_turns=1, duration_ms=1)

    async def no_review(story_id: str) -> None:
        return None

    monkeypatch.setattr(headless_exec, "run_code_stage", code_stage)

    async def scenario() -> None:
        await old._test_pool.acquire("holder")
        for n, sid in enumerate(sids, 1):
            launch_coders(old, [sid])
            await until(lambda n=n: len(old._test_pool.waiting()) == n)
        kube.ended.update(kube.live())
        kube.room = 0
        old._test_pool.release("holder")
        await until(lambda: parked(old, *sids)())
        created = len(kube.created)
        await old.drain(0.1)
        kube.room = 2
        await asyncio.sleep(0.1)  # many polls: a draining runner makes no pod
        assert len(kube.created) == created
        tasks = list(old._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert old._test_pool.waiting() == []

        turns = [
            d["test_turn"]
            for sid in sids
            for k, d in events(old, sid)
            if k == "note" and d.get("kind") == "interrupted"
        ]
        assert turns == [0, 1]

        new = second_runner(old, SlotGateway())
        monkeypatch.setattr(new, "_run_code_review", no_review)
        new._mark_resumed_orphans()
        launch_coders(new, sids)
        await drain(new)

    asyncio.run(scenario())

    assert rounds == sids
    assert all(requeues(old, sid) == [] for sid in sids)
    assert all(any(k == "verify" for k, _ in events(old, sid)) for sid in sids)


def test_a_long_parked_wait_is_not_cancelled_by_the_watchdog(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "WATCHDOG_TIMEOUT", 0.2)
    runner, _root = setup(tmp_path)
    a = add_story(runner, "a", StoryStatus.EXECUTING)
    kube = RoomKube(room=0)
    ex = executor(runner, a, kube)
    order: list[str] = []

    async def scenario() -> None:
        runner._running.add(a)
        task = asyncio.create_task(use(runner, a, ex, order))
        runner._tasks[a] = task
        await until(parked(runner, a))
        for _ in range(8):
            await asyncio.sleep(0.05)
            runner._stamp_slot_waiters()
            await runner._watchdog_sweep()
        assert not task.done()
        kube.room = 1
        await asyncio.wait_for(task, WAIT)

    asyncio.run(scenario())

    assert order == [a]
