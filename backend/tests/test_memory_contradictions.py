"""Contradictions between two facts, on Postgres."""

from datetime import UTC, datetime

import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlalchemy import insert, select
from sqlmodel import Session

from app import memory, memory_capture, memory_pack, memory_repeats, memory_sources
from app.main import create_app
from app.memory_models import memory_contradictions, memory_facts, memory_log
from app.models import Project, Story

SWEEP = memory_repeats.sweep
BASE = "/api/v1/memory"


@pytest.fixture
def client(memory_pg, monkeypatch):
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    # only the tests sweep, not the scheduler
    monkeypatch.setattr(memory_capture, "sweep", lambda engine: None)
    monkeypatch.setattr(memory_repeats, "sweep", lambda engine: None)
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        with Session(app.state.engine) as db:
            db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
            db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Noor"))
            db.commit()
            db.add(Story(id="s1", title="Deploys", status="backlog", project_id="pa"))
            db.commit()
        yield c


def _body(text, *, kind="decision", day="2026-12-01", quote="zo is het", **fields):
    source = {"type": "chat", "quote": quote, "date": day}
    body = {"by": "Kim", "kind": kind, "scope": "project", "project": "pa", "text": text}
    return {**body, "source": source, **fields}


def _post(client, text, **fields) -> str:
    res = client.post(f"{BASE}/facts", json=_body(text, **fields))
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _pair(client, *, kinds=("decision", "decision"), days=("2026-12-01", "2026-12-02")):
    first = _post(client, "Deploys happen on weekdays only", kind=kinds[0], day=days[0])
    second = _post(
        client,
        "Weekend releases are fine when announced",
        kind=kinds[1],
        day=days[1],
        relation=f"contradicts:{first}",
    )
    return first, second


def _get(client, fact_id):
    return client.get(f"{BASE}/facts/{fact_id}").json()


def _rows(client, table):
    with client.app.state.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def _cid(client):
    (row,) = _rows(client, memory_contradictions)
    return row["id"]


def _settle(client, action, loser=None, by="Kim", **fields):
    body = {"action": action, "loser": loser, "by": by, "reason": "because", **fields}
    return client.post(f"{BASE}/contradictions/{_cid(client)}", json=body)


def _items(client, name, *kinds):
    res = client.get("/api/v1/my_work", params={"as": name})
    assert res.status_code == 200, res.text
    wanted = kinds or ("memory_contradiction", "memory_question")
    return [i for i in res.json()["items"] if i["kind"] in wanted]


def _sweeps(client):
    SWEEP(client.app.state.engine)
    memory_sources.sweep(client.app.state.engine, git=False)


QUOTE = {"quote": "doe het zo", "date": "2026-12-20"}


def test_two_owner_rules_of_one_date_are_one_question_to_the_owner(client):
    first, second = _pair(client, kinds=("owner_rule",) * 2, days=("2026-12-01",) * 2)
    (item,) = _items(client, "owner")
    assert item["kind"] == "memory_question" and item["contradiction_id"] == _cid(client)
    assert {f["id"] for f in item["facts"]} == {first, second}
    assert [(f["quote"], f["date"]) for f in item["facts"]] == [("zo is het", "2026-12-01")] * 2
    assert [i["kind"] for i in _items(client, "Kim")] == ["memory_question"]
    assert _items(client, "Noor") == []
    assert _settle(client, "keep_both").status_code == 422  # every answer is quoted
    assert _settle(client, "retire", first).status_code == 422
    assert _settle(client, "retire", first, **QUOTE).status_code == 200
    assert _items(client, "owner") == []


def test_of_two_dated_owner_rules_only_the_older_may_lose(client):
    older, newer = _pair(client, kinds=("owner_rule",) * 2)
    (item,) = _items(client, "Kim")
    assert item["kind"] == "memory_contradiction" and _items(client, "owner") == []
    res = _settle(client, "replace", newer, **QUOTE)
    assert res.status_code == 409 and "ask_owner" in res.json()["detail"]
    assert _settle(client, "replace", older).status_code == 422
    assert _settle(client, "replace", older, **QUOTE).status_code == 200
    assert _get(client, older)["state"] == f"replaced by {newer}"
    assert _get(client, newer)["state"] == "current"
    assert _settle(client, "keep_both").status_code == 409


def test_ask_owner_turns_it_into_one_question(client):
    _pair(client, kinds=("owner_rule",) * 2)
    assert _settle(client, "ask_owner").json()["state"] == "owner"
    assert [i["kind"] for i in _items(client, "owner")] == ["memory_question"]
    assert [i["kind"] for i in _items(client, "Kim")] == ["memory_question"]


def test_an_owner_rule_is_never_changed_and_the_other_fact_doubts(client):
    rule = _post(client, "Deploys happen on weekdays only", kind="owner_rule")
    before = _rows(client, memory_facts)[0]
    other = _post(client, "Weekend releases are fine", relation=f"contradicts:{rule}")
    _sweeps(client)
    after = next(f for f in _rows(client, memory_facts) if f["id"] == rule)
    assert [after[k] for k in ("kind", "state", "doc")] == [
        before[k] for k in ("kind", "state", "doc")
    ]
    assert _get(client, other)["state"] == "doubtful"
    assert _items(client, "Kim", "doubtful_facts") == []
    for action in ("confirm", "accept"):
        res = client.post(
            f"{BASE}/facts/{other}/state", json={"action": action, "by": "Kim", "reason": "x"}
        )
        assert res.status_code == 409, res.text
    assert _cid(client) in client.post(
        f"{BASE}/facts/{other}/state", json={"action": "confirm", "by": "Kim", "reason": "x"}
    ).json()["detail"]
    res = _settle(client, "replace", rule, **QUOTE)
    assert res.status_code == 422 and "only by an owner_rule" in res.json()["detail"]
    assert _settle(client, "keep_both").status_code == 200
    assert _get(client, other)["state"] == "current"
    assert _get(client, other)["history"][-1]["action"] == "confirm"


def test_two_owner_rules_stay_as_they_are_through_both_sweeps(client):
    _pair(client, kinds=("owner_rule",) * 2)
    before = sorted(_rows(client, memory_facts), key=lambda f: f["id"])
    _sweeps(client)
    after = sorted(_rows(client, memory_facts), key=lambda f: f["id"])
    keys = ("id", "kind", "state", "doc")
    assert [[f[k] for k in keys] for f in after] == [[f[k] for k in keys] for f in before]


@pytest.mark.parametrize("action", ["replace", "retire", "keep_both"])
def test_two_ordinary_facts_wait_for_an_answer(client, action):
    first, second = _pair(client)
    _sweeps(client)
    assert {_get(client, i)["state"] for i in (first, second)} == {"current"}
    assert _settle(client, action, first, reason=" ").status_code == 422
    assert _settle(client, action, first, by="Noor").status_code == 403
    assert _settle(client, action, first).status_code == 200
    states = {"replace": f"replaced by {second}", "retire": "retired", "keep_both": "current"}
    assert _get(client, first)["state"] == states[action]
    assert _get(client, second)["state"] == "current"
    (pair,) = _rows(client, memory_contradictions)
    assert (pair["state"], pair["outcome"], pair["reason"]) == ("settled", action, "because")
    if action == "keep_both":
        assert [_get(client, i)["history"][-1]["reason"] for i in (first, second)] == [
            "because"
        ] * 2


def test_pack_and_block_name_the_other_fact_until_settled(client):
    first, second = _pair(client)

    def texts():
        pack = client.get(f"{BASE}/pack", params={"project": "pa"}).json()["pack"]
        with memory.transaction(client.app.state.engine) as conn:
            block, _, _ = memory_pack.prompt_block(
                conn,
                role="coder",
                project_id="pa",
                epic_id=None,
                story_text="deploys weekend releases",
                cited=set(),
            )
        return pack, block

    for text in texts():
        assert f"Contradicts {second}." in text and f"Contradicts {first}." in text
    assert _settle(client, "keep_both").status_code == 200
    for text in texts():
        assert first in text and "Contradicts" not in text


def test_a_settled_pair_does_not_return(client):
    first, second = _pair(client)
    assert _settle(client, "keep_both").status_code == 200
    res = client.post(
        f"{BASE}/facts",
        json=_body("Deploys happen on weekdays only", relation=f"contradicts:{second}"),
    )
    assert (res.status_code, res.json()["id"]) == (200, first)
    # a row from before pairs existed is opened by the sweep, a known pair is not
    _sweeps(client)
    assert [p["state"] for p in _rows(client, memory_contradictions)] == ["settled"]
    assert _items(client, "Kim") == []


def test_existing_tools_answer_a_pair(client):
    first, second = _pair(client)
    res = client.post(
        f"{BASE}/facts/{first}/state", json={"action": "retire", "by": "Kim", "reason": "old"}
    )
    assert res.status_code == 200, res.text
    (pair,) = _rows(client, memory_contradictions)
    assert (pair["state"], pair["outcome"]) == ("settled", "retired")


def test_the_target_must_be_live_and_in_reach(client):
    other = _post(client, "Beta ships daily", by="Noor", project="pb")
    for target in (other, "m-000000000000"):
        res = client.post(
            f"{BASE}/facts", json=_body("Alpha ships daily", relation=f"contradicts:{target}")
        )
        assert res.status_code == 422, res.text
    mine = _post(client, "Alpha ships daily")
    body = _body("Alpha ships daily", relation=f"contradicts:{mine}")
    res = client.post(f"{BASE}/facts", json=body)
    assert res.status_code == 422 and "itself" in res.json()["detail"]
    res = client.post(f"{BASE}/facts", json=_body("Alpha ships daily now"))
    assert res.status_code == 409 and "contradicts:<id>" in res.json()["detail"]["message"]


def test_the_sweep_opens_a_pair_for_an_old_log_row(client):
    first = _post(client, "Deploys happen on weekdays only")
    second = _post(client, "Weekend releases are fine")
    with client.app.state.engine.begin() as conn:
        conn.execute(
            insert(memory_log).values(
                fact_id=second,
                action="contradict",
                after={"state": "current"},
                by="memory-batch",
                role="agent",
                reason=f"contradicts {first}",
                at=datetime.now(UTC),
            )
        )
    _sweeps(client)
    _sweeps(client)
    assert [p["state"] for p in _rows(client, memory_contradictions)] == ["open"]
