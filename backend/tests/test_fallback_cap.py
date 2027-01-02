"""Worker pods step 5: the cap on coder runs on the backend's own node."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from sqlmodel import select
from test_pod_executor import FakeKube
from test_proc_groups import _make_runner

from app import pods, review_freeze, settings_store
from app.db import session_scope
from app.models import (
    Project,
    ProviderModel,
    Story,
    StoryEvent,
    StoryNote,
    StoryPriority,
    StoryStatus,
    utcnow,
)
from app.runner import SLOT_WAIT_LIMIT_S, StoryRunner, queued_pickup_order


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setattr(pods, "preflight", lambda image: None)
    pods._FALLBACK_HELD.clear()
    pods._WARNED.clear()
    yield
    pods._FALLBACK_HELD.clear()
    pods._LIVE.clear()
    pods.set_kube_factory(None)


def _setup(tmp_path, monkeypatch, kube, mode="verify"):
    r = _make_runner(tmp_path)
    settings_store.save_settings(r.engine, {"run_executor": mode, "worker_image": "t1"})
    monkeypatch.setattr(pods, "_kube_factory", lambda: kube)
    with session_scope(r.engine) as db:
        db.add(Story(id="s3", title="t", status=StoryStatus.IN_PROGRESS))
    return r


def _state(r):
    with session_scope(r.engine) as db:
        story = db.get(Story, "s3")
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == "s3")).all()
        events = [
            json.loads(e.data)
            for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == "s3")).all()
        ]
        return story.status, [n.body for n in notes], events


def _gate(r, with_executor=True):
    async def scenario():
        if with_executor:
            ex = r._make_executor("s3", asyncio.get_running_loop())
            r._executors["s3"] = ex
        return await r._fallback_gate("s3")

    return asyncio.run(scenario())


def test_third_run_on_backend_node_is_requeued(tmp_path, monkeypatch):
    kube = FakeKube(node="stor01")
    r = _setup(tmp_path, monkeypatch, kube)
    pods._FALLBACK_HELD.update({"s1", "s2"})
    assert _gate(r) is False
    status, notes, events = _state(r)
    assert status == StoryStatus.QUEUED
    assert len(notes) == 1
    assert notes[0].startswith("waiting for a dev-node slot since ")
    assert events[-1]["note"] == "waiting: dev node full or absent, fallback cap 2"
    assert events[-1]["fallback_cap_wait"] is True
    assert "s3" in r._backoff
    assert len(kube.deleted) == 1
    assert "s3" not in pods._FALLBACK_HELD


def test_repeated_wait_adds_one_note(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="stor01"))
    pods._FALLBACK_HELD.update({"s1", "s2"})
    _gate(r)
    with session_scope(r.engine) as db:
        db.get(Story, "s3").status = StoryStatus.IN_PROGRESS
        db.add(StoryEvent(story_id="s3", kind="status", data="{}"))
    _gate(r)
    assert len(_state(r)[1]) == 1


def test_dev_node_starts_and_claims_nothing(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    pods._FALLBACK_HELD.update({"s1", "s2"})
    assert _gate(r) is True
    assert pods._FALLBACK_HELD == {"s1", "s2"}
    assert _state(r)[0] == StoryStatus.IN_PROGRESS


def test_restart_counts_listed_pods():
    kube = FakeKube(
        listed=[
            {"name": "a", "story": "s1", "node": "stor01", "phase": "Running"},
            {"name": "b", "story": "s2", "node": "stor01", "phase": "Pending"},
            {"name": "c", "story": "s4", "node": "stor01", "phase": "Succeeded"},
            {"name": "d", "story": "s5", "node": "dev1", "phase": "Running"},
        ]
    )
    assert pods.try_claim_fallback("s3", 2, kube) is False
    assert pods.try_claim_fallback("s1", 2, kube) is True  # own id not counted


def test_pod_and_held_claim_of_same_story_count_once():
    kube = FakeKube(listed=[{"name": "a", "story": "s1", "node": "stor01", "phase": "Running"}])
    pods._FALLBACK_HELD.add("s1")
    assert pods.try_claim_fallback("s3", 2, kube) is True


def test_listing_failure_counts_held_only():
    class Broken(FakeKube):
        def list_pods(self, label_selector):
            raise RuntimeError("api down")

    assert pods.try_claim_fallback("s3", 2, Broken()) is True


def test_in_process_runs_count(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube(), mode="in_process")
    pods._FALLBACK_HELD.update({"s1", "s2"})
    assert _gate(r) is False
    assert _state(r)[0] == StoryStatus.QUEUED


def test_no_node_name_keeps_old_behaviour(tmp_path, monkeypatch):
    monkeypatch.delenv("NODE_NAME")
    r = _setup(tmp_path, monkeypatch, FakeKube(), mode="in_process")
    pods._FALLBACK_HELD.update({"s1", "s2"})
    assert _gate(r) is True


def _cap0(r, mode="pod"):
    settings_store.save_settings(r.engine, {"run_executor": mode, "worker_fallback_parallel": 0})


def _no_local(monkeypatch):
    from app import procs
    from app.providers import claude_code as cc

    def boom(*a, **k):
        raise AssertionError("ran locally with fallback cap 0")

    monkeypatch.setattr(procs, "LocalExecutor", boom)
    monkeypatch.setattr(cc, "run_cli_agent", boom)


def test_defaults_and_helpers(monkeypatch):
    assert settings_store.DEFAULTS["worker_fallback_parallel"] == 2
    assert pods.fallback_cap({}) == 2
    assert pods.fallback_cap({"worker_fallback_parallel": None}) == 2
    assert pods.fallback_cap({"worker_fallback_parallel": 0}) == 0
    assert pods.local_fallback_disabled({"worker_fallback_parallel": 0}) is True
    assert pods.local_fallback_disabled({"worker_fallback_parallel": 1}) is False
    monkeypatch.delenv("NODE_NAME")
    assert pods.local_fallback_disabled({"worker_fallback_parallel": 0}) is False


def test_cap0_pending_dev_node_requeues_without_local_run(tmp_path, monkeypatch):
    _no_local(monkeypatch)
    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "dev")
    r = _setup(tmp_path, monkeypatch, FakeKube(phases=("Pending",)), mode="pod")
    _cap0(r)
    settings_store.save_settings(r.engine, {"worker_pending_limit_s": 0})
    assert _gate(r) is False
    status, notes, _ = _state(r)
    assert status == StoryStatus.QUEUED
    assert notes[0].startswith("waiting for a dev-node slot since ")


def test_cap0_pod_on_backend_node_is_requeued_and_deleted(tmp_path, monkeypatch):
    kube = FakeKube(node="stor01")
    r = _setup(tmp_path, monkeypatch, kube, mode="pod")
    _cap0(r)
    assert not pods._FALLBACK_HELD
    assert _gate(r) is False
    assert _state(r)[0] == StoryStatus.QUEUED
    assert len(kube.deleted) == 1


def test_cap0_without_node_name_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("NODE_NAME")
    r = _setup(tmp_path, monkeypatch, FakeKube(), mode="in_process")
    settings_store.save_settings(r.engine, {"worker_fallback_parallel": 0})
    assert _gate(r, with_executor=False) is True


def test_cap0_verify_command_never_runs_locally(tmp_path, monkeypatch):
    from app import runner as runner_mod

    _no_local(monkeypatch)
    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "dev")
    r = _setup(tmp_path, monkeypatch, FakeKube(phases=("Pending",)), mode="pod")
    _cap0(r)
    settings_store.save_settings(r.engine, {"worker_pending_limit_s": 0})

    async def scenario():
        ex = r._make_executor("s3", asyncio.get_running_loop())
        with pytest.raises(pods.FallbackCapFull):
            await asyncio.to_thread(
                runner_mod._run_verify_command, tmp_path, "true", 5, None, "s3", ex,
                allow_local=True,
            )

    asyncio.run(scenario())


def test_cap0_pending_past_limit_deletes_and_requeues_once(tmp_path, monkeypatch):
    from test_pod_executor import Clock

    _no_local(monkeypatch)
    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "dev")
    kube = FakeKube(phases=("Pending",))
    r = _setup(tmp_path, monkeypatch, kube, mode="pod")
    _cap0(r)
    settings_store.save_settings(r.engine, {"worker_pending_limit_s": 1800})
    clock = Clock()
    lines: list[str] = []

    async def scenario():
        ex = pods.build_executor(
            "pod", "s3", settings_store.load_settings(r.engine),
            story_log=lines.append, kube_factory=lambda: kube,
            clock=clock, sleep=clock.sleep,
        )  # fmt: skip
        r._executors["s3"] = ex
        return await r._fallback_gate("s3")

    assert asyncio.run(scenario()) is False
    assert clock.now >= 1800
    assert len(kube.deleted) == 1
    assert len(lines) >= 5
    status, notes, _ = _state(r)
    assert status == StoryStatus.QUEUED
    assert len(notes) == 1


def _set_in_flight(r):
    with session_scope(r.engine) as db:
        db.get(Story, "s3").status = StoryStatus.IN_PROGRESS


def test_put_backs_keep_queued_at(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    r = _setup(tmp_path, monkeypatch, FakeKube())
    old = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    def queued_at():
        with session_scope(r.engine) as db:
            at = db.get(Story, "s3").queued_at
            return at.replace(tzinfo=UTC) if at else None

    with session_scope(r.engine) as db:
        db.get(Story, "s3").queued_at = old
    r._requeue_fallback_wait("s3", 2)
    assert _state(r)[0] == StoryStatus.QUEUED
    assert queued_at() == old

    _set_in_flight(r)
    ex = r._make_executor("s3", asyncio.new_event_loop())
    r._executors["s3"] = ex
    r._running.add("s3")
    assert r._requeue_pod_lost("s3", "gone", ex) is True
    assert _state(r)[0] == StoryStatus.QUEUED
    assert queued_at() == old


def test_ten_full_gates_one_wait_note_then_one_end_note(tmp_path, monkeypatch):
    kube = FakeKube(node="stor01")
    r = _setup(tmp_path, monkeypatch, kube)
    pods._FALLBACK_HELD.update({"s1", "s2"})
    for _ in range(10):
        _set_in_flight(r)
        assert _gate(r) is False
    notes = _state(r)[1]
    assert len([n for n in notes if n.startswith("waiting for a dev-node slot since")]) == 1
    assert not [n for n in notes if n.startswith("got a dev-node slot")]

    kube.node = "dev1"
    _set_in_flight(r)
    assert _gate(r) is True
    _set_in_flight(r)
    assert _gate(r) is True
    notes = _state(r)[1]
    assert len([n for n in notes if n.startswith("got a dev-node slot after")]) == 1
    assert len(notes) == 2


def _required_executor(r, kube, clock, calls):
    return pods.build_executor(
        "pod", "s3", settings_store.load_settings(r.engine),
        kube_factory=lambda: kube, clock=clock, sleep=clock.sleep,
        on_devnode_wait=calls.append,
    )  # fmt: skip


def test_short_pending_gives_no_wait_note(tmp_path, monkeypatch):
    from test_pod_executor import Clock

    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "dev")
    kube = FakeKube(phases=("Pending",) * 10 + ("Running",), node="")
    r = _setup(tmp_path, monkeypatch, kube, mode="pod")
    _cap0(r)
    clock = Clock()
    calls: list[bool] = []
    ex = _required_executor(r, kube, clock, calls)
    r._executors["s3"] = ex
    ex.prepare()
    assert clock.now < 60
    assert calls == []
    assert not [n for n in _state(r)[1] if n.startswith("waiting for a dev-node slot")]


def test_required_mode_callback_true_once_then_false_at_running(tmp_path, monkeypatch):
    from test_pod_executor import Clock

    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "dev")
    kube = FakeKube(phases=("Pending",) * 40 + ("Running",), node="")
    r = _setup(tmp_path, monkeypatch, kube, mode="pod")
    _cap0(r)
    clock = Clock()
    calls: list[bool] = []
    ex = _required_executor(r, kube, clock, calls)
    orig = kube.read_pod

    def read_pod(name):
        state = orig(name)
        if state["phase"] == "Running":
            state["node"] = "dev1"
        return state

    kube.read_pod = read_pod
    ex.prepare()
    assert clock.now >= 60
    assert calls == [True, False]


# ---- silent re-pickups inside a dev-node wait -------------------------------


def _tick_setup(tmp_path, monkeypatch):
    kube = FakeKube(node="stor01")
    r = _make_runner(tmp_path)
    r.registry.seed_if_empty()
    settings_store.save_settings(r.engine, {"run_executor": "pod", "worker_image": "t1"})
    monkeypatch.setattr(pods, "_kube_factory", lambda: kube)
    with session_scope(r.engine) as db:
        db.add(Story(id="s3", title="t", status=StoryStatus.QUEUED, model="echo/dev"))
    pods._FALLBACK_HELD.update({"s1", "s2"})
    outcome: list[bool] = []

    async def fake_run(story_id):
        try:
            r._executors[story_id] = r._make_executor(story_id, asyncio.get_running_loop())
            outcome.append(await r._fallback_gate(story_id))
        finally:
            r._discard_run(story_id)

    monkeypatch.setattr(r, "_run_story", fake_run)
    return r, kube, outcome


async def _tick_once(r):
    r._backoff.clear()
    await r._tick(1)
    tasks = list(r._tasks.values())
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _status_events(r):
    return [e for e in _state(r)[2] if "from" in e and "to" in e]


def test_ten_ticks_in_a_wait_add_no_status_events(tmp_path, monkeypatch):
    r, kube, outcome = _tick_setup(tmp_path, monkeypatch)

    async def scenario():
        await _tick_once(r)
        first = _status_events(r)
        with session_scope(r.engine) as db:
            s = db.get(Story, "s3")
            before = (s.queued_at, s.updated_at)
        for _ in range(10):
            await _tick_once(r)
        with session_scope(r.engine) as db:
            s = db.get(Story, "s3")
            assert (s.queued_at, s.updated_at) == before
        assert _status_events(r) == first
        assert [(e["from"], e["to"]) for e in first] == [
            ("queued", "in_progress"),
            ("in_progress", "queued"),
        ]
        notes = _state(r)[1]
        assert len([n for n in notes if n.startswith("waiting for a dev-node slot")]) == 1
        assert _state(r)[0] == StoryStatus.QUEUED
        assert not r._silent_pickup

        pods._FALLBACK_HELD.clear()
        kube.node = "dev1"
        await _tick_once(r)
        events = _status_events(r)
        assert len(events) == len(first) + 1
        assert (events[-1]["from"], events[-1]["to"]) == ("queued", "in_progress")
        assert _state(r)[0] == StoryStatus.IN_PROGRESS
        notes = _state(r)[1]
        assert len([n for n in notes if n.startswith("got a dev-node slot after")]) == 1

    asyncio.run(scenario())


def test_silent_run_that_never_reaches_the_gate_is_cleaned_up(tmp_path, monkeypatch):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)

    async def no_gate(story_id):
        r._discard_run(story_id)

    async def scenario():
        await _tick_once(r)  # first pickup + put-back: a wait has started
        monkeypatch.setattr(r, "_run_story", no_gate)
        await _tick_once(r)
        assert not r._silent_pickup
        assert "s3" not in r._devnode_wait_since
        n = len(_status_events(r))
        await _tick_once(r)  # plain, recorded pickup again
        assert len(_status_events(r)) == n + 1

    asyncio.run(scenario())


def test_commit_pickup_refuses_a_moved_story(tmp_path, monkeypatch):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)
    r._silent_pickup.add("s3")
    with session_scope(r.engine) as db:
        db.get(Story, "s3").status = StoryStatus.FAILED
    assert r._commit_pickup("s3") is False
    assert not r._silent_pickup
    assert r._commit_pickup("s3") is True  # not silent: nothing to do


# ---- stage guards: silent QUEUED passes, plain QUEUED is refused ------------


class _Passed(Exception):
    """Raised by the probe once a stage guard let the run through."""


def _guard_setup(tmp_path, monkeypatch):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)
    settings_store.save_settings(
        r.engine, {"write_tools_enabled": True, "project_root": str(tmp_path)}
    )
    with session_scope(r.engine) as db:
        db.get(Story, "s3").spec = "do the thing"
    reached: list[str] = []

    async def probe(project_id, story_id, root):
        reached.append(story_id)
        raise _Passed

    monkeypatch.setattr(r, "_sync_push_root_async", probe)
    return r, reached


async def _enter_stage(r, stage):
    try:
        await getattr(r, stage)("s3")
    except _Passed:
        return True
    return False


def _status_writes(r):
    return [e for e in _status_events(r)]


@pytest.mark.parametrize("stage", ["_generate_spec", "_execute_story"])
def test_stage_guard_refuses_plain_queued_story(tmp_path, monkeypatch, stage):
    r, reached = _guard_setup(tmp_path, monkeypatch)
    assert asyncio.run(_enter_stage(r, stage)) is False
    assert reached == []
    assert _state(r)[0] == StoryStatus.QUEUED
    assert _status_writes(r) == []


@pytest.mark.parametrize("stage", ["_generate_spec", "_execute_story"])
def test_stage_guard_passes_silent_queued_story(tmp_path, monkeypatch, stage):
    r, reached = _guard_setup(tmp_path, monkeypatch)
    r._silent_pickup.add("s3")
    assert asyncio.run(_enter_stage(r, stage)) is True
    assert reached == ["s3"]


@pytest.mark.parametrize("stage", ["_generate_spec", "_execute_story"])
def test_stage_guard_refuses_again_after_a_refused_commit(tmp_path, monkeypatch, stage):
    r, reached = _guard_setup(tmp_path, monkeypatch)
    r._silent_pickup.add("s3")
    with session_scope(r.engine) as db:
        db.get(Story, "s3").status = StoryStatus.FAILED
    assert r._commit_pickup("s3") is False
    with session_scope(r.engine) as db:
        db.get(Story, "s3").status = StoryStatus.QUEUED  # back in the queue, plain
    assert asyncio.run(_enter_stage(r, stage)) is False
    assert reached == []


# ---- urgent waiters go first -------------------------------------------------


def _add_story(r, story_id, priority, status=StoryStatus.QUEUED, queued_at=None):
    from datetime import timedelta

    from app.models import utcnow

    with session_scope(r.engine) as db:
        db.add(
            Story(
                id=story_id, title="t", status=status, model="echo/dev",
                priority=priority, queued_at=(queued_at or utcnow()) + timedelta(0),
            )
        )


def _status_of(r, story_id):
    with session_scope(r.engine) as db:
        return db.get(Story, story_id).status


def test_urgent_waiter_gets_the_freed_claim_before_a_later_normal_story(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.models import StoryPriority, utcnow

    r, kube, _ = _tick_setup(tmp_path, monkeypatch)
    settings_store.save_settings(
        r.engine,
        {"run_executor": "pod", "worker_image": "t1", "worker_fallback_parallel": 1},
    )
    with session_scope(r.engine) as db:
        db.delete(db.get(Story, "s3"))
    pods._FALLBACK_HELD.clear()
    pods._FALLBACK_HELD.add("s1")
    now = utcnow()
    _add_story(r, "u1", StoryPriority.URGENT, queued_at=now)

    async def tick():
        await r._tick(1)
        tasks = list(r._tasks.values())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def scenario():
        await tick()
        assert _status_of(r, "u1") == StoryStatus.QUEUED
        assert "u1" in r._devnode_wait_since
        _add_story(r, "n1", StoryPriority.NORMAL, queued_at=now + timedelta(seconds=5))
        pods._FALLBACK_HELD.clear()
        await tick()
        assert _status_of(r, "n1") == StoryStatus.QUEUED
        assert "n1" not in pods._FALLBACK_HELD
        r._backoff.pop("u1", None)
        await tick()
        assert _status_of(r, "u1") == StoryStatus.IN_PROGRESS
        assert "u1" not in r._devnode_wait_since
        r._backoff.pop("n1", None)
        settings_store.save_settings(r.engine, {"worker_fallback_parallel": 2})
        await tick()
        assert _status_of(r, "n1") == StoryStatus.IN_PROGRESS

    asyncio.run(scenario())


def test_cap0_normal_story_yields_to_an_urgent_waiter(tmp_path, monkeypatch):
    from app.models import StoryPriority, utcnow

    kube = FakeKube(node="dev1")
    r = _setup(tmp_path, monkeypatch, kube)
    _cap0(r)
    r.registry.seed_if_empty()
    _add_story(r, "u1", StoryPriority.URGENT)
    r._devnode_wait_since["u1"] = utcnow()
    assert _gate(r) is False
    assert not kube.created


def test_earlier_urgent_waiter_wins_between_two(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.models import StoryPriority, utcnow

    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    _add_story(r, "u1", StoryPriority.URGENT)
    _add_story(r, "u2", StoryPriority.URGENT)
    now = utcnow()
    r._devnode_wait_since["u1"] = now
    r._devnode_wait_since["u2"] = now + timedelta(seconds=30)
    assert r._urgent_fallback_waiter_ahead("u2") == "u1"
    assert r._urgent_fallback_waiter_ahead("u1") is None


def test_stale_urgent_entry_does_not_block(tmp_path, monkeypatch):
    from app.models import StoryPriority, utcnow

    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    _add_story(r, "u1", StoryPriority.URGENT, status=StoryStatus.FAILED)
    r._devnode_wait_since["u1"] = utcnow()
    assert r._urgent_fallback_waiter_ahead("s3") is None


def _waiter_setup(tmp_path, monkeypatch):
    """An urgent queued story u1 with a wait entry, on a registry with echo."""
    from app.models import StoryPriority, utcnow

    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    _add_story(r, "u1", StoryPriority.URGENT)
    r._devnode_wait_since["u1"] = utcnow()
    return r


def _block(r, monkeypatch, how):
    from datetime import timedelta

    from app import review_freeze
    from app.models import Project, utcnow

    later = utcnow() + timedelta(hours=1)
    with session_scope(r.engine) as db:
        story = db.get(Story, "u1")
        if how == "dependency":
            story.depends_on = json.dumps(["s3"])
        elif how == "disabled project":
            db.add(Project(id="p1", name="p", root="/tmp", enabled=False))
            story.project_id = "p1"
        db.add(story)
    if how == "provider hold":
        # headless: the hold gates its spec stage too
        with session_scope(r.engine) as db:
            db.get(Story, "u1").execution = "headless"
        r._provider_holds["echo"] = (later, "limit")
    elif how == "model hold":
        r._provider_holds["echo/dev"] = (later, "limit")
    elif how == "freeze":
        monkeypatch.setattr(
            review_freeze, "is_frozen", lambda db, s, cycles=None: s.id == "u1"
        )


@pytest.mark.parametrize(
    "how", ["dependency", "provider hold", "model hold", "disabled project", "freeze"]
)
def test_blocked_urgent_waiter_holds_nobody(tmp_path, monkeypatch, how):
    from datetime import timedelta

    from app.models import StoryPriority

    r = _waiter_setup(tmp_path, monkeypatch)
    _add_story(r, "u2", StoryPriority.URGENT)
    r._devnode_wait_since["u2"] = r._devnode_wait_since["u1"] + timedelta(seconds=30)
    # u2 on its own model, so a hold on echo/dev leaves it runnable
    with session_scope(r.engine) as db:
        db.add(ProviderModel(provider_id="echo", model_id="other"))
        db.get(Story, "u2").model = "echo/other"
    assert r._urgent_fallback_waiter_ahead("s3") == "u1"
    assert r._urgent_fallback_waiter_ahead("u2") == "u1"
    _block(r, monkeypatch, how)

    def snapshot():
        with session_scope(r.engine) as db:
            s = db.get(Story, "u1")
            events = db.exec(select(StoryEvent).where(StoryEvent.story_id == "u1")).all()
            return s.status, s.model, len(events)

    before = snapshot()
    assert r._urgent_fallback_waiter_ahead("u2") is None
    assert r._urgent_fallback_waiter_ahead("s3") == "u2"  # u1 skipped
    r._devnode_wait_since.pop("u2")
    assert r._urgent_fallback_waiter_ahead("s3") is None
    assert snapshot() == before


def test_runnable_urgent_waiter_in_backoff_still_goes_first(tmp_path, monkeypatch):
    r = _waiter_setup(tmp_path, monkeypatch)
    r._backoff["u1"] = (float("inf"), 0)
    assert r._urgent_fallback_waiter_ahead("s3") == "u1"
    assert _gate(r) is False
    _, notes, events = _state(r)
    assert notes == ["waiting behind urgent story u1"]
    assert events[-1]["note"] == "waiting behind urgent story u1"
    assert events[-1]["fallback_cap_wait"] is True


def test_tick_prunes_entries_of_stories_that_left_the_wait(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.models import StoryPriority, utcnow

    r = _waiter_setup(tmp_path, monkeypatch)
    for story_id, status in [
        ("unqueued", StoryStatus.BACKLOG),
        ("cancelled", StoryStatus.FAILED),
        ("blocked", StoryStatus.QUEUED),
        ("running", StoryStatus.IN_PROGRESS),
    ]:
        _add_story(r, story_id, StoryPriority.NORMAL, status=status)
        r._devnode_wait_since[story_id] = utcnow()
        r._devnode_wait_reason[story_id] = "cap"
    with session_scope(r.engine) as db:
        db.get(Story, "blocked").depends_on = json.dumps(["s3"])
    r._running.update({"running", "s3"})
    r._provider_holds["echo"] = (utcnow() + timedelta(hours=1), "limit")
    r._provider_holds["echo/dev"] = r._provider_holds["echo"]
    asyncio.run(r._tick(1))
    assert set(r._devnode_wait_since) == {"u1", "running"}
    assert set(r._devnode_wait_reason) == {"running"}


def test_silent_put_back_notes_a_changed_reason_once(tmp_path, monkeypatch):
    from app.models import StoryPriority

    r = _waiter_setup(tmp_path, monkeypatch)
    _add_story(r, "n1", StoryPriority.NORMAL)

    def put_back(**kwargs):
        r._silent_pickup.add("n1")
        r._requeue_fallback_wait("n1", 0, **kwargs)

    def trace():
        with session_scope(r.engine) as db:
            s = db.get(Story, "n1")
            notes = db.exec(select(StoryNote).where(StoryNote.story_id == "n1")).all()
            events = db.exec(select(StoryEvent).where(StoryEvent.story_id == "n1")).all()
            return (
                (s.status, s.queued_at, s.updated_at),
                [n.body for n in notes],
                [(e.kind, json.loads(e.data)) for e in events],
            )

    put_back()
    story, notes, events = trace()
    for _ in range(2):
        put_back(waiting_for="u1")
    changed = trace()
    assert changed[0] == story
    text = "waiting behind urgent story u1"
    assert changed[1] == [*notes, text]
    assert changed[2] == [*events, ("note", {"note": text, "feedback": False})]
    for _ in range(10):
        put_back(waiting_for="u1")
    assert trace() == changed


def test_execute_story_writes_the_worktree_note_on_change_only(tmp_path, monkeypatch):
    import os

    from headless_helpers import install_fake_claude
    from test_event_loop_responsiveness import (
        _make_worktree,
        apply_settings,
        init_repo,
        make_client,
    )

    from app import workspaces

    repo = init_repo(tmp_path)
    client = make_client(tmp_path, monkeypatch)
    bindir = install_fake_claude(tmp_path, "script")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    with client:
        # race: the live runner's orphan pickup took the forced `executing` story between calls
        client.portal.call(client.app.state.story_runner.stop)
        apply_settings(client, tmp_path, verify_command="false")
        client.patch("/api/v1/settings", json={"default_model": "echo/dev"})
        story_id = client.post(
            "/api/v1/stories", json={"title": "t", "execution": "headless"}
        ).json()["id"]
        runner = client.app.state.story_runner
        engine = client.app.state.engine
        ws = _make_worktree(repo, story_id)
        base = ["base1"]
        monkeypatch.setattr(
            workspaces, "create", lambda *a, **k: (ws, base[0], False)
        )
        with session_scope(engine) as db:
            story = db.get(Story, story_id)
            story.status = StoryStatus.EXECUTING
            story.spec = "## Goal\ndo the thing\n"
            db.add(story)

        def worktree_notes():
            with session_scope(engine) as db:
                evs = db.exec(
                    select(StoryEvent).where(
                        StoryEvent.story_id == story_id, StoryEvent.kind == "note"
                    )
                ).all()
                return [json.loads(e.data) for e in evs if '"worktree"' in e.data]

        class _Past(Exception):
            pass

        def stop_after_note(*a, **k):
            # the session with both notes has committed by now: end the round here
            raise _Past

        monkeypatch.setattr(runner, "_stage_refs", stop_after_note)

        async def run_once():
            with pytest.raises(_Past):
                await runner._execute_story(story_id)

        async def scenario():
            await run_once()
            assert len(worktree_notes()) == 1
            await run_once()
            assert len(worktree_notes()) == 1
            with session_scope(engine) as db:
                story = db.get(Story, story_id)
                story.base_ref = "deadbeef"
                db.add(story)
            base[0] = "base2"
            await run_once()
            return worktree_notes()

        notes = asyncio.run(scenario())
        assert [n["base"] for n in notes] == ["base1", "base2"]


# ---- the start wait limit ----------------------------------------------------


def _clock(r, story_id, ago_s):
    """Set the start clock `ago_s` seconds back and return it as stored."""
    with session_scope(r.engine) as db:
        db.get(Story, story_id).startable_since = utcnow() - timedelta(seconds=ago_s)
    return _since(r, story_id)


def _since(r, story_id):
    with session_scope(r.engine) as db:
        return db.get(Story, story_id).startable_since


@pytest.mark.parametrize("past", [True, False], ids=["past-the-limit", "below-the-limit"])
def test_pod_gate_normal_and_urgent_around_the_limit(tmp_path, monkeypatch, past):
    r = _waiter_setup(tmp_path, monkeypatch)  # u1: urgent, waiting for a slot
    ago = SLOT_WAIT_LIMIT_S + (1 if past else -60)
    _clock(r, "s3", ago)
    assert _gate(r) is past  # the normal caller
    assert (_since(r, "s3") is None) is past  # a passed gate clears the clock


@pytest.mark.parametrize("past", [True, False], ids=["past-the-limit", "below-the-limit"])
def test_pod_gate_urgent_caller_yields_only_to_an_aged_story(tmp_path, monkeypatch, past):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    with session_scope(r.engine) as db:
        db.get(Story, "s3").priority = StoryPriority.URGENT
    _add_story(r, "n1", StoryPriority.NORMAL)
    since = _clock(r, "n1", SLOT_WAIT_LIMIT_S + (1 if past else -60))
    assert _gate(r) is not past
    if past:
        note = "waiting behind story n1, past the start wait limit"
        assert _state(r)[1] == [note]
        assert _state(r)[2][-1]["note"] == note
    assert _since(r, "n1") == since


def test_older_of_two_aged_stories_goes_first(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    _add_story(r, "old", StoryPriority.NORMAL)
    _add_story(r, "new", StoryPriority.NORMAL)
    _clock(r, "old", SLOT_WAIT_LIMIT_S + 100)
    _clock(r, "new", SLOT_WAIT_LIMIT_S + 10)
    assert r._aged_waiter_ahead("new") == ("old", True)
    assert r._aged_waiter_ahead("old") == (None, True)
    assert r._aged_waiter_ahead("s3") == ("old", False)


def test_callers_own_slot_does_not_count_against_its_project_cap(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    _add_story(r, "old", StoryPriority.NORMAL)
    with session_scope(r.engine) as db:
        db.add(Project(id="p1", name="p", root="/tmp", max_slots=1))
        db.get(Story, "s3").project_id = "p1"
        db.get(Story, "old").project_id = "p1"
    _clock(r, "old", SLOT_WAIT_LIMIT_S + 100)
    _clock(r, "s3", SLOT_WAIT_LIMIT_S + 10)
    r._model_pool._holders.append(("s3", "p1"))
    assert r._aged_waiter_ahead("s3") == ("old", True)
    assert _gate(r) is False
    assert _state(r)[1] == ["waiting behind story old, past the start wait limit"]


def test_an_aged_urgent_story_goes_before_an_older_aged_normal_one(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    _add_story(r, "old", StoryPriority.NORMAL)
    _add_story(r, "u", StoryPriority.URGENT)
    _clock(r, "old", SLOT_WAIT_LIMIT_S + 100)
    _clock(r, "u", SLOT_WAIT_LIMIT_S + 10)
    assert r._aged_waiter_ahead("old") == ("u", True)
    assert r._aged_waiter_ahead("u") == (None, True)
    _clock(r, "s3", SLOT_WAIT_LIMIT_S + 100)  # an aged normal caller
    assert _gate(r) is False
    assert _state(r)[1] == ["waiting behind story u, past the start wait limit"]


@pytest.mark.parametrize("how", ["dependency", "disabled project", "freeze", "project cap"])
@pytest.mark.parametrize("why", ["aged", "restart turn"])
def test_blocked_or_capped_aged_story_holds_nobody(tmp_path, monkeypatch, how, why):
    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    r.registry.seed_if_empty()
    _add_story(r, "u1", StoryPriority.NORMAL)
    if why == "aged":
        _clock(r, "u1", SLOT_WAIT_LIMIT_S + 1)
    else:
        with session_scope(r.engine) as db:
            db.get(Story, "u1").resumed_turn = utcnow()
    if how == "project cap":
        with session_scope(r.engine) as db:
            db.add(Project(id="p1", name="p", root="/tmp", max_slots=1))
            db.get(Story, "u1").project_id = "p1"
        # the waiter's own slot does not count against its cap
        r._model_pool._holders.append(("u1", "p1"))
        assert r._aged_waiter_ahead("s3") == ("u1", False)
        r._model_pool._holders.append(("other", "p1"))
    else:
        assert r._aged_waiter_ahead("s3") == ("u1", False)
        _block(r, monkeypatch, how)
    assert r._aged_waiter_ahead("s3") == (None, False)
    assert _gate(r) is True


def test_put_backs_and_a_restart_keep_the_start_clock(tmp_path, monkeypatch):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)
    since = _clock(r, "s3", SLOT_WAIT_LIMIT_S + 100)

    async def scenario():
        for _ in range(3):
            await _tick_once(r)
        assert _state(r)[0] == StoryStatus.QUEUED
        assert _since(r, "s3") == since
        assert _status_events(r) == []  # picked up silently

        restarted = StoryRunner(r.engine, r.gateway, registry=r.registry)
        monkeypatch.setattr(restarted, "_run_story", r._run_story)
        _add_story(restarted, "u1", StoryPriority.URGENT)
        with session_scope(r.engine) as db:
            assert [s.id for s in queued_pickup_order(db)] == ["s3", "u1"]
        assert restarted._aged_waiter_ahead("u1") == ("s3", False)
        await restarted._tick(1)
        await asyncio.gather(*restarted._tasks.values(), return_exceptions=True)
        assert _since(restarted, "s3") == since

    asyncio.run(scenario())
    notes = [e for e in _state(r)[2] if e.get("kind") == "start_wait_long"]
    assert len(notes) == 1  # across the retries and the restart
    assert notes[0]["limit_s"] == SLOT_WAIT_LIMIT_S
    assert notes[0]["wait_s"] >= SLOT_WAIT_LIMIT_S
    assert notes[0]["since"].startswith(since.isoformat()[:19])


def test_malformed_note_rows_do_not_stop_the_start_wait_note(tmp_path, monkeypatch):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)
    _clock(r, "s3", SLOT_WAIT_LIMIT_S + 100)
    with session_scope(r.engine) as db:
        for data in ("not json", "", "[]"):
            db.add(StoryEvent(story_id="s3", kind="note", data=data))

    # the second runner has an empty memory, so it asks the events
    for runner in (r, StoryRunner(r.engine, r.gateway, registry=r.registry)):
        with session_scope(r.engine) as db:
            runner._note_long_start_waits(db, [db.get(Story, "s3")])

    with session_scope(r.engine) as db:
        rows = db.exec(select(StoryEvent.data).where(StoryEvent.story_id == "s3")).all()
    assert sum("start_wait_long" in row for row in rows) == 1


def test_aged_silent_run_that_ends_before_the_gate_is_recorded_next(tmp_path, monkeypatch):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)
    _clock(r, "s3", SLOT_WAIT_LIMIT_S + 1)

    async def no_gate(story_id):
        r._discard_run(story_id)

    monkeypatch.setattr(r, "_run_story", no_gate)

    async def scenario():
        await _tick_once(r)
        assert _status_events(r) == []
        await _tick_once(r)
        assert [(e["from"], e["to"]) for e in _status_events(r)] == [("queued", "in_progress")]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "how", ["dependency", "disabled project", "freeze", "provider hold", "no model"]
)
def test_tick_resets_the_start_clock_of_a_blocked_story(tmp_path, monkeypatch, how):
    r, _kube, _ = _tick_setup(tmp_path, monkeypatch)
    old = _clock(r, "s3", SLOT_WAIT_LIMIT_S + 1)
    with session_scope(r.engine) as db:
        db.add(Story(id="dep", title="d", status=StoryStatus.BACKLOG))
        db.add(Project(id="p1", name="p", root="/tmp", enabled=how != "disabled project"))
        story = db.get(Story, "s3")
        story.project_id = "p1"
        if how == "dependency":
            story.depends_on = json.dumps(["dep"])
        if how == "provider hold":
            story.execution = "headless"
    with monkeypatch.context() as m:
        if how == "freeze":
            m.setattr(review_freeze, "is_frozen", lambda db, s, cycles=None: s.id == "s3")
        if how == "provider hold":
            r._provider_holds["echo"] = (utcnow() + timedelta(hours=1), "limit")
        if how == "no model":
            m.setattr(r, "_resolve_pickup_model", lambda story: (None, None, "none"))
        asyncio.run(_tick_once(r))
    assert _since(r, "s3") is None

    r._provider_holds.clear()
    with session_scope(r.engine) as db:
        db.get(Story, "s3").depends_on = "[]"
        db.get(Project, "p1").enabled = True
    asyncio.run(_tick_once(r))
    assert _since(r, "s3") > old + timedelta(seconds=SLOT_WAIT_LIMIT_S)  # from zero
