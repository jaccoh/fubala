"""Worker pods: lifecycle events, idle waits per kind, cold start and the
capacity summary (child A of the idle-pod plan). Measurement only."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_pod_executor import SETTINGS, Clock, FakeKube
from test_slots import SlotGateway, add_story, make_runner
from test_stories import create_story

from app import pods
from app.main import create_app
from app.models import Story, StoryEvent, StoryStatus, utcnow
from app.routers import status as status_router
from app.runner import SLOT_WAIT_LIMIT_S, _HeadlessRequeued, _run_verify_command


@pytest.fixture(autouse=True)
def pod_env(monkeypatch):
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    pods._WARNED.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()


def make_executor(kube, events, clock=None, **settings):
    clock = clock or Clock()
    ex = pods.PodExecutor(
        "abc123",
        {**SETTINGS, **settings},
        kube_factory=lambda: kube,
        clock=clock,
        sleep=clock.sleep,
        on_pod_event=lambda kind, data: events.append((kind, data)),
    )
    return ex, clock


@pytest.fixture
def fake_bundle(monkeypatch):
    """A workspace sync that costs `step` seconds of the fake clock."""
    state = {"clock": None, "steps": [1.5]}

    def snapshot_bundle(workspace, story_id, **kw):
        step = state["steps"].pop(0) if len(state["steps"]) > 1 else state["steps"][0]
        state["clock"].now += step
        return b"bundle", "sha1"

    monkeypatch.setattr(pods.workspaces, "snapshot_bundle", snapshot_bundle)
    monkeypatch.setattr(pods.workspaces, "pod_target_ref", lambda workspace, story_id: None)
    return state


def kinds(events):
    return [k for k, _ in events]


# ---- pod events ---------------------------------------------------------------------


def test_pod_events_in_order_with_fields(tmp_path, fake_bundle):
    kube = FakeKube(phases=("Pending", "Pending", "Running"))
    events: list = []
    ex, clock = make_executor(kube, events)
    fake_bundle["clock"] = clock

    ex.sync_workspace(tmp_path)
    ex.close()

    pod = kube.created[0]["metadata"]["name"]
    assert kinds(events) == [
        "pod_created",
        "pod_wait_start",
        "pod_running",
        "pod_wait_end",
        "pod_synced",
        "pod_deleted",
    ]
    by_kind = dict(events)
    assert by_kind["pod_created"] == {"pod": pod}
    assert by_kind["pod_wait_start"] == {"pod": pod, "wait_kind": "pending"}
    assert by_kind["pod_running"] == {"pod": pod, "node": "dev1", "create_to_running_s": 4.0}
    assert by_kind["pod_wait_end"] == {"pod": pod, "wait_kind": "pending", "wait_s": 4.0}
    assert by_kind["pod_synced"] == {"pod": pod, "running_to_synced_s": 1.5, "cold_start_s": 5.5}
    assert by_kind["pod_deleted"] == {"pod": pod, "reason": "close"}


def test_pending_limit_ends_the_wait_before_the_pod_is_deleted(monkeypatch):
    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "example.org/dev")
    kube = FakeKube(phases=("Pending",))
    events: list = []
    ex, _ = make_executor(kube, events, worker_fallback_parallel=0, worker_pending_limit_s=0)

    with pytest.raises(pods.FallbackCapFull):
        ex.prepare()

    assert kinds(events) == ["pod_created", "pod_wait_start", "pod_wait_end", "pod_deleted"]
    assert events[2][1]["wait_kind"] == "pending"
    assert events[3][1]["reason"] == "pending_limit"
    assert kube.deleted == [events[3][1]["pod"]]


def test_cap_full_ends_the_wait_before_the_pod_is_deleted(monkeypatch):
    monkeypatch.setattr(pods, "try_claim_fallback", lambda *a, **kw: False)
    kube = FakeKube(phases=("Pending",), node="stor01")  # the backend node
    events: list = []
    ex, _ = make_executor(kube, events)

    with pytest.raises(pods.FallbackCapFull):
        ex.prepare()

    assert kinds(events) == ["pod_created", "pod_wait_start", "pod_wait_end", "pod_deleted"]
    assert events[3][1]["reason"] == "cap_full"


def test_fallback_reason_carries_the_cause(tmp_path, fake_bundle):
    kube = FakeKube()
    kube.exec_error = RuntimeError("boom")
    events: list = []
    ex, clock = make_executor(kube, events)
    fake_bundle["clock"] = clock

    with pytest.raises(pods.PodUnavailable):
        ex.sync_workspace(tmp_path)

    assert "pod_synced" not in kinds(events)
    assert events[-1][0] == "pod_deleted"
    assert events[-1][1]["reason"] == "fallback:exec"


def test_a_recreated_pod_gets_its_own_cold_start(tmp_path, fake_bundle):
    kube = FakeKube(phases=("Running",))
    events: list = []
    ex, clock = make_executor(kube, events)
    fake_bundle["clock"] = clock
    fake_bundle["steps"] = [1.0, 3.0]

    ex.sync_workspace(tmp_path)
    ex.sync_workspace(tmp_path)  # same pod: no second synced event
    ex._delete_pod()  # no reason given keeps working
    ex.sync_workspace(tmp_path)  # a fresh pod

    synced = [d for k, d in events if k == "pod_synced"]
    assert len(synced) == 2
    assert synced[0]["pod"] != synced[1]["pod"]
    assert synced[0]["cold_start_s"] == 1.0
    assert synced[1]["cold_start_s"] == 3.0
    running = [d for k, d in events if k == "pod_running"]
    assert [d["create_to_running_s"] for d in running] == [0.0, 0.0]
    deleted = [d for k, d in events if k == "pod_deleted"]
    assert deleted[0]["reason"] == "unknown"


def test_a_raising_callback_never_fails_the_run():
    def boom(kind, data):
        raise RuntimeError("callback")

    kube = FakeKube()
    ex = pods.PodExecutor("abc123", SETTINGS, kube_factory=lambda: kube, on_pod_event=boom)
    ex.prepare()
    ex.close()
    assert kube.created and kube.deleted


# ---- slot wraps ---------------------------------------------------------------------


def notes(runner, story_id):
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == story_id).order_by(StoryEvent.id)
        ).all()
    out = [json.loads(r.data) for r in rows if r.kind == "note"]
    return [n for n in out if str(n.get("kind", "")).startswith("pod_")]


def notes_of(runner, story_id, kind):
    with Session(runner.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story_id)).all()
    out = [json.loads(r.data) for r in rows if r.kind == "note"]
    return [n for n in out if n.get("kind") == kind]


def wait_events(runner, story_id):
    return [(n["kind"], n["wait_kind"]) for n in notes(runner, story_id)]


def live_runner(tmp_path, pod_name="p1"):
    runner = make_runner(tmp_path, SlotGateway())
    sid = add_story(runner, "s", StoryStatus.EXECUTING)
    runner._executors[sid] = SimpleNamespace(pod_name=pod_name)
    return runner, sid


def test_slot_wraps_write_start_and_end_with_a_live_pod(tmp_path, monkeypatch):
    runner, sid = live_runner(tmp_path)

    async def gate(story_id):
        return True

    monkeypatch.setattr(runner, "_fallback_gate", gate)

    async def scenario():
        async with runner._model_slot(sid):
            pass
        async with runner._test_slot(sid):
            pass
        async with runner._coder_slot(sid):
            pass

    asyncio.run(scenario())

    assert wait_events(runner, sid) == [
        ("pod_wait_start", "model_slot"),
        ("pod_wait_end", "model_slot"),
        ("pod_wait_start", "test_slot"),
        ("pod_wait_end", "test_slot"),
        ("pod_wait_start", "model_slot"),  # the slot inside _coder_slot
        ("pod_wait_end", "model_slot"),
        ("pod_wait_start", "coder_round"),
        ("pod_wait_end", "coder_round"),
    ]
    for n in notes(runner, sid):
        assert n["pod"] == "p1"
        if n["kind"] == "pod_wait_end":
            assert isinstance(n["wait_s"], float) and n["wait_s"] >= 0


def test_a_cancelled_wait_still_writes_its_end(tmp_path):
    runner, sid = live_runner(tmp_path)

    async def scenario():
        runner._model_pool.resize(1)
        await runner._model_pool.acquire("other")  # the only slot is taken

        async def waiter():
            async with runner._model_slot(sid):
                pass

        task = asyncio.ensure_future(waiter())
        for _ in range(1000):
            if sid in runner._model_pool.waiting():
                break
            await asyncio.sleep(0)
        assert sid in runner._model_pool.waiting()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert wait_events(runner, sid) == [
        ("pod_wait_start", "model_slot"),
        ("pod_wait_end", "model_slot"),
    ]


def test_no_wait_events_while_no_pod_is_alive(tmp_path, monkeypatch):
    """Pod mode: the first model slot of a run is taken before the gate
    creates the pod, and a slot after a mid-run _delete_pod has no pod."""
    runner, sid = live_runner(tmp_path, pod_name=None)
    executor = runner._executors[sid]

    async def gate(story_id):
        executor.pod_name = "p1"  # the gate creates the pod
        return True

    monkeypatch.setattr(runner, "_fallback_gate", gate)

    async def scenario():
        async with runner._coder_slot(sid):
            pass
        executor.pod_name = None  # a mid-run _delete_pod
        async with runner._test_slot(sid):
            pass
        async with runner._model_slot(sid):
            pass

    asyncio.run(scenario())

    # only the round itself: the pre-gate model slot and both later slots are silent
    assert wait_events(runner, sid) == [
        ("pod_wait_start", "coder_round"),
        ("pod_wait_end", "coder_round"),
    ]


def test_in_process_mode_writes_no_wait_events(tmp_path, monkeypatch):
    runner = make_runner(tmp_path, SlotGateway())
    sid = add_story(runner, "s", StoryStatus.EXECUTING)  # no executor registered

    async def gate(story_id):
        return True

    monkeypatch.setattr(runner, "_fallback_gate", gate)

    async def scenario():
        async with runner._coder_slot(sid):
            pass
        async with runner._test_slot(sid):
            pass

    asyncio.run(scenario())
    assert notes(runner, sid) == []


def test_make_executor_writes_pod_events_as_notes(tmp_path, monkeypatch):
    kube = FakeKube()
    pods.set_kube_factory(lambda: kube)
    runner = make_runner(tmp_path, SlotGateway(), run_executor="pod", worker_image="20261102-1")
    sid = add_story(runner, "s", StoryStatus.EXECUTING)

    async def scenario():
        executor = runner._make_executor(sid, asyncio.get_running_loop())
        await asyncio.to_thread(executor.prepare)
        await asyncio.to_thread(executor.close)

    asyncio.run(scenario())

    got = notes(runner, sid)
    assert [n["kind"] for n in got] == [
        "pod_created",
        "pod_wait_start",
        "pod_running",
        "pod_wait_end",
        "pod_deleted",
    ]
    assert {n["pod"] for n in got} == {kube.created[0]["metadata"]["name"]}


# ---- pods that end during a slot wait ----------------------------------------------


class EndingKube(FakeKube):
    """Pods named in `ended` read as that state (None = the pod is gone)."""

    def __init__(self) -> None:
        super().__init__()
        self.ended: dict[str, dict | None] = {}

    def read_pod(self, name):
        if name in self.ended:
            return self.ended[name]
        return super().read_pod(name)


def pod_runner(tmp_path, fake_bundle):
    runner = make_runner(tmp_path, SlotGateway(), test_slots=1)
    sid = add_story(runner, "s", StoryStatus.EXECUTING)
    kube = EndingKube()
    events: list = []
    executor, clock = make_executor(kube, events)
    fake_bundle["clock"] = clock
    executor.prepare()
    runner._executors[sid] = executor
    return runner, sid, kube, executor, clock, events


async def wait_for_slot(pool, slot, sid, while_waiting):
    """Queue `sid` behind another holder, run `while_waiting`, then grant."""
    pool.resize(1)
    await pool.acquire("other")
    task = asyncio.ensure_future(slot())
    for _ in range(1000):
        if sid in pool.waiting():
            break
        await asyncio.sleep(0)
    assert sid in pool.waiting()
    while_waiting()
    pool.release("other")
    await asyncio.wait_for(task, 30)


@pytest.mark.parametrize("state", [{"phase": "Failed", "node": "dev1"}, None])
def test_a_pod_ended_in_the_test_slot_wait_is_replaced_before_the_verify(
    tmp_path, fake_bundle, state
):
    runner, sid, kube, executor, _, events = pod_runner(tmp_path, fake_bundle)
    first = executor.pod_name
    results = []

    async def verify():
        async with runner._test_slot(sid):
            results.append(
                await asyncio.to_thread(
                    _run_verify_command, tmp_path, "true", 600.0, None, sid, executor,
                    allow_local=True,
                )
            )

    asyncio.run(
        wait_for_slot(
            runner._test_pool, verify, sid, lambda: kube.ended.update({first: state})
        )
    )

    assert results[0][0] == 0 and not executor.disabled
    assert len(kube.created) == 2 and executor.pod_name != first
    assert kube.deleted == [first]
    assert [d["reason"] for k, d in events if k == "pod_deleted"] == ["ended_in_wait"]
    with Session(runner.engine) as db:
        assert db.get(Story, sid).status == StoryStatus.EXECUTING


@pytest.mark.parametrize(
    ("waited", "replaced"), [(SLOT_WAIT_LIMIT_S, True), (10.0, False)], ids=["long", "short"]
)
def test_only_a_long_wait_replaces_a_live_pod_with_too_little_time_left(
    tmp_path, fake_bundle, waited, replaced
):
    runner, sid, kube, executor, clock, _ = pod_runner(tmp_path, fake_bundle)
    pool_clock = Clock()
    runner._test_pool.clock = pool_clock
    first = executor.pod_name
    clock.now = pods.pod_deadline(executor.settings) - 60.0

    async def take():
        async with runner._test_slot(sid):
            pass

    asyncio.run(
        wait_for_slot(runner._test_pool, take, sid, lambda: pool_clock.sleep(waited))
    )

    assert kube.deleted == ([first] if replaced else [])
    assert (executor.pod_name is None) == replaced


@pytest.mark.parametrize("passes", [True, False], ids=["replaced", "refused"])
def test_a_pod_ended_in_the_model_slot_wait(tmp_path, fake_bundle, monkeypatch, passes):
    runner, sid, kube, executor, _, _ = pod_runner(tmp_path, fake_bundle)
    first = executor.pod_name
    if not passes:

        async def refuse(story_id):
            return False

        monkeypatch.setattr(runner, "_fallback_gate", refuse)
    entered = []

    async def take():
        async with runner._model_slot(sid):
            entered.append(executor.pod_name)

    scenario = wait_for_slot(
        runner._model_pool, take, sid, lambda: kube.ended.update({first: None})
    )
    if passes:
        asyncio.run(scenario)
        assert len(kube.created) == 2 and entered == [executor.pod_name] != [first]
    else:
        with pytest.raises(_HeadlessRequeued):
            asyncio.run(scenario)
        assert entered == [] and len(kube.created) == 1
    assert runner._model_pool.holders() == []


def test_one_note_per_long_slot_wait(tmp_path):
    runner = make_runner(tmp_path, SlotGateway(), test_slots=1)
    long_id = add_story(runner, "long", StoryStatus.HUMAN_REVIEW)
    short_id = add_story(runner, "short", StoryStatus.HUMAN_REVIEW)
    clock = Clock()
    runner._test_pool.clock = clock

    async def scenario():
        runner._test_pool.resize(1)
        await runner._test_pool.acquire("other")
        tasks = [asyncio.ensure_future(runner._test_pool.acquire(long_id))]
        await asyncio.sleep(0)
        clock.sleep(SLOT_WAIT_LIMIT_S)
        tasks.append(asyncio.ensure_future(runner._test_pool.acquire(short_id)))
        await asyncio.sleep(0)
        assert runner._test_pool.waiting() == [long_id, short_id]
        for _ in range(3):
            await runner._tick(1)
            clock.sleep(5.0)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())

    assert notes_of(runner, long_id, "slot_wait_long") == [
        {
            "kind": "slot_wait_long",
            "wait_kind": "test_slot",
            "wait_s": SLOT_WAIT_LIMIT_S,
            "limit_s": SLOT_WAIT_LIMIT_S,
        }
    ]
    assert notes_of(runner, short_id, "slot_wait_long") == []


# ---- the capacity summary -----------------------------------------------------------


@pytest.fixture
def client(tmp_path, monkeypatch, gateway):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "waits.db"))
    monkeypatch.setattr(pods, "in_cluster", lambda: False)
    with TestClient(create_app(gateway=gateway)) as c:
        yield c


def seed(client, story_id, data, *, kind="note", age_days=0.0):
    with Session(client.app.state.engine) as db:
        db.add(
            StoryEvent(
                story_id=story_id,
                kind=kind,
                data=json.dumps(data),
                created_at=utcnow().replace(tzinfo=None) - timedelta(days=age_days),
            )
        )
        db.commit()


def test_capacity_idle_waits_summary(client):
    sid = create_story(client, title="a")["id"]
    for wait_s in (10, 20, 30, 40):
        seed(
            client,
            sid,
            {"kind": "pod_wait_end", "pod": "p", "wait_kind": "model_slot", "wait_s": wait_s},
        )
    seed(
        client, sid, {"kind": "pod_wait_end", "pod": "p", "wait_kind": "test_slot", "wait_s": 3600}
    )
    for cold in (5, 15, 25):
        seed(client, sid, {"kind": "pod_synced", "pod": "p", "cold_start_s": cold})
    # excluded: older than 7 days, other note kinds, starts, and non-note events
    seed(
        client, sid, {"kind": "pod_wait_end", "wait_kind": "model_slot", "wait_s": 999}, age_days=8
    )
    seed(client, sid, {"kind": "pod_synced", "cold_start_s": 999}, age_days=8)
    seed(client, sid, {"kind": "proc_cleanup", "wait_kind": "model_slot", "wait_s": 999})
    seed(client, sid, {"kind": "pod_wait_start", "pod": "p", "wait_kind": "pending"})
    seed(
        client, sid, {"kind": "pod_wait_end", "wait_kind": "pending", "wait_s": 999}, kind="status"
    )

    res = client.get("/api/v1/status/capacity")

    assert res.status_code == 200
    assert res.json()["idle_waits"] == {
        "model_slot": {"count": 4, "p50_s": 20.0, "p95_s": 40.0, "idle_pod_hours": 0.0278},
        "test_slot": {"count": 1, "p50_s": 3600.0, "p95_s": 3600.0, "idle_pod_hours": 1.0},
        "cold_start": {"count": 3, "p50_s": 15.0, "p95_s": 25.0},
    }


def test_capacity_idle_waits_unreadable_still_answers_200(client, monkeypatch):
    def boom(db):
        raise RuntimeError("db gone")

    monkeypatch.setattr(status_router, "idle_waits", boom)

    res = client.get("/api/v1/status/capacity")

    assert res.status_code == 200
    assert res.json()["idle_waits"] == "unreadable: db gone"
