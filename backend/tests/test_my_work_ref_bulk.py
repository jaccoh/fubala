"""ref_wait items are resolved in bulk: the statement count of build_my_work
does not grow with the number of queued stories."""

from __future__ import annotations

import json

from sqlalchemy import event
from sqlmodel import Session

from app import refs
from app.models import Project, Story, StoryEvent, StoryStatus, utcnow
from app.my_work import build_my_work

SPEC = "## Goal\nx"


def _seed(engine, n):
    with Session(engine) as db:
        db.add(Project(id="pa", name="proj-pa", root="/tmp/pa", coordinator="X"))
        db.add(Story(id="t_done", title="t", project_id="pa", status=StoryStatus.DONE, spec=SPEC))
        db.add(Story(id="t_fa", title="t", project_id="pa", status=StoryStatus.FAILED, spec=SPEC))
        db.add(Story(id="t_fb", title="t", project_id="pa", status=StoryStatus.FAILED, spec=SPEC))
        db.add(StoryEvent(story_id="t_fa", kind="spec_approved", data="{}"))
        for i in range(n):
            ids = ["nope", "t_done", "t_fa", "t_fb"]
            if i % 2:
                ids = ["t_done", "t_fa"]  # readable only
            elif i % 3 == 0:
                ids = ["t_fb", "nope"]
            db.add(
                Story(
                    id=f"q{i}",
                    title="q",
                    project_id="pa",
                    status=StoryStatus.QUEUED,
                    refs=json.dumps([f"story:{x}" for x in ids] + ["bogus", "unblocks:zz"]),
                )
            )
        db.commit()


def _count(engine):
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        with Session(engine) as db:
            build_my_work(db, "X", utcnow())
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements)


def test_statement_count_does_not_grow(client):
    client.portal.call(client.app.state.story_runner.stop)
    engine = client.app.state.engine
    _seed(engine, 1)
    one = _count(engine)
    with Session(engine) as db:
        for i in range(1, 5):
            db.add(Story(id=f"q{i}", title="q", project_id="pa", status=StoryStatus.QUEUED,
                         refs=json.dumps(["story:nope", "story:t_fa", "story:t_fb"])))
        db.commit()
    five = _count(engine)
    assert one == five


def test_same_text_as_single(client):
    client.portal.call(client.app.state.story_runner.stop)
    engine = client.app.state.engine
    _seed(engine, 6)
    with Session(engine) as db:
        queued = [db.get(Story, f"q{i}") for i in range(6)]
        got = refs.ref_wait_reasons(db, queued)
        for s in queued:
            assert got.get(s.id) == refs.ref_wait_reason(db, s)
        assert "q1" not in got and "q3" not in got
        assert got["q0"] == "waiting for ref story:t_fb: spec not approved (status failed)"
        assert got["q2"] == "waiting for ref story:nope: unknown story"
