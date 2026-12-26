"""Post-merge check: pause_landing holds further lands after a red run."""

import asyncio
import json

import pytest
from conftest import git
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import runner as runner_module
from app import workspaces
from app.db import session_scope
from app.main import create_app
from app.models import PostMergeRun, Project, Story, StoryEvent, StoryStatus, utcnow
from tests.test_delivery_push import _green_statuses, _merge_calls, note_events
from tests.test_land_order import (
    _hand_driven,
    _lock_holder,
    _order_fake,
    _race_statuses,
    _three_landing,
    _updates,
)


def set_project(engine, pid, **fields):
    with session_scope(engine) as db:
        project = db.get(Project, pid)
        for k, v in fields.items():
            setattr(project, k, v)
        db.add(project)


def get_project(engine, pid):
    with Session(engine) as db:
        return db.get(Project, pid)


def run_post_merge(runner):
    asyncio.run(runner._post_merge_run(next(iter(_pids(runner)))))


def _pids(runner):
    with Session(runner.engine) as db:
        return [p.id for p in db.exec(select(Project)).all()]


def test_red_run_with_pause_landing_sets_fields(env):
    runner, engine, root, pid = env
    set_project(engine, pid, post_merge_on_red="pause_landing")
    run_post_merge(runner)
    head = git(root, "rev-parse", "HEAD").strip()
    project = get_project(engine, pid)
    assert project.landing_paused is True
    assert head[:7] in project.landing_pause_reason
    assert project.landing_pause_head == head
    first = project.landing_paused_at
    assert first is not None
    # a second red run keeps the pause start
    run_post_merge(runner)
    assert get_project(engine, pid).landing_paused_at == first


def test_red_run_with_alert_pauses_nothing(env):
    runner, engine, root, pid = env
    for value in ("alert", None):
        set_project(engine, pid, post_merge_on_red=value)
        run_post_merge(runner)
        project = get_project(engine, pid)
        assert not project.landing_paused
        assert project.landing_pause_reason is None


def test_green_run_clears_pause(env):
    runner, engine, root, pid = env
    set_project(engine, pid, post_merge_on_red="pause_landing")
    run_post_merge(runner)
    assert get_project(engine, pid).landing_paused
    set_project(engine, pid, post_merge_command="true")
    run_post_merge(runner)
    project = get_project(engine, pid)
    assert not project.landing_paused
    assert project.landing_pause_reason is None
    assert project.landing_paused_at is None
    assert project.landing_pause_head is None


def test_red_head_recheck_starts_run_and_polls_once_per_minute(env, monkeypatch):
    runner, engine, root, pid = env
    run_post_merge(runner)
    red_head = git(root, "rev-parse", "HEAD").strip()
    polls = []
    real = workspaces.default_branch_head

    def counting(*a, **k):
        polls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(workspaces, "default_branch_head", counting)
    (root / "f.txt").write_text("y\n")
    git(root, "commit", "-qam", "c1")
    new_head = git(root, "rev-parse", "HEAD").strip()

    async def tick():
        runner._start_post_merge_runs()
        pending = [t for t in runner._postmerge_tasks.values() if not t.done()]
        if pending:
            done, still = await asyncio.wait(pending, timeout=30)
            assert not still, "post-merge tasks still pending after 30 s"
        await asyncio.sleep(0)

    asyncio.run(tick())
    with Session(engine) as db:
        runs = db.exec(select(PostMergeRun).order_by(PostMergeRun.started_at)).all()
    assert [r.head_sha for r in runs] == [red_head, new_head]
    assert len(polls) == 1
    # a second tick within 60 s does not poll the head again
    asyncio.run(tick())
    assert len(polls) == 1


def _pause(runner, pid):
    set_project(
        runner.engine,
        pid,
        landing_paused=True,
        landing_pause_reason="post-merge check red on abc1234",
        landing_paused_at=utcnow(),
        landing_pause_head="abc1234" + "0" * 33,
    )


@pytest.mark.usefixtures("stub_proof")
def test_paused_push_story_is_held_and_merged_after_green(tmp_path, monkeypatch):
    server = _order_fake()
    try:
        with _three_landing(tmp_path, monkeypatch, server, "pause.db") as (
            client,
            pid,
            sids,
            _gw,
        ):
            runner = _hand_driven(client)
            _pause(runner, pid)
            server.statuses["h7"] = _race_statuses()
            server.statuses["h8"] = _race_statuses()
            server.statuses["h9"] = _race_statuses()
            for _ in range(4):
                runner._poll_landing_sync()
            assert not _merge_calls(server), server.requests
            assert [_updates(server, i) for i in (7, 8, 9)] == [0, 0, 0]
            assert _lock_holder(runner, pid) is None
            for sid in sids:
                detail = client.get(f"/api/v1/stories/{sid}").json()
                assert detail["status"] == "landing", detail
                notes = [n for n in note_events(detail) if n.get("land_paused")]
                assert len(notes) == 1, notes
                assert notes[0]["reason"] == "post-merge check red on abc1234"

            # a green run lifts the pause: the oldest story is updated again
            set_project(runner.engine, pid, post_merge_command="true")
            runner._draining = False
            repo_head = git(get_project(runner.engine, pid).root, "rev-parse", "HEAD").strip()
            asyncio.run(runner._post_merge_run(pid, head=repo_head))
            assert not get_project(runner.engine, pid).landing_paused
            runner._poll_landing_sync()
            assert sum(_updates(server, i) for i in (7, 8, 9)) >= 1, server.requests
            # PR 7 is up to date and green: a following tick merges it
            monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
            server.merge_base = "basehead2"
            server.statuses["h7-updated"] = _green_statuses()
            for _ in range(4):
                runner._poll_landing_sync()
            assert any("/pulls/7/merge" in m["path"] for m in _merge_calls(server)), server.requests
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_paused_externally_merged_pr_is_done(tmp_path, monkeypatch):
    server = _order_fake()
    try:
        with _three_landing(tmp_path, monkeypatch, server, "pause_merged.db") as (
            client,
            pid,
            sids,
            _gw,
        ):
            runner = _hand_driven(client)
            _pause(runner, pid)
            server.pulls[7]["merged"] = True
            runner._poll_landing_sync()
            assert client.get(f"/api/v1/stories/{sids[0]}").json()["status"] == "done"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def merge_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gate.db"))
    calls = []
    monkeypatch.setattr(workspaces, "merge", lambda *a, **k: calls.append(a))
    with TestClient(create_app()) as client:
        runner = client.app.state.story_runner
        client.portal.call(runner.stop)
        engine = runner.engine
        with session_scope(engine) as db:
            project = Project(
                name="m",
                root=str(tmp_path),
                landing_paused=True,
                landing_pause_reason="post-merge check red on abc1234",
                landing_paused_at=utcnow(),
            )
            db.add(project)
            db.flush()
            story = Story(
                title="s",
                spec="spec",
                project_id=project.id,
                status=StoryStatus.HUMAN_REVIEW,
                base_ref="main",
                gate_code="auto",
            )
            db.add(story)
            db.flush()
            sid = story.id
        yield client, runner, sid, calls


def test_paused_merge_approve_answers_409(merge_gate):
    client, runner, sid, calls = merge_gate
    resp = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    assert resp.status_code == 409
    assert "landing paused" in resp.json()["detail"]
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "human_review"
    assert calls == []


def test_paused_auto_gate_leaves_one_note_and_no_land(merge_gate, monkeypatch):
    client, runner, sid, calls = merge_gate
    monkeypatch.setattr(runner_module, "_evaluate_and_record", lambda *a, **k: True)
    monkeypatch.setattr(workspaces, "diff", lambda *a, **k: "")
    monkeypatch.setattr(runner_module, "_story_project_root_for_diff", lambda *a: "")
    runner._maybe_auto_code_gate(sid, "ok", "approved")
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        assert story.status == StoryStatus.HUMAN_REVIEW
        assert story.approved_by is None
        notes = [
            e
            for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
            if e.kind == "note" and "auto code gate land failed" in (e.data or "")
        ]
        assert len(notes) == 1
        assert "landing paused" in json.loads(notes[0].data)["reason"]
    assert calls == []
    # a second tick (re-review) adds no land attempt; the story stays at the gate
    runner._maybe_auto_code_gate(sid, "ok", "approved")
    with Session(runner.engine) as db:
        assert db.get(Story, sid).status == StoryStatus.HUMAN_REVIEW
        assert db.get(Story, sid).approved_by is None
    assert calls == []


def test_project_out_includes_pause_fields(merge_gate):
    client, runner, sid, calls = merge_gate
    with Session(runner.engine) as db:
        pid = db.get(Story, sid).project_id
    body = next(p for p in client.get("/api/v1/projects").json() if p["id"] == pid)
    assert body["landing_paused"] is True
    assert body["landing_pause_reason"] == "post-merge check red on abc1234"
    assert body["landing_paused_at"] is not None
    assert "landing_pause_head" in body
