"""Patience instead of polling: GET /stories filters, the wait-for-events
long-poll route and its MCP tool, the train_red event and the rules text."""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta

from sqlmodel import Session

from app import mcp_tools
from app.db import session_scope
from app.events import bus
from app.models import Project, ReviewCycle, Story, StoryEvent, TrainBatch, TrainBatchState


def _project(client, tmp_path, name: str) -> str:
    root = tmp_path / name
    root.mkdir()
    res = client.post("/api/v1/projects", json={"name": name, "root": str(root)})
    assert res.status_code in (200, 201), res.text
    return res.json()["id"]


def _story(client, title: str, project_id: str | None = None) -> str:
    body = {"title": title}
    if project_id:
        body["project_id"] = project_id
    res = client.post("/api/v1/stories", json=body)
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _set_status(client, sid: str, status: str) -> None:
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.status = status
        story.updated_at = datetime.now(UTC)
        db.add(story)


def _status_event(client, sid: str, to: str, publish: bool = True) -> None:
    with session_scope(client.app.state.engine) as db:
        db.add(
            StoryEvent(
                story_id=sid, kind="status", data=json.dumps({"from": "x", "to": to})
            )
        )
    if publish:
        bus.publish("story", {"story": {"id": sid}})


def _wait(client, **params) -> dict:
    res = client.get("/api/v1/stories/wait-for-events", params=params)
    assert res.status_code == 200, res.text
    return res.json()


# ---- GET /stories filters ---------------------------------------------------


def test_list_stories_status_alias_project_and_updated_since(client, tmp_path):
    p1 = _project(client, tmp_path, "one")
    p2 = _project(client, tmp_path, "two")
    old = _story(client, "old", p1)
    queued = _story(client, "queued", p1)
    other = _story(client, "other", p2)
    # scheduler hard-off: the live scheduler (0.05 s poll) picks up any QUEUED
    # story and moves it on, so the direct status write below would vanish
    client.portal.call(client.app.state.story_runner.stop)
    _set_status(client, queued, "queued")
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, old)
        story.updated_at = datetime.now(UTC) - timedelta(days=2)
        db.add(story)

    got = client.get("/api/v1/stories", params={"status": "queued"}).json()
    assert [s["id"] for s in got] == [queued]
    via_tool = json.loads(asyncio.run(mcp_tools.list_stories(status="queued", raw=True)))
    assert [s["id"] for s in via_tool] == [queued]

    got = client.get("/api/v1/stories", params={"project": p1}).json()
    assert {s["id"] for s in got} == {old, queued}

    since = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    got = client.get("/api/v1/stories", params={"updated_since": since}).json()
    assert {s["id"] for s in got} == {queued, other}
    via_tool = json.loads(
        asyncio.run(mcp_tools.list_stories(project=p1, updated_since=since, raw=True))
    )
    assert [s["id"] for s in via_tool] == [queued]

    assert client.get("/api/v1/stories", params={"status": "nope"}).status_code == 400
    assert client.get("/api/v1/stories", params={"updated_since": "x"}).status_code == 400


# ---- wait-for-events --------------------------------------------------------


def test_event_during_wait_returns_early_with_gate_stage(client):
    sid = _story(client, "gated")
    start = _wait(client, timeout_s=0)["cursor"]
    timer = threading.Timer(0.3, _status_event, (client, sid, "human_review"))
    timer.start()
    t0 = time.monotonic()
    out = _wait(client, since_cursor=start, timeout_s=30)
    timer.join()
    assert time.monotonic() - t0 < 3  # woken by the bus, not the recheck
    [event] = out["events"]
    assert event["kind"] == "gate" and event["stage"] == "spec"
    assert event["story_id"] == sid and event["title"] == "gated"
    assert set(event) == {"id", "story_id", "title", "project_id", "kind", "stage", "reason"}

    with session_scope(client.app.state.engine) as db:
        db.add(StoryEvent(story_id=sid, kind="spec_approved", data="{}"))
    _status_event(client, sid, "human_review")
    out = _wait(client, since_cursor=out["cursor"], timeout_s=0)
    assert [e["stage"] for e in out["events"]] == ["code"]


def test_no_event_returns_empty_at_the_timeout(client):
    t0 = time.monotonic()
    out = _wait(client, timeout_s=1)
    elapsed = time.monotonic() - t0
    assert out["events"] == []
    assert 0.9 <= elapsed < 5


def test_cursor_resumes_without_loss_or_duplicates(client):
    sid = _story(client, "cursor")
    cursor = _wait(client, timeout_s=0)["cursor"]
    _status_event(client, sid, "landing")
    _status_event(client, sid, "queued")  # not a wait kind: scanned, skipped
    _status_event(client, sid, "done")
    first = _wait(client, since_cursor=cursor, timeout_s=0)
    assert [e["kind"] for e in first["events"]] == ["landing", "done"]
    second = _wait(client, since_cursor=first["cursor"], timeout_s=0)
    assert second["events"] == [] and second["cursor"] == first["cursor"]
    _status_event(client, sid, "failed")
    third = _wait(client, since_cursor=second["cursor"], timeout_s=0)
    assert [e["kind"] for e in third["events"]] == ["failed"]


def test_project_and_kinds_filters(client, tmp_path):
    p1 = _project(client, tmp_path, "one")
    p2 = _project(client, tmp_path, "two")
    mine = _story(client, "mine", p1)
    theirs = _story(client, "theirs", p2)
    cursor = _wait(client, timeout_s=0)["cursor"]
    _status_event(client, theirs, "done")
    _status_event(client, mine, "done")
    _status_event(client, mine, "landing")
    out = _wait(client, since_cursor=cursor, project=p1, timeout_s=0)
    assert [(e["story_id"], e["kind"]) for e in out["events"]] == [
        (mine, "done"),
        (mine, "landing"),
    ]
    out = _wait(client, since_cursor=cursor, project=p1, kinds="landing", timeout_s=0)
    assert [e["kind"] for e in out["events"]] == ["landing"]


def test_deliberate_fail_and_timeout_bounds(client):
    sid = _story(client, "deliberate")
    cursor = _wait(client, timeout_s=0)["cursor"]
    _set_status(client, sid, "failed")
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.fail_kind = "deliberate"
        db.add(story)
    _status_event(client, sid, "failed")
    out = _wait(client, since_cursor=cursor, timeout_s=0)
    assert [e["kind"] for e in out["events"]] == ["failed_deliberate"]

    res = client.get("/api/v1/stories/wait-for-events", params={"timeout_s": 1501})
    assert res.status_code == 422


def test_failed_review_story_names_its_open_cycle(client, tmp_path):
    pid = _project(client, tmp_path, "review")
    review = _story(client, "review", pid)
    other = _story(client, "other", pid)
    with session_scope(client.app.state.engine) as db:
        cycle = ReviewCycle(project_id=pid, from_sha="a", to_sha="b", review_story_id=review)
        db.add(cycle)
        db.flush()
        cycle_id = cycle.id
    cursor = _wait(client, timeout_s=0)["cursor"]
    for sid in (review, other):
        _set_status(client, sid, "failed")
        _status_event(client, sid, "failed")
    out = _wait(client, since_cursor=cursor, timeout_s=0)
    by_story = {e["story_id"]: e for e in out["events"]}
    assert by_story[review]["kind"] == "failed"
    assert by_story[review]["review_cycle"] == cycle_id
    assert by_story[other]["kind"] == "failed"
    assert "review_cycle" not in by_story[other]
    text = asyncio.run(mcp_tools.wait_for_events(since_cursor=cursor, timeout_s=0))
    assert [f"review_cycle: {cycle_id}" in line for line in text.splitlines()[:2]] == [True, False]

    # a deliberate fail carries it too; a closed cycle is not named
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, review)
        story.fail_kind = "deliberate"
        db.add(story)
    out = _wait(client, since_cursor=cursor, kinds="failed_deliberate", timeout_s=0)
    assert [e["review_cycle"] for e in out["events"]] == [cycle_id]
    with session_scope(client.app.state.engine) as db:
        cycle = db.get(ReviewCycle, cycle_id)
        cycle.status = "done"
        db.add(cycle)
    out = _wait(client, since_cursor=cursor, kinds="failed_deliberate", timeout_s=0)
    assert "review_cycle" not in out["events"][0]


def test_split_saves_train_red_seen_by_wait_for_events(client, tmp_path, monkeypatch):
    from app import train

    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    pid = _project(client, tmp_path, "train")
    a = _story(client, "a", pid)
    b = _story(client, "b", pid)
    cursor = _wait(client, timeout_s=0)["cursor"]
    with Session(client.app.state.engine) as db:
        batch = TrainBatch(
            project_id=pid, state=TrainBatchState.OPEN, story_ids=json.dumps([a, b])
        )
        db.add(batch)
        db.commit()
        train._split(db, db.get(Project, pid), batch, "ci red " + "x" * 300)
    out = _wait(client, since_cursor=cursor, kinds="train_red", timeout_s=0)
    assert [(e["story_id"], e["kind"]) for e in out["events"]] == [
        (a, "train_red"),
        (b, "train_red"),
    ]
    assert len(out["events"][0]["reason"]) == 200


def test_post_merge_red_seen_by_wait_for_events(client, tmp_path):
    p1 = _project(client, tmp_path, "pm1")
    p2 = _project(client, tmp_path, "pm2")
    a = _story(client, "a", p1)
    b = _story(client, "b", p2)
    cursor = _wait(client, timeout_s=0)["cursor"]
    with session_scope(client.app.state.engine) as db:
        for sid in (a, b):
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="post_merge_red",
                    data=json.dumps({"run_id": "r", "head_sha": "h", "reason": "boom"}),
                )
            )
    out = _wait(client, since_cursor=cursor, timeout_s=0)
    assert [(e["story_id"], e["kind"], e["reason"]) for e in out["events"]] == [
        (a, "post_merge_red", "boom"),
        (b, "post_merge_red", "boom"),
    ]
    assert out["events"][0]["project_id"] == p1
    out = _wait(client, since_cursor=cursor, kinds="post_merge_red", timeout_s=0)
    assert len(out["events"]) == 2
    out = _wait(client, since_cursor=cursor, kinds="post_merge_red", project=p2, timeout_s=0)
    assert [e["story_id"] for e in out["events"]] == [b]
    out = _wait(client, since_cursor=cursor, kinds="done", timeout_s=0)
    assert out["events"] == []
    res = client.get("/api/v1/stories/wait-for-events", params={"kinds": "bogus"})
    assert res.status_code == 400
    assert "post_merge_red" in (mcp_tools.wait_for_events.__doc__ or "")


def test_wait_for_events_tool_renders_lines_and_cursor(client):
    sid = _story(client, "tool")
    cursor = _wait(client, timeout_s=0)["cursor"]
    _status_event(client, sid, "done")
    text = asyncio.run(mcp_tools.wait_for_events(since_cursor=cursor, timeout_s=0))
    lines = text.splitlines()
    assert sid in lines[0] and "done" in lines[0] and "tool" in lines[0]
    assert lines[-1] == f"cursor: {cursor + 1}"


def test_wait_for_story_clamps_the_timeout(monkeypatch):
    async def fake_get(path):
        return {"id": "s", "title": "t", "status": "queued", "depends_on": []}

    monkeypatch.setattr(mcp_tools, "_get", fake_get)
    monkeypatch.setattr(mcp_tools, "WAIT_MAX_S", 1)
    out = asyncio.run(mcp_tools.wait_for_story("s", timeout_seconds=99999))
    assert out.startswith("timeout after 1s")


def test_instructions_name_the_patience_section(client):
    text = asyncio.run(mcp_tools.get_fubala_instructions())
    for phrase in ("Be patient, save tokens", "`wait_for_story`", "`wait_for_events`"):
        assert phrase in text


# ---- intake events ----------------------------------------------------------


def _coord_project(client, tmp_path, name: str) -> str:
    pid = _project(client, tmp_path, name)
    res = client.patch(f"/api/v1/projects/{pid}", json={"coordinator": "boss"})
    assert res.status_code == 200, res.text
    return pid


def _file(client, pid: str, title: str, **extra) -> str:
    res = client.post(
        "/api/v1/stories", json={"title": title, "project_id": pid, **extra}
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def test_unrefined_create_wakes_intake_wait(client, tmp_path):
    p1 = _coord_project(client, tmp_path, "p1")
    start = _wait(client, timeout_s=0)["cursor"]
    ids: list[str] = []
    timer = threading.Timer(
        0.3, lambda: ids.append(_file(client, p1, "intake me", filed_by="alice"))
    )
    timer.start()
    t0 = time.monotonic()
    out = _wait(client, kinds="intake", project=p1, since_cursor=start, timeout_s=30)
    timer.join()
    assert time.monotonic() - t0 < 5
    [event] = out["events"]
    assert event["kind"] == "intake"
    assert event["story_id"] == ids[0] and event["project_id"] == p1
    assert event["title"] == "intake me" and event["filed_by"] == "alice"


def test_backlog_create_emits_no_intake(client, tmp_path):
    p1 = _coord_project(client, tmp_path, "p1")
    start = _wait(client, timeout_s=0)["cursor"]
    _file(client, p1, "plain")
    assert _wait(client, kinds="intake", since_cursor=start, timeout_s=0)["events"] == []


def test_intake_respects_project_filter_and_default_kinds(client, tmp_path):
    p1 = _coord_project(client, tmp_path, "p1")
    p2 = _coord_project(client, tmp_path, "p2")
    start = _wait(client, timeout_s=0)["cursor"]
    sid = _file(client, p1, "in p1", filed_by="alice")
    other = _wait(client, kinds="intake", project=p2, since_cursor=start, timeout_s=0)
    assert other["events"] == []
    out = _wait(client, since_cursor=start, timeout_s=0)
    assert [(e["kind"], e["story_id"]) for e in out["events"]] == [("intake", sid)]
