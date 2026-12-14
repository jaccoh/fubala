"""Post-merge check: the debounced in-process run and its recording."""

import asyncio
import json
import logging
import subprocess
import time
from datetime import timedelta

import pytest
from sqlmodel import Session, create_engine, select

from app import workspaces
from app.db import init_db, session_scope
from app.models import PostMergeRun, Project, Story, StoryEvent, StoryStatus, utcnow
from app.runner import StoryRunner
from app.settings_store import save_settings


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "f.txt").write_text("x\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c0")
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pm.db'}", connect_args={"check_same_thread": False}
    )
    init_db(engine)
    with session_scope(engine) as db:
        project = Project(name="p", root=str(root), post_merge_command="true")
        db.add(project)
        db.flush()
        pid = project.id
    runner = StoryRunner(engine, gateway=None, registry=None)  # type: ignore[arg-type]
    return runner, engine, root, pid


def add_story(engine, pid, state="pending"):
    with session_scope(engine) as db:
        story = Story(title="s", project_id=pid, status=StoryStatus.DONE, post_merge_state=state)
        db.add(story)
        db.flush()
        return story.id


def set_command(engine, pid, command, **fields):
    with session_scope(engine) as db:
        project = db.get(Project, pid)
        project.post_merge_command = command
        for k, v in fields.items():
            setattr(project, k, v)
        db.add(project)


def rows(engine):
    with Session(engine) as db:
        return list(db.exec(select(PostMergeRun).order_by(PostMergeRun.started_at)).all())


def state(engine, sid):
    with Session(engine) as db:
        return db.get(Story, sid).post_merge_state


async def drain(runner):
    while runner._postmerge_tasks:
        await asyncio.gather(*list(runner._postmerge_tasks.values()))


def test_green_run_records_and_clears(env):
    runner, engine, root, pid = env
    ids = [add_story(engine, pid) for _ in range(3)]
    before = git(root, "rev-list", "--all")
    branches = git(root, "branch", "--list")

    async def go():
        await runner._tick(model_slots=1)
        await drain(runner)

    asyncio.run(go())
    (row,) = rows(engine)
    assert row.status == "green" and row.exit_code == 0
    assert row.head_sha == git(root, "rev-parse", "HEAD").strip()
    assert row.finished_at is not None and row.output_tail is not None
    assert all(state(engine, i) is None for i in ids)
    assert git(root, "rev-list", "--all") == before
    assert git(root, "branch", "--list") == branches
    assert not workspaces.postmerge_worktree_path(str(root), pid).exists()


def test_red_then_green_clears_red(env):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    set_command(engine, pid, "echo boom; exit 3")

    async def go():
        runner._start_post_merge_runs()
        await drain(runner)

    asyncio.run(go())
    (row,) = rows(engine)
    assert (row.status, row.exit_code) == ("red", 3)
    assert "boom" in row.output_tail
    assert state(engine, sid) == "red"

    set_command(engine, pid, "true")
    new = add_story(engine, pid)
    asyncio.run(go())
    assert [r.status for r in rows(engine)] == ["red", "green"]
    assert state(engine, sid) is None and state(engine, new) is None


def test_red_run_redacts_secret_in_output_tail(env):
    runner, engine, root, pid = env
    add_story(engine, pid)
    token = "ghp_" + "A" * 36
    set_command(engine, pid, f"echo {token}; exit 1")

    async def go():
        runner._start_post_merge_runs()
        await drain(runner)

    asyncio.run(go())
    (row,) = rows(engine)
    assert row.status == "red"
    assert token not in row.output_tail
    assert "[REDACTED" in row.output_tail


def story_events(engine, sid, kind):
    with Session(engine) as db:
        return [
            json.loads(e.data)
            for e in db.exec(
                select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == kind)
            ).all()
        ]


def pm_notes(engine, sid):
    return [d for d in story_events(engine, sid, "note") if d.get("post_merge")]


def run_once(runner):
    async def go():
        runner._start_post_merge_runs()
        await drain(runner)

    asyncio.run(go())


def test_red_run_writes_note_and_event_per_story(env):
    runner, engine, root, pid = env
    ids = [add_story(engine, pid) for _ in range(2)]
    set_command(engine, pid, "echo boom; exit 3")
    run_once(runner)
    (row,) = rows(engine)
    for sid in ids:
        (note,) = pm_notes(engine, sid)
        assert note["result"] == "red" and note["exit_code"] == 3
        assert note["run_id"] == row.id and note["head_sha"] == row.head_sha
        assert "boom" in note["output_tail"]
        (ev,) = story_events(engine, sid, "post_merge_red")
        assert ev == {"run_id": row.id, "head_sha": row.head_sha, "reason": "boom"}


def test_green_run_writes_note_without_event(env):
    runner, engine, root, pid = env
    ids = [add_story(engine, pid) for _ in range(2)]
    run_once(runner)
    for sid in ids:
        (note,) = pm_notes(engine, sid)
        assert note["result"] == "green" and note["exit_code"] == 0
        assert story_events(engine, sid, "post_merge_red") == []


def test_second_red_run_adds_second_note_and_event(env):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    set_command(engine, pid, "exit 1")
    run_once(runner)
    with session_scope(engine) as db:  # landed again since the first red run
        db.add(
            Story(title="n", project_id=pid, status=StoryStatus.DONE, post_merge_state="pending")
        )
    run_once(runner)
    runs = rows(engine)
    assert len(runs) == 2
    assert [n["run_id"] for n in pm_notes(engine, sid)] == [r.id for r in runs]
    assert [e["run_id"] for e in story_events(engine, sid, "post_merge_red")] == [
        r.id for r in runs
    ]
    assert story_events(engine, sid, "post_merge_red")[0]["reason"] == "exit 1"


def test_follow_up_run_and_slots(env):
    runner, engine, root, pid = env
    first = add_story(engine, pid)
    set_command(engine, pid, "sleep 1")
    seen = {}

    async def go():
        runner._start_post_merge_runs()
        runner._start_post_merge_runs()  # same project: still one task
        task = runner._postmerge_tasks[pid]
        deadline = time.monotonic() + 10
        while True:
            await asyncio.sleep(0.02)
            if runner._test_pool.holders():
                break
            if task.done():
                pytest.fail("post-merge run finished before it was seen holding the test slot")
            if time.monotonic() > deadline:
                held = runner._test_pool.holders()
                pytest.fail(f"no test-slot holder within 10 s; holders={held}")
        seen["test"] = runner._test_pool.holders()
        seen["model"] = runner._model_pool.holders()
        late = add_story(engine, pid)
        runner._start_post_merge_runs()
        assert runner._postmerge_tasks[pid] is task
        await drain(runner)
        assert state(engine, late) == "pending"
        runner._start_post_merge_runs()
        await drain(runner)
        return late

    late = asyncio.run(go())
    assert seen["test"] == [f"postmerge:{pid}"] and seen["model"] == []
    assert len(rows(engine)) == 2
    assert state(engine, first) is None and state(engine, late) is None


def test_timeout_is_red(env):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    set_command(engine, pid, "sleep 30")
    save_settings(engine, {"verify_timeout": 1})

    async def go():
        runner._start_post_merge_runs()
        await drain(runner)

    start = time.monotonic()
    asyncio.run(go())
    assert time.monotonic() - start < 15
    assert rows(engine)[0].status == "red"
    assert state(engine, sid) == "red"


def test_tick_returns_while_command_runs(env):
    runner, engine, root, pid = env
    add_story(engine, pid)
    set_command(engine, pid, "sleep 5")
    beats = []

    async def go():
        start = time.monotonic()
        await runner._tick(model_slots=1)
        took = time.monotonic() - start
        task = runner._postmerge_tasks[pid]
        for _ in range(5):  # the loop stays responsive
            await asyncio.sleep(0.05)
            beats.append(1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return took

    assert asyncio.run(go()) < 1.0
    assert len(beats) == 5
    assert not workspaces.postmerge_worktree_path(str(root), pid).exists()


@pytest.mark.parametrize("fields", [{"post_merge_command": " "}, {"merge_train": True}])
def test_inactive_project_gets_no_run(env, fields):
    runner, engine, root, pid = env
    add_story(engine, pid)
    with session_scope(engine) as db:
        project = db.get(Project, pid)
        for k, v in fields.items():
            setattr(project, k, v)
        db.add(project)

    async def go():
        await runner._tick(model_slots=1)
        assert not runner._postmerge_tasks

    asyncio.run(go())
    assert rows(engine) == []


def test_unresolvable_head_logs_once_and_writes_no_row(env, monkeypatch, caplog):
    runner, engine, root, pid = env
    add_story(engine, pid)
    monkeypatch.setattr(workspaces, "default_branch_head", lambda *a, **k: None)
    caplog.set_level(logging.INFO)

    async def go():
        for _ in range(3):
            await runner._tick(model_slots=1)
            await drain(runner)

    asyncio.run(go())
    assert rows(engine) == []
    assert len([r for r in caplog.records if "head unresolved" in r.getMessage()]) == 1


def add_run(engine, pid, head, status, started):
    with session_scope(engine) as db:
        db.add(PostMergeRun(project_id=pid, head_sha=head, status=status, started_at=started))


def heads(env, monkeypatch):
    """Two commits A (old) and B (HEAD); a counting fake default_branch_head
    and a fake monotonic clock in app.runner."""
    runner, engine, root, pid = env
    a = git(root, "rev-parse", "HEAD").strip()
    (root / "g.txt").write_text("y\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c1")
    b = git(root, "rev-parse", "HEAD").strip()
    box = {"head": b, "calls": 0, "now": 1000.0}

    def fake_head(*args, **kwargs):
        box["calls"] += 1
        return box["head"]

    class Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def monotonic(self):
            return box["now"]

    monkeypatch.setattr(workspaces, "default_branch_head", fake_head)
    monkeypatch.setattr("app.runner.time", Clock())
    return a, b, box


def tick_once(runner):
    async def go():
        await runner._tick(model_slots=1)
        await drain(runner)

    asyncio.run(go())


def test_recheck_red_head_moved_starts_run(env, monkeypatch):
    runner, engine, root, pid = env
    a, b, box = heads(env, monkeypatch)
    add_run(engine, pid, a, "red", utcnow() - timedelta(minutes=5))
    sid = add_story(engine, pid, state="red")
    tick_once(runner)
    new = [r for r in rows(engine) if r.head_sha == b]
    assert len(new) == 1 and new[0].status == "green"
    assert len(rows(engine)) == 2
    assert state(engine, sid) == "red"  # a (b)-run covers no stories


def test_recheck_same_head_or_green_starts_nothing(env, monkeypatch):
    runner, engine, root, pid = env
    a, b, box = heads(env, monkeypatch)
    add_run(engine, pid, b, "red", utcnow())
    box["head"] = b
    tick_once(runner)
    assert len(rows(engine)) == 1
    add_run(engine, pid, a, "green", utcnow() + timedelta(minutes=1))
    box["now"] += 100
    tick_once(runner)
    assert len(rows(engine)) == 2


def test_recheck_polls_at_most_once_per_60s(env, monkeypatch):
    runner, engine, root, pid = env
    a, b, box = heads(env, monkeypatch)
    add_run(engine, pid, b, "red", utcnow())
    tick_once(runner)
    tick_once(runner)
    assert box["calls"] == 1
    box["now"] += 61
    tick_once(runner)
    assert box["calls"] == 2


def test_recheck_ignores_interrupted_rows(env, monkeypatch):
    runner, engine, root, pid = env
    a, b, box = heads(env, monkeypatch)
    now = utcnow()
    add_run(engine, pid, a, "red", now - timedelta(minutes=5))
    add_run(engine, pid, b, "interrupted", now - timedelta(minutes=1))
    tick_once(runner)
    assert [r.status for r in rows(engine)] == ["red", "interrupted", "green"]


def test_recheck_not_with_pending_story_or_task(env, monkeypatch):
    runner, engine, root, pid = env
    a, b, box = heads(env, monkeypatch)
    add_run(engine, pid, a, "red", utcnow() - timedelta(minutes=5))
    add_story(engine, pid)
    tick_once(runner)
    assert len(rows(engine)) == 2 and box["calls"] == 1  # only trigger (a) ran

    async def go():
        runner._postmerge_tasks[pid] = asyncio.create_task(asyncio.sleep(10))
        runner._start_post_merge_runs()
        runner._postmerge_tasks.pop(pid).cancel()
        await drain(runner)

    box["now"] += 100
    add_run(engine, pid, a, "red", utcnow() + timedelta(minutes=1))
    asyncio.run(go())
    assert len(rows(engine)) == 3  # the added row only; an in-flight task blocks the re-run


def test_story_landing_during_head_resolution_stays_pending(env, monkeypatch):
    runner, engine, root, pid = env
    a = git(root, "rev-parse", "HEAD").strip()
    early = add_story(engine, pid)
    box = {}

    def fake_head(*args, **kwargs):
        if "late" not in box:
            box["late"] = add_story(engine, pid)
        return a

    monkeypatch.setattr(workspaces, "default_branch_head", fake_head)

    async def go():
        runner._start_post_merge_runs()
        await drain(runner)

    asyncio.run(go())
    [run] = rows(engine)
    assert run.status == "green"
    assert run.head_sha == a
    assert state(engine, early) is None
    assert state(engine, box["late"]) == "pending"


async def wait_for(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.05)


def test_boot_recovery_interrupts_running_row_and_next_tick_runs(env):
    runner, engine, root, pid = env
    sid = add_story(engine, pid)
    head = git(root, "rev-parse", "HEAD").strip()
    with session_scope(engine) as db:
        db.add(PostMergeRun(project_id=pid, head_sha=head, status="running"))
    wt = workspaces.create_postmerge_worktree(str(root), pid, head)
    assert wt.exists()
    runner._recover_post_merge_runs()
    (row,) = rows(engine)
    assert row.status == "interrupted" and row.finished_at is not None
    assert "server restarted" in row.output_tail
    assert not wt.exists()
    assert state(engine, sid) == "pending"
    tick_once(runner)
    assert [r.status for r in rows(engine)] == ["interrupted", "green"]
    assert state(engine, sid) is None


def test_boot_recovery_then_recheck_after_red(env, monkeypatch):
    runner, engine, root, pid = env
    a, b, box = heads(env, monkeypatch)
    now = utcnow()
    add_run(engine, pid, a, "red", now - timedelta(minutes=5))
    add_run(engine, pid, b, "running", now - timedelta(minutes=1))
    runner._recover_post_merge_runs()
    tick_once(runner)
    assert [r.status for r in rows(engine)] == ["red", "interrupted", "green"]


def test_start_calls_recovery(env, monkeypatch):
    runner, engine, root, pid = env
    calls = []
    monkeypatch.setattr(runner, "_recover_post_merge_runs", lambda: calls.append(1))

    async def go():
        await runner.start()
        await runner.stop()

    asyncio.run(go())
    assert calls == [1]


def test_drain_interrupts_run_and_changes_no_state(env):
    import os

    from app import procs
    from app.models import StoryEvent

    runner, engine, root, pid = env
    pending = add_story(engine, pid)
    red = add_story(engine, pid, state="red")
    set_command(engine, pid, "sleep 60")
    with Session(engine) as db:
        before = {
            k: v
            for k, v in db.get(Project, pid).model_dump().items()
            if k.startswith("landing_paused")
        }

    async def go():
        await runner._tick(model_slots=1)
        await wait_for(lambda: any(r.status == "running" for r in rows(engine)))
        await wait_for(lambda: procs.registered_groups(f"postmerge:{pid}"))
        groups = set(procs.registered_groups(f"postmerge:{pid}"))
        await runner.drain(5)
        await drain(runner)
        runner._start_post_merge_runs()  # a tick while draining adds nothing
        assert not runner._postmerge_tasks
        return groups

    groups = asyncio.run(go())
    assert groups
    (row,) = rows(engine)
    assert row.status == "interrupted" and "interrupted by drain" in row.output_tail
    for pgid in groups:
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)
    assert state(engine, pending) == "pending" and state(engine, red) == "red"
    with Session(engine) as db:
        assert not [
            e for e in db.exec(select(StoryEvent)).all() if "post_merge_red" in e.kind + e.data
        ]
        after = {
            k: v
            for k, v in db.get(Project, pid).model_dump().items()
            if k.startswith("landing_paused")
        }
    assert after == before
    assert not workspaces.postmerge_worktree_path(str(root), pid).exists()
