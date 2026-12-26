"""Consumer question: provides lines, the code-gate check, epic close, consumer_waiting."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import Session

from app import workspaces
from app.models import (
    Epic,
    EpicProject,
    Project,
    Story,
    StoryEvent,
    StoryStatus,
    utcnow,
)
from app.my_work import build_my_work
from app.runner import provides_of

PROVIDES_SPEC = "## Goal\nx\n\n## Context\nprovides: mqtt op hold\n"


def test_provides_of_ignores_fences():
    spec = "a\n  Provides: one\n```\nprovides: no\n```\nprovides:   two  \nprovides:\n"
    assert provides_of(spec) == ["one", "two"]
    assert provides_of(None) == []


def _seed_gate(engine):
    with Session(engine) as db:
        db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="X"))
        db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Y"))
        db.add(
            Story(
                id="prov",
                title="p",
                project_id="pa",
                status=StoryStatus.HUMAN_REVIEW,
                spec=PROVIDES_SPEC,
                base_ref="abc",
            )
        )
        db.add(Story(id="cons", title="c", project_id="pb", status=StoryStatus.BACKLOG))
        db.commit()


@pytest.fixture
def gate(client, monkeypatch):
    client.portal.call(client.app.state.story_runner.stop)
    monkeypatch.setattr(workspaces, "merge", lambda *a, **k: None)
    monkeypatch.setattr(workspaces, "discard", lambda *a, **k: None)
    monkeypatch.setattr(workspaces, "head", lambda *a, **k: "sha")
    _seed_gate(client.app.state.engine)
    return client


def _story(c, sid):
    return c.get(f"/api/v1/stories/{sid}").json()


def test_gate_blocks_without_consumer(gate):
    r = gate.post("/api/v1/stories/prov/approve", json={"by": "o"})
    assert r.status_code == 409
    assert "consumer story?" in r.json()["detail"]
    assert _story(gate, "prov")["provides"] == ["mqtt op hold"]
    r = gate.post("/api/v1/stories/prov/approve", json={"by": "o", "no_consumer_reason": "  "})
    assert r.status_code == 409


@pytest.mark.usefixtures("stub_proof")
def test_gate_with_consumer_link(gate):
    r = gate.post("/api/v1/stories/prov/approve", json={"by": "o", "consumer_story_id": "cons"})
    assert r.status_code == 200, r.text
    assert _story(gate, "prov")["consumer_story_id"] == "cons"


@pytest.mark.usefixtures("stub_proof")
def test_gate_with_reason(gate):
    r = gate.post(
        "/api/v1/stories/prov/approve", json={"by": "o", "no_consumer_reason": "later"}
    )
    assert r.status_code == 200, r.text
    assert _story(gate, "prov")["no_consumer_reason"] == "later"


def test_unknown_consumer_is_422(gate):
    r = gate.post("/api/v1/stories/prov/approve", json={"by": "o", "consumer_story_id": "nope"})
    assert r.status_code == 422


def test_epic_close_needs_all_projects_done(client):
    client.portal.call(client.app.state.story_runner.stop)
    with Session(client.app.state.engine) as db:
        db.add(Project(id="pa", name="alpha", root="/tmp/pa"))
        db.add(Project(id="pb", name="beta", root="/tmp/pb"))
        db.add(Epic(id="e1", title="E", state="active"))
        db.add(EpicProject(epic_id="e1", project_id="pa", rank=0))
        db.add(EpicProject(epic_id="e1", project_id="pb", rank=1))
        db.add(Story(id="sa", title="a", project_id="pa", epic_id="e1", status=StoryStatus.DONE))
        db.add(
            Story(id="sb", title="b", project_id="pb", epic_id="e1", status=StoryStatus.BACKLOG)
        )
        db.commit()
    epic = next(e for e in client.get("/api/v1/epics").json() if e["id"] == "e1")
    assert (epic["story_count"], epic["done_count"]) == (2, 1)
    per = {p["project_id"]: (p["story_count"], p["done_count"]) for p in epic["projects"]}
    assert per == {"pa": (1, 1), "pb": (1, 0)}
    r = client.patch("/api/v1/epics/e1", json={"status": "done"})
    assert r.status_code == 409
    assert "sb" in r.json()["detail"] and "pb" in r.json()["detail"]
    with Session(client.app.state.engine) as db:
        db.get(Story, "sb").status = StoryStatus.DONE
        db.commit()
    assert client.patch("/api/v1/epics/e1", json={"status": "done"}).status_code == 200


def _items(engine, now, who):
    with Session(engine) as db:
        return [
            i for i in build_my_work(db, who, now)["items"] if i["kind"] == "consumer_waiting"
        ]


def test_consumer_waiting_after_seven_days(client):
    client.portal.call(client.app.state.story_runner.stop)
    engine = client.app.state.engine
    t0 = utcnow()
    with Session(engine) as db:
        db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="X"))
        db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Y"))
        db.add(
            Story(
                id="prov",
                title="p",
                project_id="pa",
                status=StoryStatus.DONE,
                consumer_story_id="cons",
                created_at=t0,
            )
        )
        db.add(
            Story(id="cons", title="c", project_id="pb", status=StoryStatus.BACKLOG, created_at=t0)
        )
        db.add(StoryEvent(story_id="prov", kind="status", data='{"to": "done"}', created_at=t0))
        db.commit()
    assert _items(engine, t0 + timedelta(days=6), "X") == []
    for who in ("X", "Y"):
        found = _items(engine, t0 + timedelta(days=8), who)
        assert [(i["story_id"], i["detail"]) for i in found] == [("prov", "cons")]
