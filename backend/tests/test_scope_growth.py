"""Scope growth is human-only: agents are refused and file a proposal instead."""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app import mcp_tools
from app.db import init_db
from app.main import create_app
from app.models import Epic, EpicEvent, Project, Story, StoryEvent
from app.routers.epics import HINT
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


def _human(c) -> dict:
    """Bootstraps the owner; from here on the legacy token is an agent."""
    r = c.post(
        "/api/v1/auth/bootstrap",
        json={"label": "owner", "secret": "s3cret"},
        headers=AGENT,
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _epic(app, status="open") -> str:
    with Session(app.state.engine) as db:
        epic = Epic(title="e", status=status)
        db.add(epic)
        db.commit()
        return epic.id


def _story(app, title="s") -> str:
    with Session(app.state.engine) as db:
        story = Story(title=title, model="echo/dev")
        db.add(story)
        db.commit()
        return story.id


def _status_events(engine, sid) -> list[dict]:
    with Session(engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
    return [json.loads(r.data) for r in rows if r.kind == "status"]


def _refused(r) -> None:
    assert r.status_code == 403, r.text
    assert HINT in r.json()["detail"]


def _project(c, tmp_path, headers) -> str:
    r = c.post("/api/v1/projects", json={"name": "p", "root": str(tmp_path)}, headers=headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def test_agent_cannot_create_epic_human_can(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        human = _human(c)
        _refused(c.post("/api/v1/epics", json={"title": "new"}, headers=AGENT))
        assert c.get("/api/v1/epics", headers=AGENT).json() == []
        _project(c, tmp_path, human)
        r = c.post("/api/v1/epics", json={"title": "new", "goal": "g"}, headers=human)
        assert r.status_code == 201, r.text
        eid = r.json()["id"]
    with Session(app.state.engine) as db:
        events = db.exec(select(EpicEvent).where(EpicEvent.epic_id == eid)).all()
    assert json.loads(events[0].data)["actor_role"] == "human"


def test_legacy_caller_creates_epic_without_owner(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        _project(c, tmp_path, AGENT)
        r = c.post("/api/v1/epics", json={"title": "new"}, headers=AGENT)
        assert r.status_code == 201, r.text


def test_agent_cannot_change_epic_scope_human_can(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    eid = _epic(app)
    with TestClient(app) as c:
        human = _human(c)
        for field in ("goal", "in_scope", "out_of_scope", "done_criterion"):
            # the title in the same call must not be written either
            body = {"title": "sneaky", field: "wider"}
            _refused(c.patch(f"/api/v1/epics/{eid}", json=body, headers=AGENT))
        with Session(app.state.engine) as db:
            epic = db.get(Epic, eid)
            assert (epic.title, epic.goal, epic.in_scope) == ("e", "", "")
        r = c.patch(f"/api/v1/epics/{eid}", json={"goal": "wider"}, headers=human)
        assert r.status_code == 200, r.text
        assert r.json()["goal"] == "wider"


def test_agent_edits_title_and_closes_epic(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    eid = _epic(app)
    with TestClient(app) as c:
        _human(c)
        r = c.patch(
            f"/api/v1/epics/{eid}",
            json={"title": "t2", "description": "d2", "status": "done"},
            headers=AGENT,
        )
        assert r.status_code == 200, r.text
        assert (r.json()["title"], r.json()["status"]) == ("t2", "done")
        # "open" on an epic that is already open is not a reopen
        other = _epic(app)
        r = c.patch(f"/api/v1/epics/{other}", json={"status": "open"}, headers=AGENT)
        assert r.status_code == 200, r.text


def test_agent_cannot_reopen_epic_human_can(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        human = _human(c)
        for closed in ("done", "archived"):
            eid = _epic(app, closed)
            _refused(c.patch(f"/api/v1/epics/{eid}", json={"status": "open"}, headers=AGENT))
            with Session(app.state.engine) as db:
                assert db.get(Epic, eid).status == closed
            r = c.patch(f"/api/v1/epics/{eid}", json={"status": "open"}, headers=human)
            assert r.status_code == 200, r.text
            assert r.json()["status"] == "open"


def test_agent_require_epic_off_is_ignored_with_a_deprecation(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with Session(app.state.engine) as db:
        project = Project(name="p", root=str(tmp_path))
        db.add(project)
        db.commit()
        pid = project.id
    with TestClient(app) as c:
        r = c.patch(f"/api/v1/projects/{pid}", json={"require_epic": False}, headers=AGENT)
        assert r.status_code == 200, r.text
        assert any("require_epic" in d for d in r.json()["deprecations"])

def test_agent_files_proposal(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    unlocked = _story(app, "waiting")
    with TestClient(app) as c:
        _human(c)
        proposal = {"grows": "a billing epic", "why": "invoices", "unlocks": [unlocked]}
        r = c.post(
            "/api/v1/stories",
            json={"title": "p", "model": "echo/dev", "tier": 1, "proposal": proposal},
            headers=AGENT,
        )
        assert r.status_code == 201, r.text
        out = r.json()
        assert (out["status"], out["tier"]) == ("proposed", 3)
        assert out["proposal_grows"] == "a billing epic"
        assert out["proposal_why"] == "invoices"
        assert out["proposal_unlocks"] == [unlocked]
        # the fields survive a re-read
        got = c.get(f"/api/v1/stories/{out['id']}", headers=AGENT).json()
        assert got["proposal_unlocks"] == [unlocked]
        # a story without a proposal has none
        plain = c.get(f"/api/v1/stories/{unlocked}", headers=AGENT).json()
        assert plain["proposal_grows"] is None
        assert plain["proposal_unlocks"] is None


def test_proposal_validation(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as c:

        def post(proposal):
            return c.post(
                "/api/v1/stories",
                json={"title": "p", "model": "echo/dev", "proposal": proposal},
                headers=AGENT,
            )

        r = post({"grows": "g", "why": "w", "unlocks": ["nope"]})
        assert r.status_code == 422, r.text
        assert "nope" in r.json()["detail"]
        assert post({"grows": "", "why": "w"}).status_code == 422
        assert post({"grows": "g", "why": ""}).status_code == 422
        assert post({"grows": "g" * 2001, "why": "w"}).status_code == 422
        assert post({"grows": "g", "why": "w" * 2001}).status_code == 422
        assert post({"grows": "g"}).status_code == 422
        assert c.get("/api/v1/stories", headers=AGENT).json() == []
        assert post({"grows": "g", "why": "w"}).status_code == 201


def _file(c, title) -> str:
    r = c.post(
        "/api/v1/stories",
        json={"title": title, "model": "echo/dev", "proposal": {"grows": "g", "why": "w"}},
        headers=AGENT,
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_release_and_decline_are_human_only_and_audited(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        human = _human(c)
        rel, bare, dec = _file(c, "a"), _file(c, "b"), _file(c, "c")
        for sid in (rel, dec):
            r = c.post(f"/api/v1/stories/{sid}/proposal/release", headers=AGENT)
            assert r.status_code == 403, r.text
            r = c.post(
                f"/api/v1/stories/{sid}/proposal/decline", json={"reason": "no"}, headers=AGENT
            )
            assert r.status_code == 403, r.text
        r = c.post(
            f"/api/v1/stories/{rel}/proposal/release", json={"reason": "fits Q1"}, headers=human
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "backlog"
        r = c.post(f"/api/v1/stories/{bare}/proposal/release", headers=human)
        assert r.status_code == 200, r.text
        r = c.post(
            f"/api/v1/stories/{dec}/proposal/decline", json={"reason": "too costly"}, headers=human
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "superseded"
    for sid, to, reason in (
        (rel, "backlog", "fits Q1"),
        (bare, "backlog", "not stated"),
        (dec, "superseded", "too costly"),
    ):
        event = _status_events(app.state.engine, sid)[-1]
        assert event["to"] == to
        assert event["actor_role"] == "human"
        assert event["reason"] == reason


def test_digest_lists_proposal_with_its_fields(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with TestClient(app) as c:
        r = c.post("/api/v1/projects", json={"name": "proj", "root": str(tmp_path)}, headers=AGENT)
        assert r.status_code in (200, 201), r.text
        pid = r.json()["id"]
        r = c.post(
            "/api/v1/stories",
            json={"title": "waiting", "model": "echo/dev", "project_id": pid},
            headers=AGENT,
        )
        unlocked = r.json()["id"]
        r = c.post(
            "/api/v1/stories",
            json={
                "title": "p",
                "model": "echo/dev",
                "project_id": pid,
                "proposal": {"grows": "g", "why": "w", "unlocks": [unlocked]},
            },
            headers=AGENT,
        )
        assert r.status_code == 201, r.text
        digest = c.get(f"/api/v1/projects/{pid}/digest", headers=AGENT).json()
    assert len(digest["proposals"]) == 1
    row = digest["proposals"][0]
    assert row["id"] == r.json()["id"]
    assert (row["proposal_grows"], row["proposal_why"]) == ("g", "w")
    assert row["proposal_unlocks"] == [unlocked]


def test_mcp_tools_map_to_the_routes(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_post(path, body):
        calls.append((path, body))
        return {"id": "abc", "title": "t", "status": "proposed"}

    async def no_project(project):
        return None

    monkeypatch.setattr(mcp_tools, "_post", fake_post)
    monkeypatch.setattr(mcp_tools, "_resolve_project", no_project)
    asyncio.run(
        mcp_tools.create_story(
            "p", proposal_grows="g", proposal_why="w", proposal_unlocks=["s1"], raw=True
        )
    )
    asyncio.run(mcp_tools.release_proposal("abc", reason="ok", raw=True))
    asyncio.run(mcp_tools.release_proposal("abc", raw=True))
    asyncio.run(mcp_tools.decline_proposal("abc", "no", raw=True))
    assert calls == [
        ("/stories", {"title": "p", "proposal": {"grows": "g", "why": "w", "unlocks": ["s1"]}}),
        ("/stories/abc/proposal/release", {"reason": "ok"}),
        ("/stories/abc/proposal/release", {}),
        ("/stories/abc/proposal/decline", {"reason": "no"}),
    ]
    for tool in (mcp_tools.create_epic, mcp_tools.update_epic):
        assert "403" in tool.__doc__
        assert "proposal" in tool.__doc__
