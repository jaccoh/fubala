"""Scheduled stories: cron parsing, firing, the priority lane and the API."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_slots import add_story, make_runner, status_of

from app import review_freeze, schedules
from app.db import init_db
from app.main import create_app
from app.models import (
    Epic,
    EpicProject,
    Project,
    ReviewCycle,
    Schedule,
    ScheduleFiring,
    Story,
    StoryEvent,
    StoryKind,
    StoryPriority,
    StoryStatus,
)
from app.runner import fair_order_key
from app.settings_store import set_api_token

ANCHOR = datetime(2026, 11, 19, 7, 0, tzinfo=UTC)  # 08:00 in Amsterdam
DUE = datetime(2026, 11, 19, 8, 30, tzinfo=UTC)  # 09:30 in Amsterdam


def _project(engine, name="p", **fields) -> str:
    with Session(engine) as db:
        project = Project(name=name, root="/tmp/" + name, **fields)
        db.add(project)
        db.commit()
        return project.id


def _schedule(engine, project_id, **fields) -> str:
    values = {
        "name": "renovate",
        "cron": "7 9 * * *",
        "timezone": "Europe/Amsterdam",
        "title": "Review Renovate PRs",
        "description": "the template",
        "acceptance": "a recommendation per PR",
        "kind": "info",
        "anchor_at": ANCHOR,
        **fields,
    }
    with Session(engine) as db:
        schedule = Schedule(project_id=project_id, **values)
        db.add(schedule)
        db.commit()
        return schedule.id


def _stories(engine, schedule_id) -> list[Story]:
    with Session(engine) as db:
        return list(db.exec(select(Story).where(Story.schedule_id == schedule_id)).all())


def _firings(engine, schedule_id) -> list[ScheduleFiring]:
    with Session(engine) as db:
        return list(
            db.exec(
                select(ScheduleFiring)
                .where(ScheduleFiring.schedule_id == schedule_id)
                .order_by(ScheduleFiring.fired_at)
            ).all()
        )


def _set_status(engine, story_id, status) -> None:
    with Session(engine) as db:
        story = db.get(Story, story_id)
        story.status = status
        db.add(story)
        db.commit()


# ---- cron ------------------------------------------------------------------


def test_parse_cron_fields():
    cron = schedules.parse_cron("*/15 9-11 1,15 * 7")
    assert cron.minutes == {0, 15, 30, 45}
    assert cron.hours == {9, 10, 11}
    assert cron.days == {1, 15}
    assert cron.months == set(range(1, 13))
    assert cron.weekdays == {0}
    assert cron.day_restricted and cron.weekday_restricted
    assert schedules.parse_cron("5/20 * * * *").minutes == {5, 25, 45}


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "@daily",
        "0 9 * * mon",
        "0 9 * jan *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "5-1 * * * *",
        "1,,2 * * * *",
        "-1 * * * *",
    ],
)
def test_parse_cron_rejects(expr):
    with pytest.raises(ValueError):
        schedules.parse_cron(expr)


def test_next_match_walks_local_wall_time():
    # 09:07 in Amsterdam is 08:07 UTC in winter and 07:07 UTC in summer
    assert schedules.next_match("7 9 * * *", "Europe/Amsterdam", ANCHOR) == datetime(
        2026, 11, 19, 8, 7, tzinfo=UTC
    )
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    assert schedules.next_match("7 9 * * *", "Europe/Amsterdam", summer) == datetime(
        2026, 7, 2, 7, 7, tzinfo=UTC
    )
    # strictly after, and a naive value is read as UTC
    at = datetime(2026, 11, 19, 8, 7)
    assert schedules.next_match("7 9 * * *", "Europe/Amsterdam", at) == datetime(
        2026, 11, 20, 8, 7, tzinfo=UTC
    )


def test_next_match_ors_day_and_weekday_when_both_restricted():
    after = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)  # a Thursday
    # the 25th or a Monday: Monday the 23rd comes first
    assert schedules.next_match("0 0 25 * 1", "UTC", after) == datetime(
        2026, 11, 23, tzinfo=UTC
    )
    # only the weekday restricted: the next Monday
    assert schedules.next_match("0 0 * * 1", "UTC", after) == datetime(2026, 11, 23, tzinfo=UTC)
    # only the day restricted
    assert schedules.next_match("0 0 25 * *", "UTC", after) == datetime(2026, 11, 25, tzinfo=UTC)


def test_next_match_rejects_no_match_and_unknown_timezone():
    with pytest.raises(ValueError, match="never matches"):
        schedules.next_match("0 0 31 2 *", "UTC", ANCHOR)
    with pytest.raises(ValueError, match="unknown timezone"):
        schedules.next_match("0 0 * * *", "Mars/Olympus", ANCHOR)


# ---- firing ----------------------------------------------------------------


def test_fire_due_files_one_urgent_story(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    sid = _schedule(runner.engine, pid)

    schedules.fire_due(runner.engine, datetime(2026, 11, 19, 8, 0, tzinfo=UTC))
    assert _stories(runner.engine, sid) == []  # 09:00 local: not due yet

    schedules.fire_due(runner.engine, DUE)
    (story,) = _stories(runner.engine, sid)
    assert story.title == "Review Renovate PRs 2026-11-19"
    assert story.project_id == pid
    assert story.status == StoryStatus.QUEUED and story.queued_at is not None
    assert story.priority == StoryPriority.URGENT
    assert (story.description, story.acceptance, story.kind) == (
        "the template", "a recommendation per PR", "info",
    )
    assert (story.tier, story.tier_reason) == (1, "scheduled: renovate")
    assert (story.created_by, story.filed_by) == ("agent", "schedule:renovate")
    (firing,) = _firings(runner.engine, sid)
    assert (firing.outcome, firing.story_id, firing.reason) == ("filed", story.id, None)
    with Session(runner.engine) as db:
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id == story.id)).all()
        assert [e.kind for e in events] == ["created"]
        assert db.get(Schedule, sid).anchor_at.replace(tzinfo=UTC) == DUE

    # the same slot never fires twice
    schedules.fire_due(runner.engine, DUE + timedelta(minutes=5))
    assert len(_stories(runner.engine, sid)) == 1 and len(_firings(runner.engine, sid)) == 1


def test_title_date_is_local_and_title_fits_200_chars(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    sid = _schedule(
        runner.engine, pid, cron="30 0 * * *", title="x" * 200,
        anchor_at=datetime(2026, 11, 19, 23, 0, tzinfo=UTC),
    )
    # 23:40 UTC on the 19th is 00:40 on the 20th in Amsterdam
    schedules.fire_due(runner.engine, datetime(2026, 11, 19, 23, 40, tzinfo=UTC))
    (story,) = _stories(runner.engine, sid)
    assert len(story.title) == 200 and story.title.endswith("x 2026-11-20")


def test_open_previous_story_skips_the_firing(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    sid = _schedule(runner.engine, pid)
    schedules.fire_due(runner.engine, DUE)
    (first,) = _stories(runner.engine, sid)

    for day, status in ((1, StoryStatus.QUEUED), (2, StoryStatus.HUMAN_REVIEW)):
        _set_status(runner.engine, first.id, status)
        schedules.fire_due(runner.engine, DUE + timedelta(days=day))
    assert len(_stories(runner.engine, sid)) == 1
    skips = _firings(runner.engine, sid)[1:]
    assert [(f.outcome, f.story_id, f.reason) for f in skips] == [
        ("skipped", None, f"skipped: previous run {first.id} still open")
    ] * 2

    # failed counts as closed: the next slot files again
    _set_status(runner.engine, first.id, StoryStatus.FAILED)
    schedules.fire_due(runner.engine, DUE + timedelta(days=3))
    assert len(_stories(runner.engine, sid)) == 2


def test_fired_story_lands_in_the_maintenance_epic_and_reuses_it(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    sid = _schedule(runner.engine, pid)
    schedules.fire_due(runner.engine, DUE)
    (first,) = _stories(runner.engine, sid)
    _set_status(runner.engine, first.id, StoryStatus.FAILED)
    schedules.fire_due(runner.engine, DUE + timedelta(days=1))
    stories = _stories(runner.engine, sid)
    assert len(stories) == 2
    with Session(runner.engine) as db:
        epics = db.exec(
            select(Epic)
            .join(EpicProject, EpicProject.epic_id == Epic.id)
            .where(EpicProject.project_id == pid, Epic.is_maintenance == True)  # noqa: E712
        ).all()
    assert len(epics) == 1
    assert [s.epic_id for s in stories] == [epics[0].id] * 2


def test_missed_slots_give_one_catch_up(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    sid = _schedule(runner.engine, pid, cron="*/5 * * * *")
    late = ANCHOR + timedelta(days=3)
    schedules.fire_due(runner.engine, late)
    schedules.fire_due(runner.engine, late + timedelta(seconds=30))
    assert len(_stories(runner.engine, sid)) == 1
    assert len(_firings(runner.engine, sid)) == 1


def test_disabled_or_train_paused_project_records_the_reason(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    off = _schedule(runner.engine, _project(runner.engine, "off", enabled=False), name="a")
    paused = _schedule(runner.engine, _project(runner.engine, "tp", train_paused=True), name="b")
    schedules.fire_due(runner.engine, DUE)
    for sid, cause in ((off, "project is disabled"), (paused, "merge train is paused")):
        (story,) = _stories(runner.engine, sid)
        (firing,) = _firings(runner.engine, sid)
        assert firing.outcome == "filed" and cause in firing.reason
        with Session(runner.engine) as db:
            notes = db.exec(
                select(StoryEvent).where(
                    StoryEvent.story_id == story.id, StoryEvent.kind == "note"
                )
            ).all()
        assert [json.loads(n.data)["reason"] for n in notes] == [firing.reason]


def test_missing_project_and_disabled_schedule(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    gone = _schedule(runner.engine, "no-such-project", name="gone")
    off = _schedule(runner.engine, pid, name="off", enabled=False)
    ok = _schedule(runner.engine, pid, name="ok")
    schedules.fire_due(runner.engine, DUE)
    (firing,) = _firings(runner.engine, gone)
    assert (firing.outcome, firing.reason) == ("skipped", "skipped: project not found")
    assert _firings(runner.engine, off) == [] and _stories(runner.engine, off) == []
    assert len(_stories(runner.engine, ok)) == 1


def test_one_failing_schedule_never_stops_the_rest(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    _schedule(runner.engine, pid, name="bad", cron="not a cron")
    ok = _schedule(runner.engine, pid, name="ok")
    schedules.fire_due(runner.engine, DUE)
    assert len(_stories(runner.engine, ok)) == 1


def test_firings_keep_the_newest_100(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    sid = _schedule(runner.engine, "no-such-project", cron="* * * * *")
    for minute in range(1, schedules.FIRINGS_KEPT + 6):
        schedules.fire_due(runner.engine, ANCHOR + timedelta(minutes=minute))
    firings = _firings(runner.engine, sid)
    assert len(firings) == schedules.FIRINGS_KEPT
    assert firings[0].fired_at.replace(tzinfo=UTC) == ANCHOR + timedelta(minutes=6)


# ---- priority lane ---------------------------------------------------------


def test_scheduled_story_sorts_first_and_is_not_frozen(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine)
    sid = _schedule(runner.engine, pid, kind="code")
    normal = add_story(
        runner, "normal", StoryStatus.QUEUED, project_id=pid,
        queued_at=DUE - timedelta(days=1),
    )
    review = add_story(
        runner, "review", StoryStatus.QUEUED, project_id=pid,
        kind=StoryKind.PREP, priority=StoryPriority.URGENT,
    )
    schedules.fire_due(runner.engine, DUE)
    (scheduled,) = _stories(runner.engine, sid)
    with Session(runner.engine) as db:
        db.add(ReviewCycle(project_id=pid, from_sha="a", to_sha="b", review_story_id=review))
        db.commit()
        rows = [db.get(Story, normal), db.get(Story, scheduled.id)]
        ordered = sorted(rows, key=lambda s: fair_order_key(s, DUE + timedelta(hours=1)))
        assert [s.id for s in ordered] == [scheduled.id, normal]
        assert review_freeze.is_frozen(db, rows[0])
        assert not review_freeze.is_frozen(db, rows[1])


def test_scheduled_holds_is_one_per_project():
    def story(sid, project, status, schedule="s"):
        return Story(id=sid, title=sid, project_id=project, status=status, schedule_id=schedule)

    running = story("run", "p1", StoryStatus.EXECUTING)
    at_gate = story("gate", "p3", StoryStatus.HUMAN_REVIEW)
    waiting = [
        story("a", "p1", StoryStatus.QUEUED),
        story("b", "p2", StoryStatus.QUEUED),
        story("c", "p2", StoryStatus.QUEUED),
        story("d", "p3", StoryStatus.QUEUED),
        story("n1", "p1", StoryStatus.QUEUED, schedule=None),
        story("n2", "p1", StoryStatus.QUEUED, schedule=None),
    ]
    held = schedules.scheduled_holds([running, at_gate, *waiting], waiting)
    # p1 has one running, p2 launches only its first, human_review does not count
    assert held == {"a", "c"}


def test_tick_holds_second_scheduled_story_of_a_project(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        busy = _project(runner.engine, "busy")
        free = _project(runner.engine, "free")
        scheduled = {"priority": StoryPriority.URGENT, "schedule_id": "s"}
        add_story(runner, "running", StoryStatus.IN_PROGRESS, project_id=busy, **scheduled)
        held = add_story(runner, "held", StoryStatus.QUEUED, project_id=busy, **scheduled)
        normal = add_story(runner, "normal", StoryStatus.QUEUED, project_id=busy)
        first = add_story(
            runner, "first", StoryStatus.QUEUED, project_id=free,
            queued_at=DUE - timedelta(hours=1), **scheduled,
        )
        second = add_story(
            runner, "second", StoryStatus.QUEUED, project_id=free, queued_at=DUE, **scheduled
        )
        await runner._tick(8)
        assert {held, second}.isdisjoint(runner._running)
        assert status_of(runner, held) == StoryStatus.QUEUED
        assert status_of(runner, second) == StoryStatus.QUEUED
        assert {normal, first} <= runner._running
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)

    asyncio.run(scenario())


def test_tick_fires_due_schedules(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = _schedule(runner.engine, _project(runner.engine))  # the anchor is long past
        await runner._tick(8)
        (story,) = _stories(runner.engine, sid)
        assert story.schedule_id == sid
        for task in list(runner._tasks.values()):
            task.cancel()
        await asyncio.gather(*runner._tasks.values(), return_exceptions=True)

    asyncio.run(scenario())


# ---- API -------------------------------------------------------------------


def _body(pid, **fields) -> dict:
    return {
        "project_id": pid,
        "name": "renovate",
        "cron": "7 9 * * *",
        "timezone": "Europe/Amsterdam",
        "title": "Review Renovate PRs",
        "kind": "info",
        **fields,
    }


def test_agent_reads_and_is_refused_writes_human_manages(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    with TestClient(app) as c:
        agent = {"Authorization": "Bearer fubal_legacy"}
        made = c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"})
        human = {"Authorization": f"Bearer {made.json()['token']}"}
        pid = _project(app.state.engine)

        created = c.post("/api/v1/schedules", json=_body(pid), headers=human)
        assert created.status_code == 201
        sid = created.json()["id"]

        # the agent reads, and is refused every write
        assert c.get("/api/v1/schedules", headers=agent).status_code == 200
        assert c.get(f"/api/v1/schedules/{sid}", headers=agent).json()["name"] == "renovate"
        assert c.post("/api/v1/schedules", json=_body(pid), headers=agent).status_code == 403
        refused = c.patch(f"/api/v1/schedules/{sid}", json={"enabled": False}, headers=agent)
        assert refused.status_code == 403
        assert c.delete(f"/api/v1/schedules/{sid}", headers=agent).status_code == 403

        # the human edits, pauses and deletes
        edited = c.patch(f"/api/v1/schedules/{sid}", json={"title": "New"}, headers=human)
        assert edited.status_code == 200 and edited.json()["title"] == "New"
        paused = c.patch(f"/api/v1/schedules/{sid}", json={"enabled": False}, headers=human)
        assert paused.json()["enabled"] is False and paused.json()["next_run"] is None
        assert c.delete(f"/api/v1/schedules/{sid}", headers=human).status_code == 204
        assert c.get(f"/api/v1/schedules/{sid}", headers=human).status_code == 404
        assert c.get("/api/v1/schedules", headers=human).json() == []


def test_api_validation(client):
    pid = _project(client.app.state.engine)
    for bad in (
        {"cron": "@daily"},
        {"cron": "0 0 31 2 *"},
        {"timezone": "Mars/Olympus"},
        {"project_id": "nope"},
        {"kind": "chore"},
        {"input_block": {"kind": "open_prs", "prefix": "renovate/"}},
    ):
        assert client.post("/api/v1/schedules", json=_body(pid, **bad)).status_code == 422, bad
    created = client.post("/api/v1/schedules", json=_body(pid, input_block=None))
    assert created.status_code == 201 and created.json()["input_block"] is None
    sid = created.json()["id"]
    with Session(client.app.state.engine) as db:
        assert db.get(Schedule, sid).input_block is None
    for bad in ({"cron": "x"}, {"timezone": "No/Where"}, {"kind": "x"}, {"input_block": "{}"}):
        res = client.patch(f"/api/v1/schedules/{sid}", json=bad)
        assert res.status_code == 422, bad
    assert client.get(f"/api/v1/schedules/{sid}").json()["cron"] == "7 9 * * *"
    assert client.patch("/api/v1/schedules/nope", json={"name": "x"}).status_code == 404
    assert client.delete("/api/v1/schedules/nope").status_code == 404


def _anchor(engine, sid) -> datetime:
    with Session(engine) as db:
        return db.get(Schedule, sid).anchor_at.replace(tzinfo=UTC)


def _set_anchor(engine, sid, at) -> None:
    with Session(engine) as db:
        schedule = db.get(Schedule, sid)
        schedule.anchor_at = at
        db.add(schedule)
        db.commit()


def test_anchor_resets_on_reenable_and_cron_or_timezone_change(client):
    engine = client.app.state.engine
    client.portal.call(client.app.state.story_runner.stop)
    sid = client.post("/api/v1/schedules", json=_body(_project(engine))).json()["id"]
    assert _anchor(engine, sid) > ANCHOR  # created now: nothing fires retroactively

    for change in ({"title": "t"}, {"enabled": False}, {"cron": "7 9 * * *"}):
        _set_anchor(engine, sid, ANCHOR)
        client.patch(f"/api/v1/schedules/{sid}", json=change)
        assert _anchor(engine, sid) == ANCHOR, change
    for change in ({"enabled": True}, {"cron": "8 9 * * *"}, {"timezone": "UTC"}):
        _set_anchor(engine, sid, ANCHOR)
        client.patch(f"/api/v1/schedules/{sid}", json=change)
        assert _anchor(engine, sid) > ANCHOR, change


def test_api_shows_next_run_last_run_and_skips(client):
    engine = client.app.state.engine
    client.portal.call(client.app.state.story_runner.stop)
    pid = _project(engine)
    other = client.post("/api/v1/schedules", json=_body(_project(engine, "q"), name="other"))
    sid = client.post("/api/v1/schedules", json=_body(pid)).json()["id"]

    fresh = client.get(f"/api/v1/schedules/{sid}").json()
    assert fresh["last_run"] is None and fresh["skip_count"] == 0 and fresh["firings"] == []
    assert datetime.fromisoformat(fresh["next_run"]) > datetime.now(UTC)

    first = datetime.now(UTC) + timedelta(days=2)
    schedules.fire_due(engine, first)
    schedules.fire_due(engine, first + timedelta(days=1))
    (story,) = _stories(engine, sid)
    assert client.get(f"/api/v1/stories/{story.id}").json()["schedule_id"] == sid

    listed = client.get("/api/v1/schedules", params={"project_id": pid}).json()
    assert [s["id"] for s in listed] == [sid]
    assert len(client.get("/api/v1/schedules").json()) == 2
    shown = listed[0]
    assert shown["last_run"] == {
        "fired_at": first.isoformat(), "story_id": story.id, "outcome": "queued",
    }
    assert shown["skip_count"] == 1
    assert [(f["outcome"], f["story_id"], f["reason"]) for f in shown["firings"]] == [
        ("skipped", None, f"skipped: previous run {story.id} still open"),
        ("filed", story.id, None),
    ]
    assert datetime.fromisoformat(shown["next_run"]) > first + timedelta(days=1)

    # last_run shows the story's current status
    _set_status(engine, story.id, StoryStatus.DONE)
    assert client.get(f"/api/v1/schedules/{sid}").json()["last_run"]["outcome"] == "done"

    # delete removes the firings; the story keeps its schedule_id
    assert client.delete(f"/api/v1/schedules/{sid}").status_code == 204
    assert _firings(engine, sid) == []
    assert client.get(f"/api/v1/stories/{story.id}").json()["schedule_id"] == sid
    assert len(_firings(engine, other.json()["id"])) == 2
