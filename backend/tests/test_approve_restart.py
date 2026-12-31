"""An approve cut off between the push and `landing` is finished by the land
poller: one PR, no human action, a capped number of resumes."""

import json
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_status,
)
from sqlmodel import Session, select
from test_delivery_push import (
    ScriptedGW,
    _fake_gitea,
    _push_project,
    init_remote,
    init_repo,
)

from app import pr as pr_module
from app import runner as runner_module
from app import workspaces
from app.db import session_scope
from app.main import create_app
from app.models import Project, Story, StoryEvent, StoryStatus, utcnow
from app.routers import stories as stories_router
from app.schemas import as_utc_iso


class Crash(BaseException):
    """A process cut off mid-approve (not an Exception)."""


@pytest.fixture(autouse=True)
def _quiet_land_poll(monkeypatch):
    # only the explicit polls below sweep: the background loop sweeps once
    # at start, before any stamp exists
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 3600.0)
    stories_router._APPROVES_IN_FLIGHT.clear()


@contextmanager
def env(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea()
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "restart.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()["id"]
            client.post(f"/api/v1/stories/{sid}/queue")
            wait_for_status(client, sid, ("human_review",))  # spec gate
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            deadline = time.time() + 90
            while not (Path(repo) / ".fubala-worktrees" / sid).exists():
                assert time.time() < deadline, "code stage never started"
                time.sleep(0.05)
            wait_for_status(client, sid, ("human_review",))  # code gate
            yield client, sid, server
    finally:
        server.shutdown()
        server.server_close()


def _creates(server):
    return [
        r for r in server.requests if r["method"] == "POST" and r["path"].endswith("/pulls")
    ]


def _deliver(client, sid, **kw):
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        project = db.get(Project, story.project_id)
        return stories_router._deliver_push(
            db, story, StoryStatus.HUMAN_REVIEW, project, "t", **kw
        )


def _stamp(client, sid):
    with Session(client.app.state.engine) as db:
        return db.get(Story, sid).land_state


def _age(client, sid, seconds=300):
    """Move the stamp back in time; keep the attempt number."""
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        _, n, by = stories_router._approving_stamp(story.land_state)
        old = as_utc_iso(utcnow() - timedelta(seconds=seconds))
        story.land_state = f"approving:{old}:{n}:{by or ''}"
        db.add(story)
    stories_router._APPROVES_IN_FLIGHT.clear()


def _poll(client):
    client.app.state.story_runner._poll_landing_sync()


def _status(client, sid):
    with Session(client.app.state.engine) as db:
        return db.get(Story, sid).status


def _crash_in(monkeypatch, target, name):
    def boom(*a, **k):
        raise Crash()

    monkeypatch.setattr(target, name, boom)


def test_crash_before_pr_is_resumed_with_one_pr(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        real = pr_module.create_pull
        _crash_in(monkeypatch, pr_module, "create_pull")
        with pytest.raises(Crash):
            _deliver(client, sid)
        stamp = _stamp(client, sid)
        assert stamp.startswith("approving:") and stamp.endswith(":1:t")
        assert stories_router._approving_stamp(stamp)[1:] == (1, "t")
        monkeypatch.setattr(pr_module, "create_pull", real)
        _age(client, sid)
        _poll(client)
        assert _status(client, sid) == StoryStatus.LANDING
        assert _stamp(client, sid) is None
        assert len(_creates(server)) == 1


def test_crash_after_pr_created_adopts_it(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        real = pr_module.create_pull

        def create_then_crash(*a, **k):
            real(*a, **k)
            raise Crash()

        monkeypatch.setattr(pr_module, "create_pull", create_then_crash)
        with pytest.raises(Crash):
            _deliver(client, sid)
        assert len(_creates(server)) == 1
        # the retry's create 409s; the open PR is found by its head
        monkeypatch.setattr(pr_module, "create_pull", real)
        server.pr_create_conflicts = 1
        server.open_pull_heads[sid] = 7
        _age(client, sid)
        _poll(client)
        assert _status(client, sid) == StoryStatus.LANDING
        with Session(client.app.state.engine) as db:
            assert db.get(Story, sid).pr_index == 7
        assert len(_creates(server)) == 2  # one real PR, one 409'd retry


def test_recent_or_in_flight_stamp_is_not_touched(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        _crash_in(monkeypatch, pr_module, "create_pull")
        with pytest.raises(Crash):
            _deliver(client, sid)
        calls = []
        monkeypatch.setattr(workspaces, "push", lambda *a, **k: calls.append("push"))
        monkeypatch.setattr(pr_module, "create_pull", lambda *a, **k: calls.append("pr"))
        _poll(client)  # stamp is fresh
        assert calls == []
        _age(client, sid)
        stories_router._APPROVES_IN_FLIGHT.add(sid)
        _poll(client)  # old, but in flight
        assert calls == []
        assert _status(client, sid) == StoryStatus.HUMAN_REVIEW


def test_failing_resume_gives_up_after_three_attempts(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        _crash_in(monkeypatch, pr_module, "create_pull")
        with pytest.raises(Crash):
            _deliver(client, sid)
        calls = []

        def failing(*a, **k):
            calls.append(k.get("attempt"))
            raise HTTPException(status_code=409, detail="nope")

        monkeypatch.setattr(stories_router, "_deliver_push", failing)
        for _ in range(4):
            _age(client, sid) if _stamp(client, sid) else None
            _poll(client)
        assert calls == [2, 3, 4]
        assert _status(client, sid) == StoryStatus.HUMAN_REVIEW
        assert _stamp(client, sid) is None
        with Session(client.app.state.engine) as db:
            notes = [
                json.loads(e.data).get("reason", "")
                for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
                if e.kind == "note"
            ]
        gave_up = [n for n in notes if n.startswith("resumed approve gave up after 3 attempts: ")]
        assert len(gave_up) == 1, notes


def test_stamp_with_attempt_four_gives_up_without_calling_helper(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        with session_scope(client.app.state.engine) as db:
            story = db.get(Story, sid)
            story.land_state = f"approving:{as_utc_iso(utcnow())}:4:t"
            db.add(story)
        _age(client, sid)
        called = []
        monkeypatch.setattr(
            stories_router, "_deliver_push", lambda *a, **k: called.append(1)
        )
        _poll(client)
        assert called == []
        assert _stamp(client, sid) is None
        assert _status(client, sid) == StoryStatus.HUMAN_REVIEW


def test_gate_land_sweep_ignores_approving_rows(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        with session_scope(client.app.state.engine) as db:
            story = db.get(Story, sid)
            story.pr_index = 9
            story.error = "land failed: main moved during land"
            story.land_state = f"approving:{as_utc_iso(utcnow())}:1:t"
            db.add(story)
        watched = []
        monkeypatch.setattr(
            runner_module, "_watch_one_gate_landing", lambda db, s: watched.append(s.id)
        )
        _poll(client)
        assert watched == []
        with session_scope(client.app.state.engine) as db:
            story = db.get(Story, sid)
            story.land_state = None
            db.add(story)
        _poll(client)
        assert watched == [sid]


def test_successful_approve_clears_the_stamp(tmp_path, monkeypatch):
    with env(tmp_path, monkeypatch) as (client, sid, server):
        seen = []
        real = workspaces.push

        def spy(*a, **k):
            seen.append(_stamp(client, sid))
            return real(*a, **k)

        monkeypatch.setattr(workspaces, "push", spy)
        _deliver(client, sid)
        assert seen[0].startswith("approving:") and seen[0].endswith(":1:t")
        assert _stamp(client, sid) is None
        assert _status(client, sid) == StoryStatus.LANDING
