"""GET /api/v1/my_work and the MCP my_work tool."""

import json
import re
from datetime import timedelta

import anyio
import pytest
from mcp.client import Client
from sqlalchemy import event
from sqlalchemy.exc import InvalidRequestError
from sqlmodel import Session, select

from app import mcp_tools as mcp
from app.main import create_app
from app.mcp_tools import build_mcp_server
from app.models import (
    Epic,
    EpicProject,
    Project,
    ReviewCycle,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
    TrainBatch,
    utcnow,
)
from app.my_work import build_my_work, my_work_options, unfinished_owner_ask
from app.schemas import HEAVY_KEYS

URL = "/api/v1/my_work"


def _seed(client, specs, projects=(("pa", "X"), ("pb", "X"), ("pc", "Y"))):
    """Insert projects and stories; specs are (id, project, status, kwargs)."""
    with Session(client.app.state.engine) as db:
        for pid, coord in projects:
            db.add(Project(id=pid, name=f"proj-{pid}", root=f"/tmp/{pid}", coordinator=coord))
        for sid, pid, status, kw in specs:
            db.add(Story(id=sid, title=f"title-{sid}", project_id=pid, status=status, **kw))
        db.commit()


def _event(client, sid, kind, data, hours_ago):
    with Session(client.app.state.engine) as db:
        db.add(
            StoryEvent(
                story_id=sid,
                kind=kind,
                data=json.dumps(data),
                created_at=utcnow() - timedelta(hours=hours_ago),
            )
        )
        db.commit()


def _get(client, name):
    return client.get(URL, params={"as": name})


def test_coordinator_view_filters_and_orders(client):
    _seed(
        client,
        [
            ("g1", "pa", StoryStatus.HUMAN_REVIEW, {}),
            ("g2", "pb", StoryStatus.HUMAN_REVIEW, {}),
            (
                "f1",
                "pa",
                StoryStatus.FAILED,
                {"fail_kind": "deliberate", "error": "x\nmissing: a key"},
            ),
            ("i1", "pb", StoryStatus.UNREFINED, {}),
            ("b1", "pa", StoryStatus.BACKLOG, {}),
            ("other", "pc", StoryStatus.HUMAN_REVIEW, {}),
            ("plain", "pa", StoryStatus.FAILED, {}),
        ],
    )
    _event(client, "g1", "status", {"to": "human_review"}, 1)
    _event(client, "g2", "status", {"to": "human_review"}, 5)
    _event(client, "f1", "status", {"to": "failed"}, 2)
    body = _get(client, "X").json()
    assert body["as"] == "X" and body["view"] == "coordinator"
    got = [(i["kind"], i["story_id"]) for i in body["items"]]
    assert got == [
        ("gate", "g2"),
        ("gate", "g1"),
        ("deliberate_fail", "f1"),
        ("intake", "i1"),
        ("ready_to_queue", "b1"),
    ]
    for i in body["items"]:
        assert i["since"] and i["age_h"] >= 0
        assert i["link"] == f"/board?story={i['story_id']}"
    fail = body["items"][2]
    assert fail["detail"] == "missing: a key" and fail["action"] == "Supply: missing: a key"


def test_gate_stage_follows_spec_approved(client):
    _seed(
        client,
        [
            ("s1", "pa", StoryStatus.HUMAN_REVIEW, {}),
            ("s2", "pa", StoryStatus.HUMAN_REVIEW, {}),
        ],
    )
    _event(client, "s2", "spec_approved", {}, 1)
    stages = {i["story_id"]: i["stage"] for i in _get(client, "X").json()["items"]}
    assert stages == {"s1": "spec", "s2": "code"}


def test_owner_wait_in_both_views_not_ready(client):
    _seed(
        client,
        [("w1", "pa", StoryStatus.BACKLOG, {})],
    )
    r = client.patch(
        "/api/v1/stories/w1", json={"waiting_on": "owner", "waiting_question": "Which?"}
    )
    assert r.status_code == 200
    owner = _get(client, "owner").json()
    assert owner["view"] == "owner"
    assert [(i["kind"], i["detail"]) for i in owner["items"]] == [("owner_wait", "Which?")]
    coord = [(i["kind"], i["story_id"]) for i in _get(client, "X").json()["items"]]
    assert coord == [("owner_wait", "w1")]


def test_unfinished_dependency_blocks_ready(client):
    _seed(
        client,
        [
            ("d1", "pa", StoryStatus.EXECUTING, {}),
            ("d2", "pa", StoryStatus.DONE, {}),
            ("blocked", "pa", StoryStatus.BACKLOG, {"depends_on": json.dumps(["d1"])}),
            ("missing", "pa", StoryStatus.BACKLOG, {"depends_on": json.dumps(["nope"])}),
            ("ok", "pa", StoryStatus.BACKLOG, {"depends_on": json.dumps(["d2"])}),
        ],
    )
    _event(client, "d2", "status", {"to": "done"}, 1)
    ids = [i["story_id"] for i in _get(client, "X").json()["items"]]
    assert ids == ["ok"]


def test_stale_after_72_hours(client):
    _seed(
        client,
        [
            ("old", "pa", StoryStatus.HUMAN_REVIEW, {}),
            ("new", "pa", StoryStatus.HUMAN_REVIEW, {}),
        ],
    )
    _event(client, "old", "status", {"to": "human_review"}, 80)
    _event(client, "new", "status", {"to": "human_review"}, 10)
    items = {i["story_id"]: i for i in _get(client, "X").json()["items"]}
    assert items["old"]["stale"] is True and items["new"]["stale"] is False
    assert items["old"]["age_h"] == round(items["old"]["age_h"], 1)


def test_missing_as_is_422_and_unknown_is_404(client):
    _seed(client, [])
    assert client.get(URL).status_code == 422
    res = _get(client, "nobody")
    assert res.status_code == 404
    for name in ("X", "Y", "owner"):
        assert name in res.json()["detail"]


def test_tool_schema_has_as_and_renderer_takes_unknown_kind(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mw.db"))
    server = build_mcp_server(create_app())

    async def run():
        async with Client(server) as c:
            return {t.name: t for t in (await c.list_tools()).tools}

    tool = anyio.run(run)["my_work"]
    assert "as" in tool.input_schema["properties"]
    assert "as" not in tool.input_schema.get("required", [])
    line = mcp._render_my_work(
        {
            "as": "X",
            "items": [
                {
                    "kind": "future_kind",
                    "age_h": 1.5,
                    "stale": False,
                    "project": "p",
                    "title": "t",
                    "action": "do it",
                    "story_id": "abc",
                }
            ],
        }
    )
    assert "future_kind" in line and "abc" in line


def test_tool_wrapper_renames_reserved_argument():
    seen = {}

    @mcp._tool
    async def probe(as_: str, raw: bool = False) -> str:
        seen["as_"] = as_
        return "ok"

    try:
        assert anyio.run(lambda: probe(**{"as": "X"})) == "ok"
    finally:
        mcp.TOOLS.remove(probe)
    assert seen == {"as_": "X"}


def _batch(client, bid, pid, state, hours_ago=None, **kw):
    with Session(client.app.state.engine) as db:
        b = TrainBatch(id=bid, project_id=pid, state=state, **kw)
        if hours_ago is not None:
            b.state_changed_at = utcnow() - timedelta(hours=hours_ago)
        db.add(b)
        db.commit()


def _trains(client, name):
    return [(i["kind"], i["batch_id"]) for i in _get(client, name).json()["items"]]


def test_stuck_batches_two_hours_and_merged_none(client):
    _seed(client, [])
    _batch(client, "old00000", "pa", "open", 2.5)
    _batch(client, "new00000", "pa", "open", 1)
    _batch(client, "form0000", "pa", "forming", 3)
    _batch(client, "mrgd0000", "pa", "merged", 30)
    assert sorted(_trains(client, "X")) == [("train", "form0000"), ("train", "old00000")]
    assert _trains(client, "Y") == [] and _trains(client, "owner") == []
    items = {i["batch_id"]: i for i in _get(client, "X").json()["items"]}
    assert items["old00000"]["title"] == "Train batch old00000"
    assert items["old00000"]["story_id"] is None
    assert items["old00000"]["link"] == "/board?project=pa"
    assert items["old00000"]["action"] == "Train batch open for 2 h"
    with Session(client.app.state.engine) as db:
        db.get(Project, "pa").train_paused = True
        db.commit()
    items = {i["batch_id"]: i for i in _get(client, "X").json()["items"]}
    assert items["old00000"]["action"].endswith("; train paused")


def test_red_batch_items(client):
    _seed(
        client,
        [
            ("m1", "pa", StoryStatus.HUMAN_REVIEW, {"error": "boom"}),
            ("m2", "pa", StoryStatus.HUMAN_REVIEW, {}),
            ("m3", "pa", StoryStatus.HUMAN_REVIEW, {}),
            ("m4", "pa", StoryStatus.HUMAN_REVIEW, {}),
        ],
    )
    for sid, bid in (("m1", "redleaf0"), ("m2", "redpar00"), ("m3", "redmove0")):
        _event(
            client,
            sid,
            "status",
            {"to": "human_review", "merge_train": True, "train_batch_id": bid, "error": "boom"},
            5,
        )
    _event(client, "m3", "status", {"to": "backlog"}, 1)
    _batch(
        client,
        "redleaf0",
        "pa",
        "red",
        9,
        story_ids=json.dumps(["m1"]),
        failed_tests=json.dumps(["t::a", "t::b"]),
    )
    _batch(client, "redpar00", "pa", "red", 9, story_ids=json.dumps(["m2"]))
    _batch(client, "child000", "pa", "merged", 1, parent_batch_id="redpar00")
    _batch(client, "redmove0", "pa", "red", 9, story_ids=json.dumps(["m3"]))
    _batch(client, "redplain", "pa", "red", 9, story_ids=json.dumps(["m4"]))
    body = _get(client, "X").json()
    trains = [i for i in body["items"] if i["kind"] == "train"]
    assert [i["batch_id"] for i in trains] == ["redleaf0"]
    assert trains[0]["detail"] == "t::a, t::b"
    assert trains[0]["age_h"] == 5.0
    kinds = [i["kind"] for i in body["items"]]
    assert kinds.index("train") > max(i for i, k in enumerate(kinds) if k == "gate")


def test_train_sorts_between_fail_and_intake(client):
    _seed(
        client,
        [
            ("f1", "pa", StoryStatus.FAILED, {"fail_kind": "deliberate"}),
            ("i1", "pa", StoryStatus.UNREFINED, {}),
        ],
    )
    _batch(client, "stuck000", "pa", "open", 5)
    assert [i["kind"] for i in _get(client, "X").json()["items"]] == [
        "deliberate_fail",
        "train",
        "intake",
    ]


def test_state_change_stamps_and_legacy_null(client):
    _seed(client, [])
    with Session(client.app.state.engine) as db:
        db.add(
            TrainBatch(
                id="legacy00",
                project_id="pa",
                state="open",
                created_at=utcnow() - timedelta(hours=4),
            )
        )
        db.commit()
        b = db.get(TrainBatch, "legacy00")
        assert b.state_changed_at is not None
        b.state_changed_at = None
        db.add(b)
        db.commit()
        assert db.get(TrainBatch, "legacy00").state_changed_at is None
        b.state = "red"
        db.add(b)
        db.commit()
        assert db.get(TrainBatch, "legacy00").state_changed_at is not None
        b.state_changed_at = None
        b.state = "open"
        db.add(b)
        db.commit()
        b.state_changed_at = None
        db.add(b)
        db.commit()
    assert _trains(client, "X") == [("train", "legacy00")]
    _batch(client, "second00", "pa", "forming", 3)
    assert len(_trains(client, "X")) == 2


def _epics(client, specs):
    """specs are (id, state, project ids, extra Epic kwargs)."""
    with Session(client.app.state.engine) as db:
        for eid, state, pids, kw in specs:
            db.add(Epic(id=eid, title=f"epic-{eid}", state=state, **kw))
            for pid in pids:
                db.add(EpicProject(epic_id=eid, project_id=pid))
        db.commit()


def _epic_kinds(client, name):
    items = _get(client, name).json()["items"]
    return {(i["kind"], i["epic_id"]) for i in items if i["kind"].startswith("epic_")}


def test_epic_ready_to_close(client):
    _seed(
        client,
        [
            ("d1", "pa", StoryStatus.DONE, {"epic_id": "done"}),
            ("d2", "pa", StoryStatus.SUPERSEDED, {"epic_id": "done"}),
            ("k1", "pa", StoryStatus.DONE, {"epic_id": "open"}),
            ("k2", "pa", StoryStatus.BACKLOG, {"epic_id": "open"}),
        ],
    )
    _epics(
        client,
        [("done", "active", [], {}), ("open", "active", [], {}), ("empty", "active", [], {})],
    )
    assert _epic_kinds(client, "owner") == {("epic_ready_to_close", "done")}
    item = next(i for i in _get(client, "owner").json()["items"] if i["epic_id"] == "done")
    assert item["story_id"] is None and item["project_id"] == "pa"
    assert item["title"] == "epic-done" and item["link"] == "/board?epic=done"
    assert item["action"] == "Close the epic"


def test_epic_all_superseded_is_not_ready_to_close(client):
    _seed(
        client,
        [
            ("s1", "pa", StoryStatus.SUPERSEDED, {"epic_id": "sup"}),
            ("s2", "pa", StoryStatus.SUPERSEDED, {"epic_id": "sup"}),
            ("m1", "pa", StoryStatus.DONE, {"epic_id": "mix"}),
            ("m2", "pa", StoryStatus.SUPERSEDED, {"epic_id": "mix"}),
        ],
    )
    _epics(client, [("sup", "active", [], {}), ("mix", "active", [], {})])
    assert _epic_kinds(client, "owner") == {("epic_ready_to_close", "mix")}


def test_epic_ready_to_activate_respects_limit(client):
    _seed(client, [])
    with Session(client.app.state.engine) as db:
        db.get(Project, "pb").active_limit = 1
        db.add(db.get(Project, "pb"))
        db.commit()
    _epics(
        client,
        [
            ("free", "planned", ["pa"], {}),
            ("full", "planned", ["pb"], {}),
            ("busy", "active", ["pb"], {}),
        ],
    )
    assert _epic_kinds(client, "owner") == {("epic_ready_to_activate", "free")}


def test_epic_kinds_absent_for_coordinator_only(client):
    _seed(client, [("d1", "pa", StoryStatus.DONE, {"epic_id": "done"})])
    _epics(client, [("done", "active", [], {}), ("plan", "planned", ["pa"], {})])
    assert _epic_kinds(client, "owner") != set()
    assert _epic_kinds(client, "X") == set()


def test_planned_epic_blocks_ready_to_queue(client):
    _seed(client, [("s1", "pa", StoryStatus.BACKLOG, {"epic_id": "e"})])
    _epics(client, [("e", "planned", ["pa"], {})])

    def ready():
        return {
            i["story_id"]
            for i in _get(client, "X").json()["items"]
            if i["kind"] == "ready_to_queue"
        }

    assert ready() == set()
    with Session(client.app.state.engine) as db:
        db.get(Epic, "e").state = "active"
        db.commit()
    assert ready() == {"s1"}


def _cycle(client, pid, review, **kw):
    with Session(client.app.state.engine) as db:
        db.add(ReviewCycle(id="cyc12345", project_id=pid, from_sha="a", to_sha="b",
                           review_story_id=review, **kw))
        db.commit()


def _stuck(client):
    return [i for i in _get(client, "X").json()["items"] if i["kind"] == "review_cycle_stuck"]


def test_review_cycle_stuck_items(client):
    _seed(
        client,
        [
            ("rev", "pa", StoryStatus.QUEUED, {}),
            ("c1", "pa", StoryStatus.HUMAN_REVIEW,
             {"depends_on": '["rev"]', "error": "land failed: conflict"}),
            ("c2", "pa", StoryStatus.FAILED, {"depends_on": '["rev"]', "error": "boom"}),
            ("c3", "pa", StoryStatus.HUMAN_REVIEW, {"depends_on": '["rev"]', "error": "other"}),
        ],
    )
    _cycle(client, "pa", "rev")
    items = _stuck(client)
    assert sorted(i["story_id"] for i in items) == ["c1", "c2"]
    first = next(i for i in items if i["story_id"] == "c1")
    assert "cyc12345" in first["title"] and "c1" in first["title"]
    assert first["action"] == (
        "Review cycle cyc12345 stuck: child c1 human_review: land failed: conflict"
    )
    assert first["detail"] == "land failed: conflict"


def test_review_cycle_stuck_none_when_postponed(client):
    _seed(
        client,
        [
            ("rev", "pa", StoryStatus.QUEUED, {}),
            ("c1", "pa", StoryStatus.FAILED, {"depends_on": '["rev"]', "error": "boom"}),
        ],
    )
    _cycle(client, "pa", "rev", postponed_at=utcnow())
    assert _stuck(client) == []


def _task(**kw):
    return {"kind": StoryKind.TASK, "assignee": "X", **kw}


def test_coordinator_task_for_assignee_only(client):
    created = utcnow() - timedelta(hours=5)
    _seed(client, [("t1", "pa", StoryStatus.BACKLOG, _task(created_at=created))])
    for name in ("X", " X "):
        items = _get(client, name).json()["items"]
        assert [(i["kind"], i["story_id"]) for i in items] == [("coordinator_task", "t1")]
        assert 4.9 <= items[0]["age_h"] <= 5.2
        assert items[0]["assignee"] == "X"
        assert items[0]["overdue"] is False and items[0]["due"] is None
    assert _get(client, "Y").json()["items"] == []
    assert _get(client, "owner").json()["items"] == []


def test_coordinator_task_case_insensitive_and_owner_alias(client):
    _seed(
        client,
        [
            ("t1", "pa", StoryStatus.BACKLOG, _task(assignee=" x ")),
            ("t2", "pa", StoryStatus.BACKLOG, _task(assignee="owner")),
        ],
    )
    assert [i["story_id"] for i in _get(client, "X").json()["items"]] == ["t1"]
    assert [i["story_id"] for i in _get(client, "owner").json()["items"]] == ["t2"]


def test_coordinator_task_overdue(client):
    today = utcnow().date()
    _seed(
        client,
        [
            ("past", "pa", StoryStatus.BACKLOG, _task(due=today - timedelta(days=1))),
            ("future", "pa", StoryStatus.BACKLOG, _task(due=today + timedelta(days=1))),
            ("none", "pa", StoryStatus.BACKLOG, _task()),
        ],
    )
    by_id = {i["story_id"]: i for i in _get(client, "X").json()["items"]}
    assert by_id["past"]["overdue"] is True
    assert by_id["past"]["due"] == (today - timedelta(days=1)).isoformat()
    assert by_id["future"]["overdue"] is False
    assert by_id["none"]["overdue"] is False


def test_done_task_not_shown_and_open_task_not_ready_to_queue(client):
    _seed(
        client,
        [
            ("done", "pa", StoryStatus.DONE, _task()),
            ("open", "pa", StoryStatus.BACKLOG, _task()),
        ],
    )
    items = _get(client, "X").json()["items"]
    assert [(i["kind"], i["story_id"]) for i in items] == [("coordinator_task", "open")]


def test_render_coordinator_task_overdue():
    out = mcp._render_my_work(
        {
            "as": "X",
            "items": [
                {
                    "kind": "coordinator_task",
                    "age_h": 3,
                    "overdue": True,
                    "due": "2026-01-01",
                    "assignee": "X",
                    "title": "t",
                    "action": "Do the task",
                    "story_id": "t1",
                }
            ],
        }
    )
    assert "coordinator_task" in out and "OVERDUE" in out
    assert "due 2026-01-01" in out and "for X" in out


def test_no_memory_candidates_item_without_postgres(client):
    if client.app.state.engine.dialect.name == "postgresql":
        pytest.skip("the memory is there")
    _seed(client, [])
    res = _get(client, "X")
    assert res.status_code == 200
    assert [i for i in res.json()["items"] if i["kind"] == "memory_candidates"] == []


def _long_texts(*extra):
    return {k: "x" * 500 for k in (*HEAVY_KEYS, "evidence", *extra)}


def _recorded(client, call):
    """(statement, parameters) of every statement `call` issues."""
    seen = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append((statement, parameters))

    event.listen(client.app.state.engine, "before_cursor_execute", record)
    try:
        call()
    finally:
        event.remove(client.app.state.engine, "before_cursor_execute", record)
    return seen


def test_long_texts_are_read_by_id_only(client):
    client.portal.call(client.app.state.story_runner.stop)
    _seed(
        client,
        [
            ("spec-gate", "pa", StoryStatus.HUMAN_REVIEW, _long_texts("error")),
            (
                "fail",
                "pa",
                StoryStatus.FAILED,
                {**_long_texts("error"), "fail_kind": "deliberate"},
            ),
            ("rev", "pa", StoryStatus.QUEUED, {}),
            ("child", "pa", StoryStatus.FAILED, {**_long_texts("error"), "depends_on": '["rev"]'}),
            ("member", "pa", StoryStatus.HUMAN_REVIEW, _long_texts("error")),
            ("bystander-done", "pa", StoryStatus.DONE, _long_texts("error")),
            ("bystander-backlog", "pa", StoryStatus.BACKLOG, _long_texts("error")),
            ("ask", "pa", StoryStatus.QUEUED, {"asked_by": "owner"}),
        ],
    )
    _cycle(client, "pa", "rev")
    _event(
        client,
        "member",
        "status",
        {"to": "human_review", "merge_train": True, "train_batch_id": "red00000"},
        5,
    )
    _batch(client, "red00000", "pa", "red", 9, story_ids=json.dumps(["member"]))
    got = {}
    with Session(client.app.state.engine) as db:
        ask = db.get(Story, "ask")

        def call():
            got["coord"] = build_my_work(db, "X", utcnow())
            got["owner"] = build_my_work(db, "owner", utcnow())
            got["ask"] = unfinished_owner_ask(db, ask)

        seen = _recorded(client, call)
    kinds = {(i["kind"], i["story_id"]) for i in got["coord"]["items"]}
    assert {("gate", "spec-gate"), ("deliberate_fail", "fail")} <= kinds
    assert ("review_cycle_stuck", "child") in kinds
    assert "train" in {k for k, _ in kinds}
    assert got["ask"] == "building"

    heavy = re.compile(rf"\bstories\.({'|'.join((*HEAVY_KEYS, 'evidence', 'error'))})\b")
    reads = [(s, p) for s, p in seen if heavy.search(s.partition("FROM")[0])]
    assert reads
    for statement, parameters in reads:
        assert re.search(r"\bstories\.id (IN|=)", statement), statement
        assert not {"bystander-done", "bystander-backlog"} & set(parameters), statement


def test_unloaded_column_raises_without_a_query(client):
    client.portal.call(client.app.state.story_runner.stop)
    _seed(client, [("s1", "pa", StoryStatus.QUEUED, {"spec": "long"})])
    with Session(client.app.state.engine) as db:
        story = db.exec(select(Story).options(my_work_options())).one()

        def read():
            with pytest.raises(InvalidRequestError):
                _ = story.spec

        assert _recorded(client, read) == []


def test_story_stays_readable_after_unfinished_owner_ask(client):
    client.portal.call(client.app.state.story_runner.stop)
    _seed(client, [("ask", "pa", StoryStatus.QUEUED, {"asked_by": "owner", "spec": "long"})])
    with Session(client.app.state.engine) as db:
        story = db.get(Story, "ask")
        assert unfinished_owner_ask(db, story) == "building"
        assert story.spec == "long"
