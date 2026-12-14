"""Coordinator tasks: story kind task (create_task, complete_story, no pipeline)."""

import asyncio

import pytest
from sqlmodel import Session, select

from app import mcp_tools
from app.models import Epic, EpicProject, Project, Story, StoryEvent, StoryNote, StoryStatus
from app.runner import queued_pickup_order
from tests.test_slots import add_story, make_runner, status_of

REFUSAL = "tasks have no pipeline; close with complete_story"


def _seed(client, coordinator=None, name="proj"):
    with Session(client.app.state.engine) as db:
        project = Project(name=name, root=f"/tmp/{name}", coordinator=coordinator)
        epic = Epic(title="E1")
        db.add(project)
        db.add(epic)
        db.commit()
        return project.id, epic.id


def _parent(client, project_id, epic_id):
    with Session(client.app.state.engine) as db:
        story = Story(
            title="parent", status=StoryStatus.BACKLOG, model="echo/dev",
            project_id=project_id, epic_id=epic_id,
        )
        db.add(story)
        db.commit()
        return story.id


def _task(client, **body):
    return client.post("/api/v1/stories/tasks", json={"title": "Deploy it", **body})


def _epic_rank(client, eid, pid):
    with Session(client.app.state.engine) as db:
        rows = db.exec(
            select(EpicProject).where(EpicProject.epic_id == eid, EpicProject.project_id == pid)
        ).all()
        assert len(rows) == 1
        return rows[0].rank


def test_create_task_links_new_epic_after_top_rank(client):
    pid, eid = _seed(client)
    qid, qeid = _seed(client, name="other")
    with Session(client.app.state.engine) as db:
        e2, e3 = Epic(title="E2"), Epic(title="E3")
        db.add(e2)
        db.add(e3)
        db.commit()
        db.add(EpicProject(epic_id=e2.id, project_id=pid, rank=3))
        db.add(EpicProject(epic_id=e3.id, project_id=pid, rank=7))
        db.add(EpicProject(epic_id=qeid, project_id=qid, rank=50))
        db.commit()
    res = _task(client, project=pid, epic=eid)
    assert res.status_code == 201, res.text
    assert _epic_rank(client, eid, pid) == 8


def test_create_task_first_epic_link_gets_rank_one(client):
    pid, eid = _seed(client)
    res = _task(client, project=pid, epic=eid)
    assert res.status_code == 201, res.text
    assert _epic_rank(client, eid, pid) == 1


def test_task_with_parent_inherits_project_and_epic(client):
    pid, eid = _seed(client)
    parent = _parent(client, pid, eid)
    res = _task(client, parent_story=parent, due="2026-12-01")
    assert res.status_code == 201, res.text
    task = res.json()
    assert (task["kind"], task["status"]) == ("task", "backlog")
    assert (task["project_id"], task["epic_id"]) == (pid, eid)
    assert task["parent_story_id"] == parent
    assert task["due"] == "2026-12-01"


def test_task_without_parent_needs_project_and_epic(client):
    pid, eid = _seed(client)
    ok = _task(client, project=pid, epic=eid)
    assert ok.status_code == 201, ok.text
    assert ok.json()["epic_id"] == eid
    assert _task(client, project=pid).status_code == 422
    assert _task(client, project=pid, epic="nope").status_code == 422
    assert _task(client, epic=eid).status_code == 422


def test_parent_must_exist_and_project_must_match(client):
    pid, eid = _seed(client)
    other, _ = _seed(client, name="other")
    assert _task(client, parent_story="missing").status_code == 404
    parent = _parent(client, pid, eid)
    res = _task(client, parent_story=parent, project=other)
    assert res.status_code == 422
    assert pid in res.json()["detail"] and other in res.json()["detail"]
    assert _task(client, parent_story=parent, project=pid).status_code == 201


def test_default_assignee(client):
    pid, eid = _seed(client, coordinator="Lead")
    bare, eid2 = _seed(client, name="bare")
    assert _task(client, project=pid, epic=eid).json()["assignee"] == "Lead"
    assert _task(client, project=bare, epic=eid2).json()["assignee"] == "owner"
    assert _task(client, project=pid, epic=eid, assignee="sam").json()["assignee"] == "sam"


def test_parent_lists_tasks_full_and_compact(client):
    pid, eid = _seed(client)
    parent = _parent(client, pid, eid)
    task = _task(client, parent_story=parent, due="2026-12-01").json()
    want = {
        "id": task["id"], "title": "Deploy it", "status": "backlog",
        "assignee": "owner", "due": "2026-12-01",
    }
    assert client.get(f"/api/v1/stories/{parent}").json()["tasks"] == [want]
    compact = client.get(f"/api/v1/stories/{parent}?view=compact").json()
    assert compact["tasks"] == [want]
    assert task["id"] in mcp_tools._compact_text(compact)
    assert client.get(f"/api/v1/stories/{task['id']}").json()["tasks"] == []


@pytest.mark.parametrize("action", ["queue", "approve", "reject", "retry"])
def test_pipeline_actions_refuse_a_task(client, action):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    body = {"reason": "no", "by": "x"} if action == "reject" else {}
    if action == "retry":
        body = {"stage": "queued"}
    res = client.post(f"/api/v1/stories/{task['id']}/{action}", json=body)
    assert res.status_code == 409
    assert res.json()["detail"] == REFUSAL
    assert client.get(f"/api/v1/stories/{task['id']}").json()["status"] == "backlog"


def test_scheduler_and_boot_resume_never_pick_a_task(tmp_path, gateway):
    runner = make_runner(tmp_path, gateway)
    ids = [
        add_story(runner, "t-queued", StoryStatus.QUEUED, kind="task"),
        add_story(runner, "t-exec", StoryStatus.EXECUTING, kind="task"),
        add_story(runner, "t-review", StoryStatus.AI_REVIEW, kind="task"),
    ]

    async def scenario():
        for _ in range(5):
            await runner._tick(1)

    asyncio.run(scenario())
    runner._mark_resumed_orphans()
    assert [status_of(runner, i) for i in ids] == ["queued", "executing", "ai_review"]
    assert not gateway.calls
    with Session(runner.engine) as db:
        assert queued_pickup_order(db) == []
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id.in_(ids))).all()
        assert [e for e in events if e.kind in ("status", "note")] == []


def test_dependency_cascade_skips_a_task(tmp_path, gateway):
    runner = make_runner(tmp_path, gateway)
    dep = add_story(runner, "dep", StoryStatus.FAILED)
    sid = add_story(runner, "task", StoryStatus.BACKLOG, kind="task", depends_on=f'["{dep}"]')
    runner._cascade_failure(dep, "boom")
    assert status_of(runner, sid) == StoryStatus.BACKLOG


@pytest.mark.parametrize("note", [None, "", "   \n"])
def test_complete_needs_a_note(client, note):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    body = {} if note is None else {"note": note}
    res = client.post(f"/api/v1/stories/{task['id']}/complete", json=body)
    assert res.status_code == 422
    assert client.get(f"/api/v1/stories/{task['id']}").json()["status"] == "backlog"


def test_complete_stores_note_and_status_event(client):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    res = client.post(f"/api/v1/stories/{task['id']}/complete", json={"note": " deployed v3 "})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "done"
    with Session(client.app.state.engine) as db:
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == task["id"])).all()
        assert [n.body for n in notes] == ["deployed v3"]
        events = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == task["id"], StoryEvent.kind == "status")
        ).all()
        assert any('"from": "backlog"' in e.data and '"to": "done"' in e.data for e in events)


def test_complete_refuses_a_task_that_is_not_open(client):
    pid, eid = _seed(client)
    task = _task(client, project=pid, epic=eid).json()
    url = f"/api/v1/stories/{task['id']}/complete"
    assert client.post(url, json={"note": "done"}).status_code == 200
    again = client.post(url, json={"note": "again"})
    assert again.status_code == 409
    assert "done" in again.json()["detail"]


def test_complete_refuses_a_code_story(client):
    pid, eid = _seed(client)
    parent = _parent(client, pid, eid)
    res = client.post(f"/api/v1/stories/{parent}/complete", json={"note": "x"})
    assert res.status_code == 409


def test_mcp_tools_exist():
    names = {fn.__name__ for fn in mcp_tools.TOOLS}
    assert {"create_task", "complete_story"} <= names
