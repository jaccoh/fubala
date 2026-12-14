"""Intake 3: accept and decline triage actions on an unrefined story."""

import asyncio
import json

import pytest
from sqlmodel import Session, select

from app import mcp_tools
from app.models import Story, StoryEvent, StoryStatus


def _project(client, tmp_path, coordinator):
    root = tmp_path / "p"
    root.mkdir()
    res = client.post("/api/v1/projects", json={"name": "p", "root": str(root)})
    assert res.status_code in (200, 201), res.text
    pid = res.json()["id"]
    if coordinator:
        res = client.patch(f"/api/v1/projects/{pid}", json={"coordinator": coordinator})
        assert res.status_code == 200, res.text
    return pid


def _story(client, pid, status=StoryStatus.UNREFINED) -> str:
    with Session(client.app.state.engine) as db:
        story = Story(title="raw", status=status, model="echo/dev", project_id=pid)
        db.add(story)
        db.commit()
        return story.id


def _get(client, sid):
    return client.get(f"/api/v1/stories/{sid}").json()


def test_accept_applies_edits(client, tmp_path):
    sid = _story(client, _project(client, tmp_path, "Alice"))
    res = client.post(
        f"/api/v1/stories/{sid}/accept",
        json={"by": "  aLICE ", "title": "New", "description": "D", "acceptance": "A"},
    )
    assert res.status_code == 200, res.text
    got = _get(client, sid)
    assert got["status"] == "backlog"
    assert (got["title"], got["description"], got["acceptance"]) == ("New", "D", "A")


def test_accept_without_edits_keeps_fields(client, tmp_path):
    sid = _story(client, _project(client, tmp_path, "Alice"))
    assert client.post(f"/api/v1/stories/{sid}/accept", json={"by": "alice"}).status_code == 200
    got = _get(client, sid)
    assert (got["status"], got["title"]) == ("backlog", "raw")


def test_decline_stores_reason_note(client, tmp_path):
    sid = _story(client, _project(client, tmp_path, "Alice"))
    res = client.post(f"/api/v1/stories/{sid}/decline", json={"by": "ALICE", "reason": "dup"})
    assert res.status_code == 200, res.text
    got = _get(client, sid)
    assert got["status"] == "superseded"
    assert [(n["author"], n["body"]) for n in got["notes"]] == [("ALICE", "Declined: dup")]


def test_decline_redacts_reason(client, tmp_path):
    sid = _story(client, _project(client, tmp_path, ""))
    secret = "sk-ant-api03-" + "a" * 40
    client.post(f"/api/v1/stories/{sid}/decline", json={"by": "x", "reason": f"key {secret}"})
    assert secret not in json.dumps(_get(client, sid)["notes"])


@pytest.mark.parametrize(
    ("action", "body"),
    [("accept", {}), ("decline", {"reason": "no"})],
)
def test_non_coordinator_403(client, tmp_path, action, body):
    sid = _story(client, _project(client, tmp_path, "Alice"))
    res = client.post(f"/api/v1/stories/{sid}/{action}", json={"by": "bob", **body})
    assert res.status_code == 403
    assert _get(client, sid)["status"] == "unrefined"


@pytest.mark.parametrize(
    ("action", "body"),
    [("accept", {}), ("decline", {"reason": "no"})],
)
def test_backlog_409(client, tmp_path, action, body):
    sid = _story(client, _project(client, tmp_path, "Alice"), StoryStatus.BACKLOG)
    res = client.post(f"/api/v1/stories/{sid}/{action}", json={"by": "bob", **body})
    assert res.status_code == 409
    assert "backlog" in res.json()["detail"]


@pytest.mark.parametrize(
    ("action", "body"),
    [("accept", {}), ("decline", {"reason": "no"})],
)
def test_empty_coordinator(client, tmp_path, action, body):
    sid = _story(client, _project(client, tmp_path, ""))
    assert (
        client.post(f"/api/v1/stories/{sid}/{action}", json={"by": " ", **body}).status_code == 422
    )
    assert (
        client.post(f"/api/v1/stories/{sid}/{action}", json={"by": "anyone", **body}).status_code
        == 200
    )


def test_validation_422(client, tmp_path):
    sid = _story(client, _project(client, tmp_path, ""))
    assert (
        client.post(f"/api/v1/stories/{sid}/accept", json={"by": "a", "title": " "}).status_code
        == 422
    )
    assert (
        client.post(f"/api/v1/stories/{sid}/decline", json={"by": "a", "reason": " "}).status_code
        == 422
    )


def test_mcp_tools(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    a, d = _story(client, pid), _story(client, pid)
    assert "refused" in asyncio.run(mcp_tools.accept_story(story_id=a, by=" "))
    assert "refused" in asyncio.run(mcp_tools.decline_story(story_id=d, by="", reason="x"))
    out = json.loads(
        asyncio.run(mcp_tools.accept_story(story_id=a, by="alice", title="T", raw=True))
    )
    assert (out["status"], out["title"]) == ("backlog", "T")
    out = json.loads(
        asyncio.run(mcp_tools.decline_story(story_id=d, by="alice", reason="r", raw=True))
    )
    assert out["status"] == "superseded"


def _filed(client, pid, status=StoryStatus.UNREFINED, **kw) -> str:
    with Session(client.app.state.engine) as db:
        story = Story(title="raw", status=status, model="echo/dev", project_id=pid, **kw)
        db.add(story)
        db.commit()
        return story.id


def _notes(client, sid):
    return [n["body"] for n in _get(client, sid).get("notes", [])]


def test_merge_into_happy_path(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    src = _filed(
        client, pid, description="Src desc", acceptance="Src acc", filed_by="bob",
    )
    tgt = _filed(client, pid, StoryStatus.BACKLOG)
    res = client.post(
        f"/api/v1/stories/{src}/merge_into", json={"by": "alice", "target": tgt}
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "superseded"
    note = "\n".join(_notes(client, tgt))
    for part in ("raw", "Src desc", "Src acc", "bob", src):
        assert part in note
    assert any(tgt in n for n in _notes(client, src))
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == src)).all()
    assert any(e.kind == "status" and tgt in e.data for e in rows)


def test_merge_into_truncates_note(client, tmp_path):
    pid = _project(client, tmp_path, "")
    src = _filed(client, pid, description="\u00e9" * 10000)
    tgt = _filed(client, pid, StoryStatus.BACKLOG)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "a", "target": tgt})
    assert res.status_code == 200, res.text
    assert len(_notes(client, tgt)[0].encode("utf-8")) <= 8192


def test_merge_into_missing_target_404(client, tmp_path):
    pid = _project(client, tmp_path, "")
    src = _story(client, pid)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "a", "target": "nope"})
    assert res.status_code == 404
    assert "nope" in res.json()["detail"]


@pytest.mark.parametrize(
    "status", [StoryStatus.UNREFINED, StoryStatus.DONE, StoryStatus.SUPERSEDED]
)
def test_merge_into_bad_target_409(client, tmp_path, status):
    pid = _project(client, tmp_path, "")
    src, tgt = _story(client, pid), _story(client, pid, status)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "a", "target": tgt})
    assert res.status_code == 409
    assert str(status) in res.json()["detail"]
    assert _get(client, src)["status"] == "unrefined"


def test_merge_into_self_409(client, tmp_path):
    pid = _project(client, tmp_path, "")
    src = _story(client, pid)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "a", "target": src})
    assert res.status_code == 409
    assert "itself" in res.json()["detail"]


def test_merge_into_source_not_unrefined_409(client, tmp_path):
    pid = _project(client, tmp_path, "")
    src, tgt = _story(client, pid, StoryStatus.BACKLOG), _story(client, pid, StoryStatus.BACKLOG)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "a", "target": tgt})
    assert res.status_code == 409


def test_merge_into_non_coordinator_403(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    src = _story(client, pid)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "mallory", "target": "x"})
    assert res.status_code == 403


def test_merge_into_mcp(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    src, tgt = _story(client, pid), _story(client, pid, StoryStatus.BACKLOG)
    assert "refused" in asyncio.run(mcp_tools.merge_into(story_id=src, target=tgt, by=" "))
    out = json.loads(
        asyncio.run(mcp_tools.merge_into(story_id=src, target=tgt, by="alice", raw=True))
    )
    assert out["status"] == "superseded"


def _with_dependent(client, pid, source) -> str:
    return _filed(
        client, pid, StoryStatus.BACKLOG, depends_on=json.dumps([source])
    )


def test_decline_refused_while_live_dependents(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    src = _filed(client, pid)
    dep = _with_dependent(client, pid, src)
    res = client.post(f"/api/v1/stories/{src}/decline", json={"by": "alice", "reason": "no"})
    assert res.status_code == 409
    assert f"{dep} (raw)" in res.json()["detail"]
    assert _get(client, src)["status"] == "unrefined"


def test_merge_into_refused_while_live_dependents(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    src = _filed(client, pid)
    tgt = _filed(client, pid, StoryStatus.BACKLOG)
    dep = _with_dependent(client, pid, src)
    res = client.post(f"/api/v1/stories/{src}/merge_into", json={"by": "alice", "target": tgt})
    assert res.status_code == 409
    assert f"{dep} (raw)" in res.json()["detail"]
    assert _get(client, src)["status"] == "unrefined"
    assert _notes(client, tgt) == []
