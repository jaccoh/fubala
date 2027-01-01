"""Repeated rejections become one proposed lesson, on Postgres."""

import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlalchemy import event, insert, select
from sqlmodel import Session

from app import (
    memory,
    memory_batch,
    memory_capture,
    memory_contradictions,
    memory_repeats,
)
from app.main import create_app
from app.memory_models import memory_contradictions as pair_table
from app.memory_models import memory_facts, memory_log
from app.models import Project, Story
from app.runner import StoryRunner, record_event

CAPTURE = memory_capture.sweep
SWEEP = memory_repeats.sweep
BASE = "/api/v1/memory"
REASON = "The export loads every row in memory, stream it instead"


@pytest.fixture
def client(memory_pg, monkeypatch):
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    # only the tests sweep, not the scheduler
    monkeypatch.setattr(memory_capture, "sweep", lambda engine: None)
    monkeypatch.setattr(memory_repeats, "sweep", lambda engine: None)
    monkeypatch.setattr(StoryRunner, "_start_memory_batch", lambda self: None)
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        with Session(app.state.engine) as db:
            db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
            db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Kim"))
            db.commit()
            for i in range(1, 8):
                project = "pb" if i == 7 else "pa"
                db.add(Story(id=f"s{i}", title=f"S{i}", status="backlog", project_id=project))
            db.commit()
        CAPTURE(app.state.engine)  # everything after this is captured
        yield c


def _rows(client):
    with client.app.state.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(memory_facts)).mappings()]


def _reject(client, story, reason=REASON) -> str:
    before = {f["id"] for f in _rows(client)}
    with Session(client.app.state.engine) as db:
        record_event(db, story, "status", {"code_reject": True, "to": "executing"})
        record_event(db, story, "note", {"reason": reason, "by": "Kim"})
        db.commit()
    CAPTURE(client.app.state.engine)
    (new,) = {f["id"] for f in _rows(client)} - before
    return new


def _sweep(client):
    SWEEP(client.app.state.engine)


def _proposals(client):
    return [f for f in _rows(client) if "proposed_for" in f["doc"]]


def _candidates(client):
    res = client.get("/api/v1/my_work", params={"as": "Kim"})
    assert res.status_code == 200, res.text
    items = [i for i in res.json()["items"] if i["kind"] == "memory_candidates"]
    return [f for i in items for f in i["facts"]]


def _state(client, fact_id, action):
    body = {"action": action, "by": "Kim", "reason": "because"}
    res = client.post(f"{BASE}/facts/{fact_id}/state", json=body)
    assert res.status_code == 200, res.text


def _three(client):
    ids = [_reject(client, s) for s in ("s1", "s2", "s3")]
    _sweep(client)
    (proposal,) = _proposals(client)
    return ids, proposal


def test_three_stories_give_one_proposal(client):
    ids, proposal = _three(client)
    doc = proposal["doc"]
    assert (proposal["kind"], proposal["state"], proposal["scope"]) == (
        "lesson",
        "candidate",
        "project",
    )
    assert (doc["trust"], doc["text"]) == ("pipeline", REASON)
    assert doc["proposed_for"] == ["s1", "s2", "s3"]
    assert [s["candidate"] for s in doc["sources"]] == ids
    (listed,) = _candidates(client)
    assert listed["id"] == proposal["id"] and listed["story_ids"] == ["s1", "s2", "s3"]
    _sweep(client)
    assert _proposals(client) == [proposal]
    _state(client, ids[0], "restore")
    _sweep(client)  # a restored candidate stays out
    assert next(f for f in _rows(client) if f["id"] == ids[0])["state"] == "candidate"


def test_the_sweep_does_not_merge_a_contradicted_candidate(client):
    ids = [_reject(client, s) for s in ("s1", "s2", "s3")]
    other = _reject(client, "s4", "Invoices are sent on Fridays")
    with memory.transaction(client.app.state.engine) as conn:
        facts = [memory.lock_fact(conn, i) for i in (ids[0], other)]
        assert memory_contradictions.report(conn, *facts, "Kim", "human")
    _sweep(client)
    (proposal,) = _proposals(client)
    assert proposal["doc"]["proposed_for"] == ["s1", "s2", "s3"]
    assert len(proposal["doc"]["sources"]) == 3
    states = {f["id"]: f["state"] for f in _rows(client)}
    assert [states[i] for i in ids] == ["candidate", "replaced", "replaced"]


@pytest.mark.parametrize("stories", [("s1", "s2"), ("s1", "s1", "s1")])
def test_too_few_stories_give_none(client, stories):
    for story in stories:
        _reject(client, story)
    _sweep(client)
    assert _proposals(client) == [] and len(_candidates(client)) == len(stories)


def test_rejections_the_batch_merged_give_a_proposal(client):
    texts = ("Stream the export", "Do not buffer rows", "Memory blows up on big files")
    first, *others = [_reject(client, s, t) for s, t in zip(("s1", "s2", "s3"), texts, strict=True)]
    with memory.transaction(client.app.state.engine) as conn:
        for fact_id in others:
            target = memory.lock_fact(conn, first)
            item = {"relation": "same"}
            memory_batch._apply_item(conn, item, memory.lock_fact(conn, fact_id), target)
    _sweep(client)
    (proposal,) = _proposals(client)
    assert proposal["doc"]["proposed_for"] == ["s1", "s2", "s3"]
    assert len(proposal["doc"]["sources"]) == 3
    _sweep(client)
    assert len(_proposals(client)) == 1
    assert [f["id"] for f in _candidates(client)] == [proposal["id"]]


def test_a_fourth_story_joins_and_later_repeats_are_counted(client):
    _three(client)
    _reject(client, "s7")  # another project
    _sweep(client)
    (proposal,) = _proposals(client)
    assert proposal["doc"]["proposed_for"] == ["s1", "s2", "s3", "s7"]
    assert len(proposal["doc"]["sources"]) == 4 and proposal["scope"] == "general"
    _state(client, proposal["id"], "accept")
    late = _reject(client, "s4")
    _sweep(client)
    _sweep(client)
    (lesson,) = _proposals(client)
    assert [r["story"] for r in lesson["doc"]["repeats"]] == ["s4"]
    assert next(f for f in _rows(client) if f["id"] == late)["state"] == "replaced"


def test_a_declined_proposal_does_not_return(client):
    _, proposal = _three(client)
    _state(client, proposal["id"], "retire")
    _sweep(client)
    _reject(client, "s1")
    _sweep(client)
    assert [p["id"] for p in _proposals(client)] == [proposal["id"]]
    for story in ("s4", "s5"):
        _reject(client, story)
    _sweep(client)
    assert len(_proposals(client)) == 1
    _reject(client, "s6")
    _sweep(client)
    new = [p for p in _proposals(client) if p["id"] != proposal["id"]]
    assert [p["doc"]["proposed_for"] for p in new] == [["s4", "s5", "s6"]]


def test_old_rejections_do_not_count(client, monkeypatch):
    for story in ("s1", "s2", "s3"):
        _reject(client, story)
    later = datetime.now(UTC) + timedelta(days=memory_repeats.REPEAT_DAYS + 1)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return later

    monkeypatch.setattr(memory_repeats, "datetime", Later)
    _sweep(client)
    assert _proposals(client) == []


@contextmanager
def _recorded(client):
    """Transactions begun and row locks taken by this thread, not the scheduler."""
    engine = client.app.state.engine
    me = threading.get_ident()
    seen = {"begins": 0, "locks": []}

    def begin(conn):
        if threading.get_ident() == me:
            seen["begins"] += 1

    def execute(conn, cursor, statement, *args):
        if threading.get_ident() == me and "FOR UPDATE" in statement:
            seen["locks"].append(statement)

    event.listen(engine, "begin", begin)
    event.listen(engine, "before_cursor_execute", execute)
    try:
        yield seen
    finally:
        event.remove(engine, "begin", begin)
        event.remove(engine, "before_cursor_execute", execute)


def _recorded_sweep(client) -> dict:
    with _recorded(client) as seen:
        _sweep(client)
    return seen


def _two(client) -> list[str]:
    return [_reject(client, "s1"), _reject(client, "s2", "Invoices are sent on Fridays")]


def _log_contradiction(client, fact_id, other_id):
    """A `contradict` row as written before pairs existed."""
    with memory.transaction(client.app.state.engine) as conn:
        conn.execute(
            insert(memory_log).values(
                fact_id=fact_id,
                action="contradict",
                after={"state": "candidate"},
                by="Kim",
                role="human",
                reason=f"contradicts {other_id}",
                at=datetime.now(UTC),
            )
        )


def _pairs(client):
    with client.app.state.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(pair_table)).mappings()]


def test_a_logged_contradiction_without_a_pair_gets_one(client):
    first, second = _two(client)
    baseline = _recorded_sweep(client)["begins"]
    _log_contradiction(client, first, second)
    _log_contradiction(client, second, first)
    opened = _recorded_sweep(client)["begins"]
    _sweep(client)
    (pair,) = _pairs(client)
    assert (pair["first_id"], pair["second_id"]) == tuple(sorted((first, second)))
    assert pair["state"] == "open"
    assert opened == baseline + 1


@pytest.mark.parametrize("settled", [False, True], ids=["open", "settled"])
def test_a_recorded_pair_takes_no_lock(client, settled):
    first, second = _two(client)
    baseline = _recorded_sweep(client)["begins"]
    with memory.transaction(client.app.state.engine) as conn:
        facts = [memory.lock_fact(conn, i) for i in (first, second)]
        assert memory_contradictions.report(conn, *facts, "Kim", "human")
    if settled:
        (pair,) = _pairs(client)
        with memory.transaction(client.app.state.engine) as conn:
            memory_contradictions.settle(
                conn,
                pair["id"],
                role="human",
                action="keep_both",
                loser=None,
                by="Kim",
                reason="because",
                quote=None,
                date=None,
            )
    _log_contradiction(client, second, first)  # `report` logged the other direction
    seen = _recorded_sweep(client)
    assert seen == {"begins": baseline, "locks": []}


@pytest.mark.parametrize("state", ["retired", "replaced"])
def test_a_logged_contradiction_of_a_gone_fact_takes_no_lock(client, state):
    first, second = _two(client)
    with memory.transaction(client.app.state.engine) as conn:
        fact = memory.lock_fact(conn, second)
        doc = {"replaced_by": first} if state == "replaced" else None
        memory.save_fact(conn, "retire", fact, "Kim", "human", state=state, doc=doc)
    baseline = _recorded_sweep(client)["begins"]
    _log_contradiction(client, first, second)
    seen = _recorded_sweep(client)
    assert seen == {"begins": baseline, "locks": []}
    assert _pairs(client) == []
