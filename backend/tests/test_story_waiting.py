"""Story.waiting_on / waiting_question / waiting_since: PATCH, MCP and auto-clear."""

import asyncio

from sqlmodel import Session, select

from app import mcp_tools as mcp
from app.models import Project, Story, StoryEvent

API = "/api/v1/stories"


def _story(client) -> str:
    return client.post(API, json={"title": "t"}).json()["id"]


def _wait(client, sid, on="owner", question="Which option?"):
    return client.patch(f"{API}/{sid}", json={"waiting_on": on, "waiting_question": question})


def _set_status(client, sid, status):
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.status = status
        db.add(story)
        db.commit()


def test_set_then_get_returns_fields(client):
    sid = _story(client)
    res = _wait(client, sid)
    assert res.status_code == 200, res.text
    got = client.get(f"{API}/{sid}").json()
    assert got["waiting_on"] == "owner"
    assert got["waiting_question"] == "Which option?"
    assert got["waiting_since"]


def test_bad_questions_are_400(client):
    sid = _story(client)
    for question in (None, "", "a\nb", "a\rb", "x" * 301):
        body = {"waiting_on": "owner"}
        if question is not None:
            body["waiting_question"] = question
        assert client.patch(f"{API}/{sid}", json=body).status_code == 400, question
    assert _wait(client, sid, question="x" * 300).status_code == 200


def test_unknown_name_lists_valid_names(client):
    with Session(client.app.state.engine) as db:
        db.add(Project(name="p", root="/tmp/p", coordinator=" Zed "))
        db.commit()
    sid = _story(client)
    res = _wait(client, sid, on="nobody")
    assert res.status_code == 400
    detail = res.json()["detail"]
    assert "owner" in detail and "Zed" in detail
    assert _wait(client, sid, on="Zed").status_code == 200


def test_waiting_with_other_fields_is_400(client):
    sid = _story(client)
    res = client.patch(
        f"{API}/{sid}",
        json={"waiting_on": "owner", "waiting_question": "q", "title": "new"},
    )
    assert res.status_code == 400


def test_explicit_null_clears_and_records_event(client):
    sid = _story(client)
    _wait(client, sid)
    res = client.patch(f"{API}/{sid}", json={"waiting_on": None})
    assert res.status_code == 200, res.text
    got = client.get(f"{API}/{sid}").json()
    assert got["waiting_on"] is None
    assert got["waiting_question"] is None
    assert got["waiting_since"] is None
    with Session(client.app.state.engine) as db:
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
    assert any('"cleared"' in e.data for e in events)


def test_status_change_clears_fields(client):
    sid = _story(client)
    _wait(client, sid)
    _set_status(client, sid, "queued")
    got = client.get(f"{API}/{sid}").json()
    assert got["waiting_on"] is None
    assert got["waiting_question"] is None
    assert got["waiting_since"] is None


def test_settable_in_human_review(client):
    sid = _story(client)
    _set_status(client, sid, "human_review")
    assert _wait(client, sid).status_code == 200
    assert client.get(f"{API}/{sid}").json()["waiting_on"] == "owner"


def test_mcp_set_waiting_sets_and_clears(client, monkeypatch):
    sid = _story(client)

    async def fake_patch(path, body=None):
        res = client.patch(f"/api/v1{path}", json=body)
        if res.status_code >= 400:
            raise RuntimeError(res.text)
        return res.json()

    monkeypatch.setattr(mcp, "_patch", fake_patch)
    asyncio.run(mcp.set_waiting(sid, "owner", "Which option?"))
    assert client.get(f"{API}/{sid}").json()["waiting_on"] == "owner"
    asyncio.run(mcp.set_waiting(sid, "", ""))
    assert client.get(f"{API}/{sid}").json()["waiting_on"] is None
    assert "set_waiting failed" in asyncio.run(mcp.set_waiting(sid, "owner", ""))
