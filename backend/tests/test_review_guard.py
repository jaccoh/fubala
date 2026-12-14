"""Review-cycle guard: agents cannot remove or skip a cycle story; a human
postpones a cycle once, and at 2 x review_every the review comes back."""

from __future__ import annotations

import json

import pytest
from sqlmodel import Session, select
from test_review_trigger import (  # noqa: F401 - engine and repo are fixtures
    check,
    commit,
    engine,
    git,
    make_project,
    repo,
)

from app import auth, review_cadence, review_freeze, review_guard, review_trigger, workspaces
from app.models import (
    Project,
    ReviewCycle,
    Story,
    StoryEvent,
    StoryNote,
    StoryPriority,
    StoryStatus,
    utcnow,
)

# name -> (method, path suffix, body, status the target must be in, extra columns)
ROUTES = {
    "delete": ("DELETE", "", None, StoryStatus.BACKLOG, {}),
    "discard": ("POST", "/discard", None, StoryStatus.FAILED, {"base_ref": "abc123"}),
    "cancel": ("POST", "/cancel", {"by": "t"}, StoryStatus.IN_PROGRESS, {}),
    "supersede": ("POST", "/supersede", {"reason": "dup", "by": "t"}, StoryStatus.BACKLOG, {}),
    "unqueue": ("POST", "/unqueue", None, StoryStatus.QUEUED, {}),
    "decline": ("POST", "/decline", {"reason": "no", "by": "t"}, StoryStatus.UNREFINED, {}),
}
AFTER = {
    "discard": StoryStatus.BACKLOG,
    "cancel": StoryStatus.FAILED,
    "supersede": StoryStatus.SUPERSEDED,
    "unqueue": StoryStatus.BACKLOG,
    "decline": StoryStatus.SUPERSEDED,
}
TARGETS = ("review", "dependent")


def _cycle(client, target="review", status=StoryStatus.QUEUED, **cols) -> dict:
    """An open cycle with a review story and one dependent; `target` gets
    `status` and `cols`, the other story stays out of its way."""
    client.portal.call(client.app.state.story_runner.stop)
    with Session(client.app.state.engine) as db:
        project = Project(name="p", root="/tmp/review-guard-none")
        db.add(project)
        db.flush()
        on_review = target == "review"
        review = Story(
            title="review", project_id=project.id, model="echo/dev",
            status=status if on_review else StoryStatus.QUEUED,
            **(cols if on_review else {}),
        )
        db.add(review)
        db.flush()
        dep = Story(
            title="fix", project_id=project.id, model="echo/dev",
            depends_on=json.dumps([review.id]),
            status=StoryStatus.DONE if on_review else status,
            **({} if on_review else cols),
        )
        db.add(dep)
        cycle = ReviewCycle(
            project_id=project.id, from_sha="a", to_sha="b", review_story_id=review.id
        )
        db.add(cycle)
        db.commit()
        return {
            "project": project.id,
            "cycle": cycle.id,
            "review": review.id,
            "dependent": dep.id,
            "target": review.id if on_review else dep.id,
        }


def _as_agent(monkeypatch) -> None:
    monkeypatch.setattr(auth, "caller_role", lambda request: "agent")
    monkeypatch.setattr(review_guard, "caller_role", lambda request: "agent")


def _call(client, name, sid):
    method, suffix, body, _, _ = ROUTES[name]
    return client.request(method, f"/api/v1/stories/{sid}{suffix}", json=body)


def _story(client, sid) -> Story | None:
    with Session(client.app.state.engine) as db:
        return db.get(Story, sid)


def _events(client, sid) -> list[tuple[str, dict]]:
    with Session(client.app.state.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
    return [(r.kind, json.loads(r.data)) for r in rows]


def _postpone(client, ids, reason="release week"):
    return client.post(
        f"/api/v1/projects/{ids['project']}/review-cycles/{ids['cycle']}/postpone",
        json={"reason": reason, "by": "owner"},
    )


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("name", list(ROUTES))
def test_agent_is_refused_on_a_cycle_story(client, monkeypatch, name, target):
    _, _, _, status, cols = ROUTES[name]
    ids = _cycle(client, target, status, **cols)
    _as_agent(monkeypatch)
    r = _call(client, name, ids["target"])
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == (
        "review cycle story: agents cannot remove or skip it; "
        "a human can postpone the cycle once with a reason"
    )
    assert _story(client, ids["target"]).status == status
    assert _events(client, ids["target"]) == []


@pytest.mark.parametrize("target", TARGETS)
@pytest.mark.parametrize("name", list(ROUTES))
def test_human_keeps_every_action(client, monkeypatch, name, target):
    monkeypatch.setattr(workspaces, "discard", lambda *a, **k: None)
    _, _, _, status, cols = ROUTES[name]
    ids = _cycle(client, target, status, **cols)
    r = _call(client, name, ids["target"])
    if (name, target) == ("supersede", "review"):
        # the open cycle's review story goes through the abandon route instead
        assert r.status_code == 409, r.text
        return
    assert r.status_code in (200, 204), r.text
    if name == "delete":
        # a deleted story keeps no events, so there is no actor_role to record
        assert _story(client, ids["target"]) is None
        return
    assert _story(client, ids["target"]).status == AFTER[name]
    roles = [
        data["actor_role"] for _, data in _events(client, ids["target"]) if "actor_role" in data
    ]
    assert roles and set(roles) == {"legacy"}


def test_agent_outside_an_open_cycle_is_not_refused(client, monkeypatch):
    ids = _cycle(client, "dependent", StoryStatus.QUEUED)
    with Session(client.app.state.engine) as db:
        cycle = db.get(ReviewCycle, ids["cycle"])
        cycle.status = "done"
        db.add(cycle)
        db.commit()
    _as_agent(monkeypatch)
    assert _call(client, "unqueue", ids["dependent"]).status_code == 200


def test_cycle_protected_covers_the_transitive_tree_only(client):
    ids = _cycle(client)
    with Session(client.app.state.engine) as db:
        gate = Story(title="gate", project_id=ids["project"],
                     depends_on=json.dumps([ids["dependent"]]))
        free = Story(title="free", project_id=ids["project"])
        elsewhere = Story(title="no project", depends_on=json.dumps([ids["review"]]))
        db.add_all([gate, free, elsewhere])
        db.commit()
        review = db.get(Story, ids["review"])
        assert review_guard.cycle_protected(db, review)
        assert review_guard.cycle_protected(db, gate)
        assert not review_guard.cycle_protected(db, free)
        assert not review_guard.cycle_protected(db, elsewhere)
        cycle = db.get(ReviewCycle, ids["cycle"])
        cycle.status = "done"
        db.add(cycle)
        db.commit()
        assert not review_guard.cycle_protected(db, review)


@pytest.mark.parametrize("target", TARGETS)
def test_agent_rework_reject_returns_the_story_to_queued(client, monkeypatch, target):
    ids = _cycle(client, target, StoryStatus.HUMAN_REVIEW)
    _as_agent(monkeypatch)
    r = client.post(
        f"/api/v1/stories/{ids['target']}/reject", json={"reason": "rework", "by": "coord"}
    )
    assert r.status_code == 200, r.text
    assert _story(client, ids["target"]).status == StoryStatus.QUEUED


def test_human_postpones_once_and_the_freeze_lifts(client):
    ids = _cycle(client)
    eng = client.app.state.engine
    with Session(eng) as db:
        assert ids["project"] in review_freeze.frozen_project_cycles(db)
    r = _postpone(client, ids, reason="  release week  ")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["postponed_at"] and out["postponed_by"] == "owner"
    assert out["postpone_reason"] == "release week"
    assert _story(client, ids["review"]).status == StoryStatus.BACKLOG
    with Session(eng) as db:
        assert ids["project"] not in review_freeze.frozen_project_cycles(db)
    events = _events(client, ids["review"])
    status = next(data for kind, data in events if kind == "status")
    note = next(data for kind, data in events if kind == "note")
    assert (status["from"], status["to"]) == (StoryStatus.QUEUED, StoryStatus.BACKLOG)
    assert status["actor_role"] == note["actor_role"] == "legacy"
    assert note["reason"] == "release week"

    again = _postpone(client, ids)
    assert again.status_code == 409, again.text


def test_postpone_refusals(client, monkeypatch):
    ids = _cycle(client, "review", StoryStatus.EXECUTING)
    assert _postpone(client, ids, reason="   ").status_code == 422
    assert _postpone(client, ids, reason="").status_code == 422
    # the review story is mid-run
    assert _postpone(client, ids).status_code == 409
    wrong = client.post(
        f"/api/v1/projects/nope/review-cycles/{ids['cycle']}/postpone", json={"reason": "r"}
    )
    assert wrong.status_code == 404
    with Session(client.app.state.engine) as db:
        other = Project(name="other", root="/tmp/review-guard-other")
        db.add(other)
        db.commit()
        other_id = other.id
    wrong = client.post(
        f"/api/v1/projects/{other_id}/review-cycles/{ids['cycle']}/postpone",
        json={"reason": "r"},
    )
    assert wrong.status_code == 404
    _as_agent(monkeypatch)
    r = _postpone(client, ids)
    assert r.status_code == 403, r.text
    with Session(client.app.state.engine) as db:
        cycle = db.get(ReviewCycle, ids["cycle"])
        assert cycle.postponed_at is None and cycle.postponed_by is None
    assert _story(client, ids["review"]).status == StoryStatus.EXECUTING


def _abandon(client, ids, reason="unusable review story"):
    return client.post(
        f"/api/v1/projects/{ids['project']}/review-cycles/{ids['cycle']}/abandon",
        json={"reason": reason, "by": "owner"},
    )


def _cycle_status(client, ids) -> str:
    with Session(client.app.state.engine) as db:
        return db.get(ReviewCycle, ids["cycle"]).status


def test_human_abandons_an_open_cycle(client):
    ids = _cycle(client)
    r = _abandon(client, ids)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "abandoned" and out["completed_at"]
    assert (out["from_sha"], out["to_sha"]) == ("a", "b")
    assert _cycle_status(client, ids) == "abandoned"


def test_agent_cannot_abandon_a_cycle(client, monkeypatch):
    ids = _cycle(client)
    _as_agent(monkeypatch)
    r = _abandon(client, ids)
    assert r.status_code == 403, r.text
    assert _cycle_status(client, ids) == "open"
    assert _story(client, ids["review"]).status == StoryStatus.QUEUED
    assert _events(client, ids["review"]) == []


def test_abandon_needs_a_reason(client):
    ids = _cycle(client)
    assert _abandon(client, ids, reason="   ").status_code == 422
    assert _abandon(client, ids, reason="").status_code == 422
    assert _cycle_status(client, ids) == "open"


def test_abandon_refuses_a_cycle_that_is_not_open(client):
    ids = _cycle(client)
    assert _abandon(client, ids).status_code == 200
    again = _abandon(client, ids)
    assert again.status_code == 409, again.text
    wrong = client.post(
        f"/api/v1/projects/nope/review-cycles/{ids['cycle']}/abandon", json={"reason": "r"}
    )
    assert wrong.status_code == 404


def test_abandon_refuses_a_mid_run_tree_member_and_writes_nothing(client):
    ids = _cycle(client, "dependent", StoryStatus.EXECUTING)
    r = _abandon(client, ids)
    assert r.status_code == 409, r.text
    assert ids["dependent"] in r.json()["detail"]
    assert _cycle_status(client, ids) == "open"
    assert _story(client, ids["review"]).status == StoryStatus.QUEUED
    assert _story(client, ids["dependent"]).status == StoryStatus.EXECUTING
    assert _events(client, ids["review"]) == []
    with Session(client.app.state.engine) as db:
        assert db.exec(select(StoryNote)).all() == []


def test_abandon_supersedes_the_live_tree_with_the_reason(client, monkeypatch):
    monkeypatch.setattr(workspaces, "discard", lambda *a, **k: None)
    ids = _cycle(client, "dependent", StoryStatus.HUMAN_REVIEW)
    with Session(client.app.state.engine) as db:
        done = Story(title="landed fix", project_id=ids["project"], status=StoryStatus.DONE,
                     depends_on=json.dumps([ids["review"]]))
        gate = Story(title="gate", project_id=ids["project"], status=StoryStatus.FAILED,
                     error="boom", depends_on=json.dumps([ids["dependent"]]))
        free = Story(title="free", project_id=ids["project"], status=StoryStatus.BACKLOG)
        db.add_all([done, gate, free])
        db.commit()
        done_id, gate_id, free_id = done.id, gate.id, free.id
    assert _abandon(client, ids, reason="  old template  ").status_code == 200
    before = {
        ids["review"]: StoryStatus.QUEUED,
        ids["dependent"]: StoryStatus.HUMAN_REVIEW,
        gate_id: StoryStatus.FAILED,
    }
    for sid, prev in before.items():
        story = _story(client, sid)
        assert story.status == StoryStatus.SUPERSEDED
        assert story.error is None and story.land_state is None
        (event,) = _events(client, sid)
        assert event[0] == "status"
        assert event[1] == {
            "from": prev, "to": StoryStatus.SUPERSEDED, "superseded": True,
            "review_cycle": ids["cycle"], "cycle_abandoned": True,
            "reason": "old template", "by": "owner", "actor_role": "legacy",
        }
        with Session(client.app.state.engine) as db:
            (note,) = db.exec(select(StoryNote).where(StoryNote.story_id == sid)).all()
        assert note.body == f"Superseded: review cycle {ids['cycle']} abandoned: old template"
        assert note.author == "owner"
    assert _story(client, done_id).status == StoryStatus.DONE
    assert _story(client, free_id).status == StoryStatus.BACKLOG
    assert _events(client, done_id) == [] and _events(client, free_id) == []
    with Session(client.app.state.engine) as db:
        assert ids["project"] not in review_freeze.frozen_project_cycles(db)


def test_abandon_keeps_the_baseline_and_the_next_cycle_covers_the_range(
    client, repo, monkeypatch  # noqa: F811
):
    # no scheduler tick may file or complete a cycle behind the assertions
    monkeypatch.setattr(review_trigger, "has_dirty", lambda: False)
    client.portal.call(client.app.state.story_runner.stop)
    eng = client.app.state.engine
    path, base, _ = repo
    pid = make_project(eng, path, base, every=2)
    first = check(eng, pid)
    assert first is not None
    with Session(eng) as db:
        cycle = db.exec(select(ReviewCycle)).one()
        ids = {"project": pid, "cycle": cycle.id}
        assert cycle.from_sha == base
    assert _abandon(client, ids).status_code == 200
    assert _story(client, first).status == StoryStatus.SUPERSEDED
    with Session(eng) as db:
        counted = review_cadence.count_since(db.get(Project, pid), db)
        assert counted["baseline_sha"] == db.get(ReviewCycle, ids["cycle"]).from_sha == base
        assert review_cadence.last_done_cycle(db, pid) is None
        # the abandon itself files nothing
        assert db.exec(select(ReviewCycle).where(ReviewCycle.status == "open")).first() is None

    second = check(eng, pid)
    assert second is not None and second != first
    with Session(eng) as db:
        new = db.exec(select(ReviewCycle).where(ReviewCycle.status == "open")).one()
        assert new.review_story_id == second
        assert (new.from_sha, new.to_sha) == (base, repo[2])


def test_human_supersede_of_the_open_review_story_points_at_abandon(client):
    ids = _cycle(client, "review", StoryStatus.BACKLOG)
    r = _call(client, "supersede", ids["review"])
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert f"/projects/{ids['project']}/review-cycles/{ids['cycle']}/abandon" in detail
    assert "abandon_review_cycle" in detail
    assert _story(client, ids["review"]).status == StoryStatus.BACKLOG
    assert _events(client, ids["review"]) == []
    assert _cycle_status(client, ids) == "open"


def test_postponed_review_comes_back_urgent_at_twice_review_every(engine, repo):  # noqa: F811
    path, base, _ = repo
    pid = make_project(engine, path, base, every=2)
    sid = check(engine, pid)  # three commits since the baseline: the cycle opens
    assert sid is not None
    with Session(engine) as db:
        cycle = db.exec(select(ReviewCycle)).one()
        # count_since counts from the same baseline as the open cycle
        counted = review_cadence.count_since(db.get(Project, pid), db)
        assert counted["baseline_sha"] == cycle.from_sha == base
        assert counted["commits_since"] == 3
        cycle.postponed_at = utcnow()
        cycle.postponed_by = "owner"
        cycle.postpone_reason = "release week"
        story = db.get(Story, sid)
        story.status = StoryStatus.BACKLOG
        story.priority = StoryPriority.NORMAL
        story.queued_at = None
        db.add_all([cycle, story])
        db.commit()

    def state():
        with Session(engine) as db:
            cycle = db.exec(select(ReviewCycle)).one()
            story = db.get(Story, sid)
            events = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
            frozen = pid in review_freeze.frozen_project_cycles(db)
            return (
                story.status, story.priority, story.queued_at is not None,
                cycle.postponed_at is not None, cycle.postponed_by, cycle.postpone_reason,
                frozen, len(events),
            )

    before = state()
    assert check(engine, pid) is None  # 3 < 2 x 2: nothing changes
    assert state() == before
    assert before[:4] == (StoryStatus.BACKLOG, StoryPriority.NORMAL, False, True)
    assert before[6] is False

    commit(path, "e")
    git(path, "update-ref", "refs/remotes/origin/main", "main")
    assert check(engine, pid) is None
    after = state()
    assert after == (
        StoryStatus.QUEUED, StoryPriority.URGENT, True,
        False, "owner", "release week",
        True, before[7] + 1,
    )
    with Session(engine) as db:
        last = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()[-1]
        data = json.loads(last.data)
        assert (data["from"], data["to"]) == (StoryStatus.BACKLOG, StoryStatus.QUEUED)
        assert data["commits_since"] == 4

    assert check(engine, pid) is None  # idempotent: a later tick changes nothing
    assert state() == after


def test_migration_adds_postponed_columns_to_old_review_cycles(tmp_path, monkeypatch):
    import legacy_schema
    from fastapi.testclient import TestClient

    from app.main import create_app

    cols = ["postponed_at", "postponed_by", "postpone_reason"]
    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    with TestClient(create_app(gateway=object())) as c:
        pid = c.post("/api/v1/projects", json={"name": "old", "root": "/tmp"}).json()["id"]
    legacy_schema.drop_columns("review_cycles", cols)
    assert not set(cols) & legacy_schema.columns("review_cycles")

    with TestClient(create_app(gateway=object())) as c:
        assert c.get(f"/api/v1/projects/{pid}/review-status").status_code == 200
    migrated = legacy_schema.columns("review_cycles")
    assert set(cols) <= migrated

    # a further start is a no-op
    with TestClient(create_app(gateway=object())) as c:
        assert c.get(f"/api/v1/projects/{pid}/review-status").status_code == 200
    assert legacy_schema.columns("review_cycles") == migrated
