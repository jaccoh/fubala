"""Children of a prep story read its design through a story: ref."""

import json

from sqlmodel import Session, select

from app import prep_children
from app.models import Story, StoryNote
from app.runner import StoryRunner, _kind_line


def _create(client, **body) -> dict:
    r = client.post("/api/v1/stories", json={"title": "t", **body})
    assert r.status_code in (200, 201), r.text
    return r.json()


def test_create_story_depending_on_prep_gets_prep_ref(client):
    prep = _create(client, kind="prep")
    child = _create(client, depends_on=[prep["id"]], refs=[f"story:{prep['id']}"])
    assert child["refs"] == [f"story:{prep['id']}"]
    child = _create(client, depends_on=[prep["id"]])
    assert child["refs"] == [f"story:{prep['id']}"]
    plain = _create(client)
    other = _create(client, depends_on=[plain["id"]])
    assert other["refs"] == []


def test_create_child_sets_prep_ref(client):
    prep = _create(client, kind="prep")
    cid, err = prep_children.create_child(
        client.app.state.engine,
        prep["id"],
        {"title": "c", "description": "d", "depends_on": [prep["id"]]},
    )
    assert err is None
    with Session(client.app.state.engine) as db:
        assert json.loads(db.get(Story, cid).refs) == [f"story:{prep['id']}"]


def test_prep_kind_line_forbids_promising_a_repo_file():
    for block in (True, False):
        text = _kind_line("prep", "abc", children_block=block)
        assert "Never promise or name a repo file" in text
        assert "story:<this story id>" in text


def test_story_waits_for_unapproved_ref_spec(client):
    engine = client.app.state.engine
    target = _create(client)
    waiter = _create(client, refs=[f"story:{target['id']}"])
    for _ in range(2):
        with Session(engine) as db:
            assert not StoryRunner._story_refs_ready(db, db.get(Story, waiter["id"]))
    with Session(engine) as db:
        notes = db.exec(
            select(StoryNote).where(StoryNote.story_id == waiter["id"])
        ).all()
        assert [n.body for n in notes] == [
            f"waiting for ref story:{target['id']}: spec not approved (status backlog)"
        ]
        t = db.get(Story, target["id"])
        t.status = "done"
        t.spec = "## Goal\ndesign"
        db.add(t)
        db.commit()
        assert StoryRunner._story_refs_ready(db, db.get(Story, waiter["id"]))


def _set(engine, sid, **fields):
    with Session(engine) as db:
        s = db.get(Story, sid)
        for k, v in fields.items():
            setattr(s, k, v)
        db.add(s)
        db.commit()


def test_failed_target_with_approved_spec_is_readable(client, tmp_path):
    from app import refs as story_refs
    from app.models import StoryEvent

    engine = client.app.state.engine
    target = _create(client)
    waiter = _create(client, refs=[f"story:{target['id']}"])
    _set(engine, target["id"], status="failed", spec="## Goal\nx")
    with Session(engine) as db:
        assert not StoryRunner._story_refs_ready(db, db.get(Story, waiter["id"]))
        db.add(StoryEvent(story_id=target["id"], kind="spec_approved", data="{}"))
        db.commit()
        assert StoryRunner._story_refs_ready(db, db.get(Story, waiter["id"]))
        assert story_refs.story_spec_readable(db, db.get(Story, target["id"]))
        manifest = story_refs._stage_story(
            db, tmp_path, f"story:{target['id']}", target["id"]
        )
        assert manifest["ref"] == f"story:{target['id']}"


def test_unreadable_ref_shows_reason_warning_and_my_work(client):
    from datetime import UTC, datetime

    from app import my_work

    engine = client.app.state.engine
    target = _create(client)
    _set(engine, target["id"], status="failed", spec="## Goal\nx")
    waiter = _create(client, refs=[f"story:{target['id']}"])
    assert any(f"story:{target['id']}" in w for w in waiter["warnings"])
    _set(engine, waiter["id"], status="queued")
    r = client.get(f"/api/v1/stories/{waiter['id']}")
    assert f"story:{target['id']}" in r.json()["freeze_reason"]
    r = client.patch(f"/api/v1/stories/{waiter['id']}", json={"refs": [f"story:{target['id']}"]})
    assert r.status_code == 200, r.text
    assert any(f"story:{target['id']}" in w for w in r.json()["warnings"])
    with Session(engine) as db:
        from app.models import Project

        db.add(Project(id="p1", name="proj-p1", root="/tmp/p1", coordinator="cora"))
        w = db.get(Story, waiter["id"])
        w.project_id = "p1"
        db.add(w)
        db.commit()
        out = my_work.build_my_work(db, "cora", datetime.now(UTC))
    kinds = [i for i in out["items"] if i["kind"] == "ref_wait"]
    assert [i["story_id"] for i in kinds] == [waiter["id"]]
