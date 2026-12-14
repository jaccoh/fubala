"""Tier on story create (1|2|3) and the owner's veto of tier-2 stories."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_proposed import AGENT, _app, _events, _human

from app import mcp_tools as mcp
from app.models import (
    CLOSED_EPIC_STATUSES,
    Project,
    Story,
    StoryNote,
    StoryStatus,
    effective_tier,
)
from app.prep_children import create_child


def _project(app, coordinator: str | None = "coord") -> str:
    with Session(app.state.engine) as db:
        project = Project(name="p", root="/tmp/p", coordinator=coordinator)
        db.add(project)
        db.commit()
        return project.id


def _story(app, **kw) -> str:
    kw.setdefault("status", StoryStatus.BACKLOG)
    with Session(app.state.engine) as db:
        story = Story(title="s", model="echo/dev", **kw)
        db.add(story)
        db.commit()
        return story.id


def _get(app, sid) -> Story:
    with Session(app.state.engine) as db:
        return db.get(Story, sid)


def _create(c, headers, pid, **body):
    r = c.post("/api/v1/stories", json={"title": "t", "project_id": pid, **body}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def test_tier_1_is_created_as_before(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        assert _create(c, AGENT, pid)["status"] == "backlog"
        out = _create(c, AGENT, pid, filed_by="other")
        assert (out["status"], out["tier"]) == ("unrefined", 1)


def test_defaults_human_and_agent(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app, None)
    with TestClient(app) as c:
        human = _human(c)
        out = _create(c, human, pid)
        assert (out["tier"], out["tier_reason"]) == (1, "created by a human")
        out = _create(c, AGENT, pid)
        assert (out["tier"], out["tier_reason"]) == (1, "not stated")
        out = _create(c, AGENT, pid, tier=1, tier_reason="in epic")
        assert out["tier_reason"] == "in epic"
        assert c.post("/api/v1/stories", json={"title": "t", "tier": 4}, headers=AGENT
                      ).status_code == 422


def test_tier_2_other_filer_unrefined_and_accept_sets_decider(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        out = _create(c, AGENT, pid, tier=2, tier_reason="fits", filed_by="bot")
        assert out["status"] == "unrefined"
        assert out["tier_decided_by"] is None
        r = c.post(f"/api/v1/stories/{out['id']}/accept", json={"by": "coord"})
        assert r.status_code == 200, r.text
        assert r.json()["tier_decided_by"] == "coord"
        out = _create(c, AGENT, pid, tier=2, filed_by="bot")
        r = c.post(f"/api/v1/stories/{out['id']}/decline", json={"by": "coord", "reason": "no"})
        assert r.json()["tier_decided_by"] == "coord"


def test_tier_2_anonymous_filer_is_unrefined(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        for body in ({}, {"filed_by": ""}):
            out = _create(c, AGENT, pid, tier=2, **body)
            assert out["status"] == "unrefined"
            assert not out["tier_decided_by"]


def test_tier_2_filed_by_coordinator(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        out = _create(c, AGENT, pid, tier=2, filed_by=" COORD ")
    assert (out["status"], out["tier"], out["tier_decided_by"]) == ("backlog", 2, "coord")


def test_tier_2_without_coordinator_is_tier_3(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app, None)
    with TestClient(app) as c:
        out = _create(c, AGENT, pid, tier=2, tier_reason="idea")
    assert out["status"] == "proposed"
    assert out["tier"] == 3
    assert out["tier_reason"] == "tier 2 without project coordinator: idea"


def _epic(c, status: str, pid: str | None = None) -> str:
    body = {"title": "e", **({"projects": [pid]} if pid else {})}
    epic = c.post("/api/v1/epics", json=body, headers=AGENT).json()
    if status != "open":
        r = c.patch(f"/api/v1/epics/{epic['id']}", json={"status": status}, headers=AGENT)
        assert r.status_code == 200, r.text
    return epic["id"]


def test_open_epic_keeps_tier_1(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        out = _create(c, AGENT, pid, epic_id=_epic(c, "open"), tier_reason="small")
    assert (out["status"], out["tier"], out["tier_reason"]) == ("backlog", 1, "small")


def test_closed_epic_is_tier_2_with_coordinator(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        for status in ("done", "archived"):
            eid = _epic(c, status)
            out = _create(c, AGENT, pid, epic_id=eid, tier_reason="small")
            assert (out["status"], out["tier"]) == ("unrefined", 2)
            assert out["tier_reason"] == f"new story in closed epic {eid} ({status}): small"
            out = _create(c, AGENT, pid, epic_id=eid, filed_by="coord")
            assert (out["status"], out["tier"], out["tier_decided_by"]) == ("backlog", 2, "coord")
            # a claimed tier 3 stays 3
            out = _create(c, AGENT, pid, epic_id=eid, tier=3, tier_reason="big")
            assert (out["status"], out["tier"], out["tier_reason"]) == ("proposed", 3, "big")


def test_closed_epic_without_coordinator_is_tier_3(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app, None)
    with TestClient(app) as c:
        for status in ("done", "archived"):
            eid = _epic(c, status)
            out = _create(c, AGENT, pid, epic_id=eid, tier_reason="small")
            assert (out["status"], out["tier"]) == ("proposed", 3)
            assert f"new story in closed epic {eid} ({status}): small" in out["tier_reason"]


def test_no_epic_status_refuses_a_create(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    with_coord, without = _project(app), _project(app, None)
    with TestClient(app) as c:
        for status in ("open", "done", "archived"):
            eid = _epic(c, status, with_coord)
            for pid in (with_coord, without):
                body = {"title": "t", "project_id": pid, "epic_id": eid}
                assert c.post("/api/v1/stories", json=body, headers=AGENT).status_code == 201
        body = {"title": "t", "project_id": with_coord, "epic_id": "nope"}
        assert c.post("/api/v1/stories", json=body, headers=AGENT).status_code == 400


def test_tier_3_is_proposed_despite_status(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    pid = _project(app)
    with TestClient(app) as c:
        out = _create(c, AGENT, pid, tier=3, status="backlog", filed_by="coord")
    assert (out["status"], out["tier"]) == ("proposed", 3)


def test_prep_child_inherits_tier(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    parent = _story(app, tier=2, kind="prep")
    legacy = _story(app, kind="prep")
    cid, err = create_child(app.state.engine, parent, {
        "title": "c", "description": "d", "depends_on": [parent]})
    assert err is None
    child = _get(app, cid)
    assert (child.tier, child.tier_reason) == (2, f"inherited from prep {parent}")
    cid, _ = create_child(app.state.engine, legacy, {
        "title": "c", "description": "d", "depends_on": [legacy]})
    assert _get(app, cid).tier == 1


def test_mcp_create_story_passes_tier(monkeypatch):
    posted = {}

    async def fake_get(path):
        return []

    async def fake_post(path, body=None):
        posted.update(body)
        return {"id": "x", "title": "t", "status": "proposed", "events": [], "notes": []}

    monkeypatch.setattr(mcp, "_get", fake_get)
    monkeypatch.setattr(mcp, "_post", fake_post)
    asyncio.run(mcp.create_story("t", tier=2, tier_reason="why"))
    assert (posted["tier"], posted["tier_reason"]) == (2, "why")


def test_agent_veto_is_403(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    sid = _story(app, tier=2)
    with TestClient(app) as c:
        _human(c)
        r = c.post(f"/api/v1/stories/{sid}/veto", json={"reason": "no"}, headers=AGENT)
        assert r.status_code == 403
    assert _get(app, sid).status == StoryStatus.BACKLOG


def test_human_veto_moves_to_proposed(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    sid = _story(app, tier=2)
    with TestClient(app) as c:
        human = _human(c)
        r = c.post(f"/api/v1/stories/{sid}/veto", json={"reason": "too broad"}, headers=human)
        assert r.status_code == 200, r.text
        assert (r.json()["status"], r.json()["tier"]) == ("proposed", 3)
        assert r.json()["tier_reason"] == "vetoed: too broad"
        # now tier 3: a second veto is refused
        assert c.post(f"/api/v1/stories/{sid}/veto", json={"reason": "x"}, headers=human
                      ).status_code == 409
        assert c.post("/api/v1/stories/nope/veto", json={"reason": "x"}, headers=human
                      ).status_code == 404
        assert c.post(f"/api/v1/stories/{sid}/veto", json={"reason": " "}, headers=human
                      ).status_code in (400, 409)
    with Session(app.state.engine) as db:
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == sid)).all()
    assert [(n.body, n.author) for n in notes] == [("Vetoed: too broad", "owner")]
    data = [d for k, d in _events(app.state.engine, sid) if k == "status"][-1]
    assert data["actor_role"] == "human"
    assert data["vetoed"] is True


def test_human_veto_cancels_in_flight_run(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    sid = _story(app, tier=2, status=StoryStatus.IN_PROGRESS)
    cancelled = []

    async def fake_cancel(story_id):
        cancelled.append(story_id)
        return True

    with TestClient(app) as c:
        monkeypatch.setattr(app.state.story_runner, "cancel", fake_cancel)
        human = _human(c)
        r = c.post(f"/api/v1/stories/{sid}/veto", json={"reason": "stop"}, headers=human)
        assert r.status_code == 200, r.text
    assert cancelled == [sid]
    assert _get(app, sid).status == StoryStatus.PROPOSED


def test_veto_refused_for_tier_1_3_and_done(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch)
    ids = [
        _story(app, tier=1),
        _story(app, tier=3, status=StoryStatus.PROPOSED),
        _story(app, tier=2, status=StoryStatus.DONE),
        _story(app),
    ]
    with TestClient(app) as c:
        human = _human(c)
        for sid in ids:
            r = c.post(f"/api/v1/stories/{sid}/veto", json={"reason": "x"}, headers=human)
            assert r.status_code == 409, r.text


def test_effective_tier_rule():
    for blank in (None, "", "   "):
        assert effective_tier(2, blank) == 3
    assert effective_tier(2, "claude") == 2
    for tier in (1, 3):
        for coordinator in (None, "", "   ", "claude"):
            assert effective_tier(tier, coordinator) == tier
    assert CLOSED_EPIC_STATUSES == ("done", "archived")
