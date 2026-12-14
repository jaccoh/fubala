"""Intake 1: the `unrefined` status is inert. No scheduler tick, queue,
approve, retry, respec or dependency cascade touches such a story."""

import asyncio
import json

from sqlmodel import Session, select

from app import mcp_tools
from app.models import Story, StoryEvent, StoryStatus
from app.routers.stories import UNREFINED_DETAIL
from app.runner import queued_pickup_order
from tests.test_slots import add_story, make_runner, status_of

DETAIL = "story is unrefined: the project coordinator must accept it first"


def _events(runner, sid):
    with Session(runner.engine) as db:
        return list(db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)))


def test_status_value():
    assert StoryStatus.UNREFINED == "unrefined"
    assert StoryStatus.UNREFINED in StoryStatus.ALL
    assert UNREFINED_DETAIL == DETAIL


def test_ticks_never_pick_unrefined(tmp_path, gateway):
    runner = make_runner(tmp_path, gateway)
    sid = add_story(runner, "raw idea", StoryStatus.UNREFINED)

    async def scenario():
        for _ in range(10):
            await runner._tick(1)

    asyncio.run(scenario())
    assert status_of(runner, sid) == StoryStatus.UNREFINED
    assert not [e for e in _events(runner, sid) if e.kind == "status"]
    assert not gateway.calls
    with Session(runner.engine) as db:
        assert queued_pickup_order(db) == []


def test_cascade_leaves_unrefined_dependent(tmp_path, gateway):
    runner = make_runner(tmp_path, gateway)
    dep = add_story(runner, "dep", StoryStatus.FAILED)
    sid = add_story(runner, "raw", StoryStatus.UNREFINED, depends_on=json.dumps([dep]))
    runner._cascade_failure(dep, "boom")
    assert status_of(runner, sid) == StoryStatus.UNREFINED


def _unrefined(client, project_id=None) -> str:
    with Session(client.app.state.engine) as db:
        story = Story(
            title="raw", status=StoryStatus.UNREFINED, model="echo/dev", project_id=project_id
        )
        db.add(story)
        db.commit()
        return story.id


def test_queue_approve_retry_respec_refuse(client):
    sid = _unrefined(client)
    for action, body in (
        ("queue", None),
        ("approve", {"spec": "a spec"}),
    ):
        res = client.post(f"/api/v1/stories/{sid}/{action}", json=body)
        assert res.status_code == 409, res.text
        assert res.json()["detail"] == DETAIL
    for action, body in (("retry", {"stage": "queued"}), ("re-spec", {})):
        res = client.post(f"/api/v1/stories/{sid}/{action}", json=body)
        assert res.status_code == 409, res.text
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "unrefined"


def test_list_filters(client, tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    res = client.post("/api/v1/projects", json={"name": "p", "root": str(root)})
    assert res.status_code in (200, 201), res.text
    pid = res.json()["id"]
    sid = _unrefined(client, pid)
    other = client.post("/api/v1/stories", json={"title": "plain", "project_id": pid}).json()["id"]

    backlog = client.get("/api/v1/stories", params={"status": "backlog"}).json()
    assert sid not in [s["id"] for s in backlog]
    assert other in [s["id"] for s in backlog]

    rest = client.get("/api/v1/stories", params={"status": "unrefined", "project": pid})
    assert rest.status_code == 200, rest.text
    assert [s["id"] for s in rest.json()] == [sid]

    via_tool = json.loads(
        asyncio.run(mcp_tools.list_stories(status="unrefined", project=pid, raw=True))
    )
    assert [s["id"] for s in via_tool] == [sid]
