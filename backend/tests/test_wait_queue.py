"""Waiting queue: park, release, unpark, dependents, spec FUBALA_WAIT, views."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest
from conftest import FakeGateway
from sqlmodel import Session, select
from test_my_work import _get as my_work_get
from test_my_work import _seed
from test_slots import add_story, make_runner, status_of

from app import unblock, wait_queue
from app.failfast import parse_fail
from app.models import Epic, Story, StoryEvent, StoryNote, StoryStatus, utcnow

BLOCK = "FUBALA_FAIL\nreason: needs data\nmissing: 28 days\nunblock: wait\n"


def _story(client, **fields) -> str:
    with Session(client.app.state.engine) as db:
        fields.setdefault("title", "s")
        fields.setdefault("status", "failed")
        story = Story(**fields)
        db.add(story)
        db.commit()
        return story.id


def _park(client, sid, days=3, **extra):
    until = (utcnow() + timedelta(days=days)).isoformat()
    body = {"wait_until": until, "wait_reason": "needs 28 days", **extra}
    return client.patch(f"/api/v1/stories/{sid}", json=body)


def _row(engine, sid) -> Story:
    with Session(engine) as db:
        return db.get(Story, sid)


def _make_due(engine, sid, hours=1):
    with Session(engine) as db:
        story = db.get(Story, sid)
        story.wait_until = utcnow() - timedelta(hours=hours)
        db.add(story)
        db.commit()


def test_patch_parks_failed_story_and_validates(client):
    sid = _story(client, error="boom", base_ref="abc")
    r = _park(client, sid)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "waiting"
    assert body["wait_reason"] == "needs 28 days" and body["wait_then"] == "queued"
    row = _row(client.app.state.engine, sid)
    assert row.error is None and row.base_ref == "abc"
    assert _park(client, sid, days=-1).status_code == 409  # already waiting
    other = _story(client)
    assert _park(client, other, days=-1).status_code == 422
    assert client.patch(
        f"/api/v1/stories/{other}",
        json={"wait_until": (utcnow() + timedelta(days=1)).isoformat(), "wait_reason": " "},
    ).status_code == 422
    assert _park(client, other, wait_then="done").status_code == 422
    done = _story(client, status="done")
    assert _park(client, done).status_code == 409


def test_release_due_moves_story_and_records(client):
    engine = client.app.state.engine
    sid = _story(client)
    _park(client, sid, wait_then="backlog")
    wait_queue.release_due(engine, utcnow())
    assert _row(engine, sid).status == StoryStatus.WAITING  # before the date
    later = utcnow() + timedelta(days=4)
    wait_queue.release_due(engine, later)
    row = _row(engine, sid)
    assert row.status == StoryStatus.BACKLOG
    assert row.wait_reason is None and row.wait_until is None and row.wait_then is None
    with Session(engine) as db:
        events = [
            json.loads(e.data)
            for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
        ]
        notes = [n.body for n in db.exec(select(StoryNote).where(StoryNote.story_id == sid)).all()]
    waited = next(e for e in events if e.get("waited"))
    assert waited["reason"] == "needs 28 days" and waited["until"]
    assert "back from waiting: needs 28 days" in notes
    queued = _story(client)
    _park(client, queued)
    wait_queue.release_due(engine, later)
    assert _row(engine, queued).status == StoryStatus.QUEUED


def test_unpark_returns_at_once_and_keeps_base_ref(client):
    sid = _story(client, base_ref="abc")
    assert client.post(f"/api/v1/stories/{sid}/unpark").status_code == 409
    _park(client, sid)
    r = client.post(f"/api/v1/stories/{sid}/unpark")
    assert r.status_code == 200 and r.json()["status"] == "queued"
    assert _row(client.app.state.engine, sid).base_ref == "abc"


def test_dependents_block_as_waiting_and_resume_when_done(client):
    engine = client.app.state.engine
    pre = _story(client, title="pre")
    dep = _story(client, title="dep", status="queued", depends_on=json.dumps([pre]))
    _park(client, pre)
    row = _row(engine, dep)
    assert row.status == StoryStatus.BLOCKED and row.error == "dependency waiting: pre"
    unblock.sweep_resumable(engine)  # boot sweep: the prerequisite still waits
    assert _row(engine, dep).status == StoryStatus.BLOCKED
    wait_queue.release_due(engine, utcnow() + timedelta(days=4))
    unblock.sweep_resumable(engine)
    assert _row(engine, dep).status == StoryStatus.BLOCKED  # back in the queue, not done
    with Session(engine) as db:
        story = db.get(Story, pre)
        story.status = StoryStatus.DONE
        payloads = unblock.resume_blocked_dependents(db, story)
        db.commit()
    assert len(payloads) == 1 and _row(engine, dep).status == StoryStatus.QUEUED


def test_failed_block_is_relabelled_when_prerequisite_parks(client):
    engine = client.app.state.engine
    pre = _story(client, title="pre")
    dep = _story(
        client, title="dep", status="blocked", error="dependency failed: pre",
        depends_on=json.dumps([pre]),
    )
    _park(client, pre)
    assert _row(engine, dep).error == "dependency waiting: pre"


def test_list_waiting_sorted_by_wait_until_rest_and_mcp(client):
    late = _story(client, title="late")
    soon = _story(client, title="soon")
    _park(client, late, days=9)
    _park(client, soon, days=2)
    ids = [s["id"] for s in client.get("/api/v1/stories?status=waiting").json()]
    assert ids == [soon, late]
    from app import mcp_tools

    assert "unpark_story" in mcp_tools.ROUTE_TOOLS.values()
    assert mcp_tools.park_story is not None


def test_epics_count_waiting_separately(client):
    with Session(client.app.state.engine) as db:
        epic = Epic(title="e")
        db.add(epic)
        db.commit()
        epic_id = epic.id
    sid = _story(client, epic_id=epic_id)
    _story(client, epic_id=epic_id, status="done")
    _park(client, sid)
    (e,) = [x for x in client.get("/api/v1/epics").json() if x["id"] == epic_id]
    assert (e["waiting_count"], e["done_count"], e["story_count"]) == (1, 1, 2)
    from app import mcp_tools

    assert ", 1 waiting" in mcp_tools._epic_line(e)


def test_my_work_returning_item(client):
    soon = (utcnow() + timedelta(hours=5)).isoformat()
    _seed(
        client,
        [
            ("w1", "pa", StoryStatus.FAILED, {}),
            ("w2", "pa", StoryStatus.FAILED, {}),
        ],
    )
    assert client.patch(
        "/api/v1/stories/w1", json={"wait_until": soon, "wait_reason": "data"}
    ).status_code == 200
    assert _park(client, "w2", days=5).status_code == 200
    items = my_work_get(client, "X").json()["items"]
    assert [(i["kind"], i["story_id"]) for i in items] == [("returning", "w1")]


def test_spec_fail_wait_parks_within_horizon_and_fails_otherwise(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())

    def run(line: str) -> str:
        sid = add_story(runner, "t", StoryStatus.IN_PROGRESS)
        fail = parse_fail(BLOCK + line)
        assert fail is not None
        runner._fail_deliberate(sid, "spec", "pump", fail, 10)
        return sid

    def notes(sid):
        with Session(runner.engine) as db:
            return [n.body for n in db.exec(select(StoryNote).where(StoryNote.story_id == sid))]

    day = lambda n: (utcnow() + timedelta(days=n)).date().isoformat()  # noqa: E731
    ok = run(f"fubala_wait: {day(30)} reason: 28 live days\n")
    assert status_of(runner, ok) == StoryStatus.WAITING
    assert _row(runner.engine, ok).wait_then == StoryStatus.QUEUED
    for line, why in (
        (f"fubala_wait: {day(200)} reason: far\n", "more than 120 days"),
        (f"fubala_wait: {day(0)} reason: today\n", "date not in the future"),
        (f"fubala_wait: {day(-2)} reason: past\n", "date not in the future"),
        ("fubala_wait: soon reason: x\n", "not an ISO date"),
        ("fubala_wait: 2030-01-01\n", "expected"),
    ):
        sid = run(line)
        row = _row(runner.engine, sid)
        assert row.status == StoryStatus.FAILED and row.fail_kind == "deliberate"
        assert any(n.startswith("FUBALA_WAIT ignored: ") and why in n for n in notes(sid)), line
    # a coder-phase fail never parks
    sid = add_story(runner, "c", StoryStatus.EXECUTING)
    runner._fail_deliberate(
        sid, "code", "pump", parse_fail(BLOCK + f"fubala_wait: {day(30)} reason: r\n"), 1
    )
    assert status_of(runner, sid) == StoryStatus.FAILED


def test_tick_runs_release_sweep_and_survives_its_failure(tmp_path, monkeypatch):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = add_story(
            runner, "w", StoryStatus.WAITING, wait_reason="r", wait_then="backlog",
            wait_until=utcnow() - timedelta(hours=1),
        )
        await runner._tick(8)
        assert status_of(runner, sid) == StoryStatus.BACKLOG

        def boom(engine, now):
            raise RuntimeError("sweep broke")

        monkeypatch.setattr(wait_queue, "release_due", boom)
        await runner._tick(8)  # must not raise
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)

    asyncio.run(scenario())


def test_parse_wait_field():
    fail = parse_fail(BLOCK + "fubala_wait: 2030-01-02T03:00:00Z reason: data\n")
    assert fail.wait[1] == "data" and fail.wait[0].hour == 3
    assert parse_fail(BLOCK).wait is None


@pytest.mark.parametrize(
    ("status", "kept"),
    [("waiting", False), ("backlog", False), ("failed", False), ("in_progress", True)],
)
def test_leaving_the_start_queue_drops_the_start_clock(client, status, kept):
    engine = client.app.state.engine
    sid = _story(client, status="backlog", startable_since=utcnow())
    for new in ("queued", status):
        with Session(engine) as db:
            story = db.get(Story, sid)
            story.status = new
            if new == "queued":
                story.startable_since = utcnow()
            db.add(story)
            db.commit()
    assert (_row(engine, sid).startable_since is not None) is kept
