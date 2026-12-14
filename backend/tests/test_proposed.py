"""Proposed status: a parked proposal that only a human releases or declines."""

from __future__ import annotations

import asyncio
import json

import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_slots import add_story, make_runner

from app.auth import token_hash
from app.db import init_db
from app.main import create_app
from app.models import Story, StoryEvent, StoryNote, StoryStatus
from app.routers.stories import PROPOSAL_DETAIL
from app.settings_store import set_api_token

LEGACY = "fubal_legacy"
AGENT = {"Authorization": f"Bearer {LEGACY}"}


def _app(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "p.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, LEGACY)
    return app


def _proposed(app, title="proposal") -> str:
    with Session(app.state.engine) as db:
        story = Story(title=title, status=StoryStatus.PROPOSED, model="echo/dev")
        db.add(story)
        db.commit()
        return story.id


def _status(engine, sid) -> str:
    with Session(engine) as db:
        return db.get(Story, sid).status


def _events(engine, sid) -> list[tuple[str, dict]]:
    with Session(engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
    return [(r.kind, json.loads(r.data)) for r in rows]


def _human(c) -> dict:
    r = c.post(
        "/api/v1/auth/bootstrap",
        json={"label": "owner", "secret": "s3cret"},
        headers=AGENT,
    )
    assert r.status_code == 200
    token = r.json()["token"]
    assert token_hash(token)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("verb", "body"),
    [
        ("queue", {}),
        ("retry", {"stage": "queued"}),
        ("re-spec", {}),
        ("approve", {"by": "tester"}),
    ],
)
def test_refusal_routes_return_409(client, verb, body):
    with Session(client.app.state.engine) as db:
        story = Story(title="p", status=StoryStatus.PROPOSED, model="echo/dev")
        db.add(story)
        db.commit()
        sid = story.id
    r = client.post(f"/api/v1/stories/{sid}/{verb}", json=body)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == PROPOSAL_DETAIL
    assert _status(client.app.state.engine, sid) == StoryStatus.PROPOSED


def test_scheduler_tick_leaves_proposal_untouched(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, FakeGateway())
        sid = add_story(runner, "p", StoryStatus.PROPOSED)
        before = _events(runner.engine, sid)
        await runner._tick(1)
        assert sid not in runner._running
        assert sid not in runner._tasks
        assert _status(runner.engine, sid) == StoryStatus.PROPOSED
        assert _events(runner.engine, sid) == before

    asyncio.run(scenario())


def test_claim_guard_makes_no_model_call_spec_or_worktree(tmp_path):
    async def scenario():
        gateway = FakeGateway()
        runner = make_runner(tmp_path, gateway)
        sid = add_story(runner, "p", StoryStatus.PROPOSED)
        runner._silent_pickup.add(sid)
        assert runner._commit_pickup(sid) is False
        runner._silent_pickup.add(sid)
        await runner._generate_spec(sid)
        assert gateway.calls == []
        with Session(runner.engine) as db:
            assert db.get(Story, sid).spec is None
        assert _status(runner.engine, sid) == StoryStatus.PROPOSED
        assert not list(tmp_path.glob(f"**/.fubala-worktrees/{sid}"))

    asyncio.run(scenario())


def test_agent_cannot_release_or_decline(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    sid = _proposed(app)
    with TestClient(app) as c:
        _human(c)  # a human token exists, so the legacy token is an agent
        assert c.post(f"/api/v1/stories/{sid}/proposal/release", headers=AGENT).status_code == 403
        r = c.post(
            f"/api/v1/stories/{sid}/proposal/decline", json={"reason": "no"}, headers=AGENT
        )
        assert r.status_code == 403
    assert _status(app.state.engine, sid) == StoryStatus.PROPOSED


def test_human_releases_and_declines(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    rel, dec = _proposed(app, "a"), _proposed(app, "b")
    with TestClient(app) as c:
        human = _human(c)
        r = c.post(f"/api/v1/stories/{rel}/proposal/release", headers=human)
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "backlog"
        assert c.post(f"/api/v1/stories/{rel}/proposal/release", headers=human).status_code == 409
        r = c.post(
            f"/api/v1/stories/{dec}/proposal/decline", json={"reason": "too costly"}, headers=human
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "superseded"
    for sid, to in ((rel, "backlog"), (dec, "superseded")):
        status_events = [d for k, d in _events(app.state.engine, sid) if k == "status"]
        assert status_events[-1]["to"] == to
        assert status_events[-1]["actor_role"] == "human"
    with Session(app.state.engine) as db:
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == dec)).all()
    assert [n.body for n in notes] == ["Declined: too costly"]


def test_decline_needs_a_reason(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    sid = _proposed(app)
    with TestClient(app) as c:
        human = _human(c)
        url = f"/api/v1/stories/{sid}/proposal/decline"
        assert c.post(url, json={"reason": "  "}, headers=human).status_code == 400
        assert c.post(url, json={}, headers=human).status_code == 422
    assert _status(app.state.engine, sid) == StoryStatus.PROPOSED


def test_proposal_survives_restart(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    sid = _proposed(app)
    with TestClient(app):
        pass
    app2 = create_app()
    with TestClient(app2):
        pass
    assert _status(app2.state.engine, sid) == StoryStatus.PROPOSED
    events = _events(app2.state.engine, sid)
    assert not any(d.get("kind") == "resumed_after_restart" for _, d in events)
    assert not any(k == "status" for k, _ in events)
