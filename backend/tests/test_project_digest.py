"""Project digest: new stories, tier moves and the proposals list."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session

from app.db import init_db
from app.main import create_app
from app.models import EpicEvent, Story, StoryEvent, StoryStatus, utcnow
from app.settings_store import set_api_token

LEGACY = "fubal_legacy"
H = {"Authorization": f"Bearer {LEGACY}"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "digest.db"))
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, LEGACY)
    with TestClient(app) as c:
        yield c


def _project(c, tmp_path, name) -> str:
    root = tmp_path / name
    root.mkdir()
    r = c.post("/api/v1/projects", json={"name": name, "root": str(root)}, headers=H)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _story(c, pid, title, status=StoryStatus.BACKLOG, age_h=0, **kw) -> str:
    from sqlmodel import Session

    with Session(c.app.state.engine) as db:
        s = Story(
            title=title,
            status=status,
            model="echo/dev",
            project_id=pid,
            created_at=utcnow() - timedelta(hours=age_h),
            **kw,
        )
        db.add(s)
        db.commit()
        return s.id


def _digest(c, pid, **params):
    return c.get(f"/api/v1/projects/{pid}/digest", params=params, headers=H)


def test_stories_since_with_tier_fields(env, tmp_path):
    pid = _project(env, tmp_path, "p")
    _story(env, pid, "old", age_h=48, tier=1)
    _story(env, pid, "filed", age_h=1, tier=2, tier_reason="r", filed_by="alice",
           created_by="tok", tier_decided_by="bob")
    _story(env, pid, "fallback", age_h=2, created_by="tok")
    d = _digest(env, pid).json()
    assert [s["title"] for s in d["stories"]] == ["filed", "fallback"]
    filed, fallback = d["stories"]
    assert (filed["tier"], filed["tier_reason"], filed["creator"], filed["tier_decided_by"]) == (
        2, "r", "alice", "bob")
    assert fallback["creator"] == "tok" and fallback["tier"] is None


def test_proposals_exact(env, tmp_path):
    pid = _project(env, tmp_path, "p")
    other = _project(env, tmp_path, "q")
    a = _story(env, pid, "new", StoryStatus.PROPOSED, age_h=1)
    b = _story(env, pid, "ancient", StoryStatus.PROPOSED, age_h=500)
    _story(env, pid, "backlog")
    _story(env, pid, "sup", StoryStatus.SUPERSEDED)
    _story(env, other, "foreign", StoryStatus.PROPOSED)
    d = _digest(env, pid).json()
    assert {s["id"] for s in d["proposals"]} == {a, b}
    assert [s["id"] for s in d["stories"] if s["status"] != "proposed"] != []


def test_tier_moves(env, tmp_path):
    from sqlmodel import Session

    pid = _project(env, tmp_path, "p")
    sid = _story(env, pid, "vetoed", StoryStatus.PROPOSED, age_h=30, tier=3)
    other = _project(env, tmp_path, "q")
    foreign = _story(env, other, "x", age_h=30)
    with Session(env.app.state.engine) as db:
        db.add(StoryEvent(story_id=sid, kind="status",
                          data=json.dumps({"vetoed": True, "reason": "no"})))
        db.add(StoryEvent(story_id=sid, kind="tier",
                          data=json.dumps({"from": 1, "to": 2, "reason": "up"})))
        db.add(StoryEvent(story_id=sid, kind="status", data=json.dumps({"to": "x"})))
        db.add(StoryEvent(story_id=foreign, kind="tier", data=json.dumps({"from": 1, "to": 2})))
        db.commit()
    moves = _digest(env, pid).json()["tier_moves"]
    assert {(m["from"], m["to"], m["reason"]) for m in moves} == {(2, 3, "no"), (1, 2, "up")}
    assert all(m["story_id"] == sid and m["title"] == "vetoed" for m in moves)


def test_bad_since_and_unknown_project(env, tmp_path):
    pid = _project(env, tmp_path, "p")
    assert _digest(env, pid, since="garbage").status_code == 422
    assert _digest(env, "nope").status_code == 404
    assert _digest(env, pid, since="2020-01-01T00:00:00+02:00").status_code == 200


def test_epic_story_and_agent_scope_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "epic.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, LEGACY)
    with TestClient(app) as c:
        pid = _project(c, tmp_path, "p")
        other = _project(c, tmp_path, "q")
        r = c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=H)
        assert r.status_code == 200
        human = {"Authorization": f"Bearer {r.json()['token']}"}
        # created by the human: the create itself is not an agent write
        new = {"projects": [pid]}
        epic = c.post(
            "/api/v1/epics", json={"title": "E", "goal": "g", **new}, headers=human
        ).json()
        unlinked = c.post("/api/v1/epics", json={"title": "U", **new}, headers=human).json()
        body = {"title": "in epic", "project_id": pid, "epic_id": epic["id"]}
        r = c.post("/api/v1/stories", json=body, headers=H)
        assert r.status_code == 201, r.text
        assert r.json()["tier"] == 1

        # an agent scope write is refused now; the digest still lists legacy rows
        r = c.patch(f"/api/v1/epics/{epic['id']}", json={"in_scope": "AGENT"}, headers=H)
        assert r.status_code == 403
        with Session(app.state.engine) as db:
            db.add(
                EpicEvent(
                    epic_id=epic["id"],
                    kind="updated",
                    data=json.dumps({"in_scope": "AGENT", "actor_role": "agent"}),
                )
            )
            db.commit()
        c.patch(f"/api/v1/epics/{epic['id']}", json={"out_of_scope": "HUMAN"}, headers=human)
        c.patch(f"/api/v1/epics/{epic['id']}", json={"title": "E2"}, headers=H)
        c.patch(f"/api/v1/epics/{unlinked['id']}", json={"in_scope": "x"}, headers=H)

        d = _digest(c, pid).json()
        assert [(s["title"], s["tier"]) for s in d["stories"]] == [("in epic", 1)]
        writes = d["epic_scope_writes"]
        assert [(w["epic_id"], w["title"], w["kind"], w["fields"]) for w in writes] == [
            (epic["id"], "E2", "updated", ["in_scope"])
        ]
        assert writes[0]["at"]
        assert _digest(c, other).json()["epic_scope_writes"] == []

        from app.mcp_tools import _digest_text

        text = _digest_text(d)
        assert f"epic scope writes:\n- {epic['id']} E2: updated in_scope at " in text
