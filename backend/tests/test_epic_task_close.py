"""An epic cannot close while it holds an open task."""

import pytest
from sqlmodel import Session, select

from app import promote
from app.models import Epic, EpicEvent, Story
from tests.test_tasks import _seed, _task


def _status(client, eid):
    with Session(client.app.state.engine) as db:
        return db.get(Epic, eid).status


@pytest.mark.parametrize("status", ["done", "archived"])
def test_open_task_blocks_close(client, status):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    res = client.patch(f"/api/v1/epics/{eid}", json={"status": status})
    assert res.status_code == 409
    assert task["id"] in res.json()["detail"] and "Deploy it" in res.json()["detail"]
    assert _status(client, eid) == "open"


@pytest.mark.parametrize("status", ["done", "archived"])
def test_completed_task_allows_close(client, status):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    done = client.post(f"/api/v1/stories/{task['id']}/complete", json={"note": "shipped"})
    assert done.status_code == 200, done.text
    assert client.patch(f"/api/v1/epics/{eid}", json={"status": status}).status_code == 200


@pytest.mark.parametrize("status", ["done", "archived"])
def test_epic_without_tasks_closes(client, status):
    _, eid = _seed(client)
    assert client.patch(f"/api/v1/epics/{eid}", json={"status": status}).status_code == 200


def test_abandon_refused_with_open_task(client):
    pid, eid = _seed(client)
    with Session(client.app.state.engine) as db:
        db.get(Epic, eid).target_branch = "proto/x"
        db.commit()
    task = _task(client, project=pid, epic=eid).json()
    res = client.post(f"/api/v1/epics/{eid}/abandon")
    assert res.status_code == 409
    assert task["id"] in res.json()["detail"]
    assert _status(client, eid) == "open"


def test_promote_blocked_by_open_task(client):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    with Session(client.app.state.engine) as db:
        epic = db.get(Epic, eid)
        epic.target_branch = "proto/x"
        story = Story(title="promote", project_id=pid, epic_id=eid, promote_of_epic=eid)
        db.add(epic)
        db.add(story)
        db.commit()
        assert promote.on_story_done(db, story) is None
        db.commit()
        assert db.get(Epic, eid).status == "open"
        event = db.exec(
            select(EpicEvent).where(EpicEvent.kind == "promote_close_blocked")
        ).one()
        assert task["id"] in event.data
