"""Worker pods step 5: the cap on coder runs on the backend's own node."""

from __future__ import annotations

import asyncio
import json

import pytest
from sqlmodel import select
from test_pod_executor import FakeKube
from test_proc_groups import _make_runner

from app import pods, settings_store
from app.db import session_scope
from app.models import Story, StoryEvent, StoryNote, StoryStatus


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
                runner_mod._run_verify_command, tmp_path, "true", 5, None, "s3", ex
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
    _add_story(r, "u1", StoryPriority.URGENT)
    r._devnode_wait_since["u1"] = utcnow()
    assert _gate(r) is False
    assert not kube.created


def test_earlier_urgent_waiter_wins_between_two(tmp_path, monkeypatch):
    from datetime import timedelta

    from app.models import StoryPriority, utcnow

    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    _add_story(r, "u1", StoryPriority.URGENT)
    _add_story(r, "u2", StoryPriority.URGENT)
    now = utcnow()
    r._devnode_wait_since["u1"] = now
    r._devnode_wait_since["u2"] = now + timedelta(seconds=30)
    assert r._urgent_fallback_waiter_ahead("u2") is True
    assert r._urgent_fallback_waiter_ahead("u1") is False


def test_stale_urgent_entry_does_not_block(tmp_path, monkeypatch):
    from app.models import StoryPriority, utcnow

    r = _setup(tmp_path, monkeypatch, FakeKube(node="dev1"))
    _add_story(r, "u1", StoryPriority.URGENT, status=StoryStatus.FAILED)
    r._devnode_wait_since["u1"] = utcnow()
    assert r._urgent_fallback_waiter_ahead("s3") is False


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
