"""Soft freeze: queued normal code stories wait while a review cycle is open."""

from __future__ import annotations

import asyncio
import json

from conftest import FakeGateway
from sqlmodel import Session, select
from test_slots import add_story, make_runner, status_of

from app import mcp_tools, review_freeze, review_trigger
from app.models import (
    Project,
    ReviewCycle,
    Story,
    StoryEvent,
    StoryKind,
    StoryPriority,
    StoryStatus,
    utcnow,
)


def _project(runner, name="p") -> str:
    with Session(runner.engine) as db:
        project = Project(name=name, root="/tmp/" + name)
        db.add(project)
        db.commit()
        return project.id


def _open_cycle(runner, project_id) -> tuple[str, str]:
    """An open cycle with its review story; returns (cycle id, review story id)."""
    review = add_story(
        runner, "review", StoryStatus.QUEUED, project_id=project_id,
        kind=StoryKind.PREP, priority=StoryPriority.URGENT,
    )
    with Session(runner.engine) as db:
        cycle = ReviewCycle(
            project_id=project_id, from_sha="a", to_sha="b", review_story_id=review
        )
        db.add(cycle)
        db.commit()
        return cycle.id, review


def _update_cycle(runner, cycle_id, **fields) -> None:
    with Session(runner.engine) as db:
        cycle = db.get(ReviewCycle, cycle_id)
        for key, value in fields.items():
            setattr(cycle, key, value)
        db.add(cycle)
        db.commit()


def _frozen(runner, sid) -> bool:
    with Session(runner.engine) as db:
        return review_freeze.is_frozen(db, db.get(Story, sid))


def _events(runner, sid) -> list:
    with Session(runner.engine) as db:
        return db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()


def test_tick_skips_frozen_story_and_launches_the_rest(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        pid = _project(runner)
        other = _project(runner, "other")
        _, review = _open_cycle(runner, pid)
        frozen = add_story(runner, "normal code", StoryStatus.QUEUED, project_id=pid)
        urgent = add_story(
            runner, "urgent code", StoryStatus.QUEUED, project_id=pid,
            priority=StoryPriority.URGENT,
        )
        elsewhere = add_story(runner, "other project", StoryStatus.QUEUED, project_id=other)
        await runner._tick(8)
        assert frozen not in runner._running
        assert frozen not in runner._tasks
        assert status_of(runner, frozen) == StoryStatus.QUEUED
        assert _events(runner, frozen) == []
        for sid in (review, urgent, elsewhere):
            assert sid in runner._running
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)

    asyncio.run(scenario())


def test_requeued_story_with_base_ref_is_not_frozen(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        pid = _project(runner)
        _open_cycle(runner, pid)
        a = add_story(
            runner, "requeued", StoryStatus.QUEUED, project_id=pid, base_ref="abc123"
        )
        b = add_story(runner, "fresh", StoryStatus.QUEUED, project_id=pid)
        assert not _frozen(runner, a)
        assert _frozen(runner, b)
        with Session(runner.engine) as db:
            assert review_freeze.freeze_reason(db, db.get(Story, a)) is None
            assert review_freeze.freeze_reason(db, db.get(Story, b)) is not None
        await runner._tick(8)
        assert a in runner._running
        assert b not in runner._running
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)

    asyncio.run(scenario())


def _set_status(runner, sid, status) -> None:
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        story.status = status
        db.add(story)
        db.commit()


def test_failed_review_story_does_not_freeze_the_queue(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        pid = _project(runner)
        cycle, review = _open_cycle(runner, pid)
        sid = add_story(runner, "normal code", StoryStatus.QUEUED, project_id=pid)
        assert _frozen(runner, sid)
        _set_status(runner, review, StoryStatus.FAILED)
        assert not _frozen(runner, sid)
        with Session(runner.engine) as db:
            assert review_freeze.frozen_project_cycles(db) == {}
            assert review_freeze.freeze_reason(db, db.get(Story, sid)) is None
            # the cycle stays open
            assert db.get(ReviewCycle, cycle).status == "open"
        await runner._tick(8)
        assert sid in runner._running
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)
        # a retry of the review story brings the freeze back
        _set_status(runner, review, StoryStatus.QUEUED)
        _set_status(runner, sid, StoryStatus.QUEUED)
        assert _frozen(runner, sid)

    asyncio.run(scenario())


def test_get_story_shows_the_freeze_reason(client):
    # scheduler hard-off: nothing picks up the queued review story behind the test
    client.portal.call(client.app.state.story_runner.stop)
    runner = client.app.state.story_runner
    pid = _project(runner)
    cycle, review = _open_cycle(runner, pid)
    sid = add_story(runner, "normal code", StoryStatus.QUEUED, project_id=pid)
    assert _frozen(runner, sid)
    reason = f"waiting behind review cycle {cycle}, review story {review} (queued)"
    full = client.get(f"/api/v1/stories/{sid}").json()
    compact = client.get(f"/api/v1/stories/{sid}?view=compact").json()
    assert full["freeze_reason"] == compact["freeze_reason"] == reason
    assert f"freeze_reason: {reason}" in mcp_tools._compact_text(compact).splitlines()
    # exempt and unfrozen stories carry none
    assert client.get(f"/api/v1/stories/{review}").json()["freeze_reason"] is None
    _set_status(runner, review, StoryStatus.FAILED)
    assert client.get(f"/api/v1/stories/{sid}").json()["freeze_reason"] is None
    assert client.get(f"/api/v1/stories/{sid}?view=compact").json()["freeze_reason"] is None
    # a cycle without a review story says so
    _set_status(runner, review, StoryStatus.QUEUED)
    _update_cycle(runner, cycle, review_story_id=None)
    assert client.get(f"/api/v1/stories/{sid}").json()["freeze_reason"] == (
        f"waiting behind review cycle {cycle} (no review story)"
    )


def test_exempt_stories_are_not_frozen(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner)
    other = _project(runner, "other")
    _, review = _open_cycle(runner, pid)
    queued = StoryStatus.QUEUED
    assert _frozen(runner, add_story(runner, "normal code", queued, project_id=pid))
    not_frozen = [
        add_story(runner, "urgent", queued, project_id=pid, priority=StoryPriority.URGENT),
        add_story(runner, "info", queued, project_id=pid, kind=StoryKind.INFO),
        add_story(runner, "prep", queued, project_id=pid, kind=StoryKind.PREP),
        review,
        add_story(runner, "fix", queued, project_id=pid, depends_on=json.dumps([review])),
        add_story(runner, "other project", queued, project_id=other),
        add_story(runner, "no project", queued),
    ]
    for sid in not_frozen:
        assert not _frozen(runner, sid)
    # the review story is exempt even as a normal code story
    with Session(runner.engine) as db:
        story = db.get(Story, review)
        story.kind = StoryKind.CODE
        story.priority = StoryPriority.NORMAL
        db.add(story)
        db.commit()
    assert not _frozen(runner, review)
    # a story below a fix child is not a cycle member and stays frozen
    indirect = add_story(
        runner, "indirect", queued, project_id=pid, depends_on=json.dumps([not_frozen[4]])
    )
    assert _frozen(runner, indirect)


def test_grandchild_is_frozen_and_does_not_hold_the_cycle(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner)
    cycle_id, r = _open_cycle(runner, pid)
    queued = StoryStatus.QUEUED
    a = add_story(runner, "a", queued, project_id=pid, depends_on=json.dumps([r]))
    b = add_story(runner, "b", queued, project_id=pid, depends_on=json.dumps([a]))
    x = add_story(runner, "x", queued, project_id=pid)

    def set_done(*sids):
        with Session(runner.engine) as db:
            for sid in sids:
                story = db.get(Story, sid)
                story.status = StoryStatus.DONE
                db.add(story)
            db.commit()

    def complete() -> bool:
        with Session(runner.engine) as db:
            return review_trigger.complete_cycle_if_done(db, db.get(ReviewCycle, cycle_id))

    assert _frozen(runner, b)
    assert _frozen(runner, x)
    with Session(runner.engine) as db:
        cycles = review_freeze.frozen_project_cycles(db)
        assert cycles[pid] == {r, a}
        assert review_freeze.is_frozen(db, db.get(Story, b), cycles)
        assert review_freeze.is_frozen(db, db.get(Story, x), cycles)
    set_done(r)
    assert complete() is False
    assert _frozen(runner, b)
    assert _frozen(runner, x)
    set_done(a)
    assert complete() is True
    with Session(runner.engine) as db:
        assert pid not in review_freeze.frozen_project_cycles(db)
    assert not _frozen(runner, x)
    assert not _frozen(runner, b)


def test_stories_past_pickup_are_untouched(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        pid = _project(runner)
        _open_cycle(runner, pid)
        in_progress = add_story(runner, "ip", StoryStatus.IN_PROGRESS, project_id=pid)
        executing = add_story(runner, "ex", StoryStatus.EXECUTING, project_id=pid)
        assert not _frozen(runner, in_progress)
        assert not _frozen(runner, executing)
        await runner._tick(8)
        # still candidates: the scheduler resumes them as before
        assert in_progress in runner._running
        assert executing in runner._running
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)

    asyncio.run(scenario())


def test_freeze_lifts_on_done_and_on_postponement(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    done_pid = _project(runner, "done")
    postponed_pid = _project(runner, "postponed")
    done_cycle, _ = _open_cycle(runner, done_pid)
    postponed_cycle, _ = _open_cycle(runner, postponed_pid)
    a = add_story(runner, "a", StoryStatus.QUEUED, project_id=done_pid)
    b = add_story(runner, "b", StoryStatus.QUEUED, project_id=postponed_pid)
    assert _frozen(runner, a)
    assert _frozen(runner, b)
    _update_cycle(runner, done_cycle, status="done")
    assert not _frozen(runner, a)
    assert _frozen(runner, b)
    _update_cycle(runner, postponed_cycle, postponed_at=utcnow())
    assert not _frozen(runner, b)
    with Session(runner.engine) as db:
        assert review_freeze.frozen_project_cycles(db) == {}


def test_pickup_refuses_frozen_story(tmp_path):
    async def scenario():
        gateway = FakeGateway()
        runner = make_runner(tmp_path, gateway)
        pid = _project(runner)
        cycle, _ = _open_cycle(runner, pid)
        sid = add_story(runner, "normal code", StoryStatus.QUEUED, project_id=pid)
        runner._silent_pickup.add(sid)
        assert runner._commit_pickup(sid) is False
        runner._silent_pickup.add(sid)
        await runner._generate_spec(sid)
        assert gateway.calls == []
        with Session(runner.engine) as db:
            assert db.get(Story, sid).spec is None
        assert status_of(runner, sid) == StoryStatus.QUEUED
        assert _events(runner, sid) == []
        # the freeze lifted: the same pickup now commits
        _update_cycle(runner, cycle, status="done")
        runner._silent_pickup.add(sid)
        assert runner._commit_pickup(sid) is True
        assert status_of(runner, sid) == StoryStatus.IN_PROGRESS

    asyncio.run(scenario())


def test_fix_child_needs_are_exempt_from_the_freeze(client):
    client.portal.call(client.app.state.story_runner.stop)
    runner = client.app.state.story_runner
    pid = _project(runner)
    cycle, review = _open_cycle(runner, pid)
    queued = StoryStatus.QUEUED
    dep_of_x = add_story(runner, "x dep", queued, project_id=pid)
    x = add_story(runner, "x", queued, project_id=pid, depends_on=json.dumps([dep_of_x]))
    child = add_story(
        runner, "child", queued, project_id=pid, depends_on=json.dumps([review, x])
    )
    y = add_story(runner, "y", queued, project_id=pid)
    assert not _frozen(runner, x)
    assert not _frozen(runner, dep_of_x)  # transitive closure of X
    assert _frozen(runner, y)
    # an explicit unblocks link on the blocker's side
    blocker = add_story(
        runner, "blocker", queued, project_id=pid, refs=json.dumps([f"unblocks:{child}"])
    )
    assert not _frozen(runner, blocker)
    stray = add_story(
        runner, "stray", queued, project_id=pid, refs=json.dumps(["unblocks:unrelated"])
    )
    assert _frozen(runner, stray)
    listed = {
        s["id"]: s["freeze_reason"]
        for s in client.get(f"/api/v1/stories?project={pid}&status=queued").json()
    }
    assert cycle in listed[y]
    assert listed[x] is None and listed[blocker] is None
