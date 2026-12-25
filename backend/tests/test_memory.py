"""The memory store and search, on Postgres."""

import logging
from concurrent.futures import ThreadPoolExecutor

import anyio
import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from mcp.client import Client
from sqlalchemy import func, select, text
from sqlmodel import Session, SQLModel

from app import memory
from app.main import create_app
from app.mcp_tools import build_mcp_server
from app.memory_models import memory_facts
from app.models import Epic, EpicProject, Project

BASE = "/api/v1/memory"
RULE = "Always merge through a pull request"
SOURCE = {"type": "chat", "quote": "altijd via een PR", "date": "2026-12-01"}


@pytest.fixture
def client(memory_pg, monkeypatch):
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        with Session(app.state.engine) as db:
            db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
            db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Noor"))
            db.add(Project(id="pc", name="gamma", root="/tmp/pc", coordinator="Sam", enabled=False))
            db.add(Epic(id="ep", title="epic"))
            db.add(EpicProject(epic_id="ep", project_id="pb"))
            db.commit()
        yield c


def _post(client, fact_text=RULE, **fields):
    body = {
        "by": "Kim",
        "kind": "decision",
        "scope": "general",
        "text": fact_text,
        "source": SOURCE,
        **fields,
    }
    return client.post(f"{BASE}/facts", json=body)


def _state(client, fact_id, action, by="Kim", **fields):
    body = {"action": action, "by": by, "reason": "because", **fields}
    return client.post(f"{BASE}/facts/{fact_id}/state", json=body)


def _search(client, *phrasings, **filters):
    res = client.post(f"{BASE}/search", json={"phrasings": list(phrasings), **filters})
    assert res.status_code == 200, res.text
    return res.json()


def _get(client, fact_id):
    return client.get(f"{BASE}/facts/{fact_id}").json()


def _count(client):
    with client.app.state.engine.connect() as conn:
        return conn.scalar(select(func.count()).select_from(memory_facts))


def _human(client):
    res = client.post("/api/v1/auth/bootstrap", json={"label": "owner", "secret": "s3cret"})
    return {"Authorization": f"Bearer {res.json()['token']}"}


def _tool(app, name, args):
    async def run():
        async with Client(build_mcp_server(app)) as c:
            return (await c.call_tool(name, args)).content[0].text

    return anyio.run(run)


def test_memory_tables_are_not_in_sqlmodel_metadata(client):
    assert not {"memory_facts", "memory_log"} & set(SQLModel.metadata.tables)


def test_rule_recorded_over_mcp_is_found_by_a_separate_client(client):
    out = _tool(
        client.app,
        "remember_fact",
        {
            "by": "kim",
            "kind": "owner_rule",
            "scope": "general",
            "text": RULE,
            "source_type": "chat",
            "source_quote": SOURCE["quote"],
            "source_date": SOURCE["date"],
        },
    )
    assert out.startswith("created"), out
    other = create_app(gateway=FakeGateway())
    with TestClient(other):
        found = _tool(other, "search_memory", {"phrasings": ["pull request"]})
        fact_id = found.split()[1]
        history = _tool(other, "get_fact", {"fact_id": fact_id})
        refused = _tool(
            other,
            "set_fact_state",
            {"fact_id": fact_id, "action": "retire", "by": "x", "reason": "no"},
        )
    for part in (SOURCE["quote"], SOURCE["date"], "[current]", "trust owner"):
        assert part in found
    assert "create by kim" in history
    assert "403" in refused


def test_dutch_and_english_phrasings_and_not_known(client):
    fact_id = _post(
        client,
        "Deploys happen on Friday",
        words="uitrollen vrijdag",
        why="the weekend is quiet",
        tags=["release"],
    ).json()["id"]
    for phrasing in ("when do we deploy", "wanneer is de uitrol op vrijdag", "release", "weekends"):
        assert [h["id"] for h in _search(client, phrasing)["hits"]] == [fact_id], phrasing
    assert _search(client, "banana smoothie") == {"hits": [], "answer": "not known"}
    assert _search(client, "!!!")["answer"] == "not known"


def test_stop_words_do_not_match_alone_with_others(client):
    _post(client, "Store de sleutel in the vault")
    assert _search(client, "de banana")["hits"] == []


def test_search_filters_order_and_limit(client):
    general = _post(client, "Lint runs before merge").json()["id"]
    project = _post(
        client, "Lint uses ruff", scope="project", project="alpha", kind="fact"
    ).json()["id"]
    candidate = _post(
        client, "Lint could be faster", scope="epic", epic="ep", by="agent", kind="lesson"
    ).json()["id"]

    def ids(**filters):
        return [h["id"] for h in _search(client, "lint", **filters)["hits"]]

    assert ids()[-1] == candidate
    assert set(ids()) == {general, project, candidate}
    assert ids(scope="project") == [project]
    assert ids(project="alpha") == [project]
    assert ids(epic="ep") == [candidate]
    assert ids(kinds=["decision"]) == [general]
    assert ids(since="2999-01-01T00:00:00Z") == []
    assert len(ids(limit=1)) == 1
    for bad in ({"limit": 51}, {"phrasings": []}, {"phrasings": ["x"] * 7}, {"phrasings": [" "]}):
        body = {"phrasings": ["lint"], **bad}
        assert client.post(f"{BASE}/search", json=body).status_code == 422, bad
    body = {"phrasings": ["x" * 201]}
    assert client.post(f"{BASE}/search", json=body).status_code == 422


def test_replaced_fact(client):
    old = _post(client, "The dev server runs on port 5173").json()["id"]
    res = _post(client, "Vite was dropped", relation=f"replaces:{old}")
    assert res.status_code == 201
    new = res.json()["id"]
    hits = _search(client, "vite", "dev server port")["hits"]
    assert [(h["id"], h["state"]) for h in hits] == [
        (new, "current"),
        (old, f"replaced by {new}"),
    ]
    fact = _get(client, old)
    assert fact["state"] == f"replaced by {new}" and fact["replaced_by"] == new
    assert [h["action"] for h in fact["history"]] == ["create", "replace"]
    # not live any more: neither replaceable nor compared
    assert _post(client, "x y", relation=f"replaces:{old}").status_code == 422
    assert _post(client, "The dev server runs on port 5173").status_code == 201


def test_replace_refusals(client):
    rule = _post(client, kind="owner_rule").json()["id"]
    current = _post(client, "Use uv for Python").json()["id"]
    candidate = _post(client, "Cache the wheels", by="agent").json()["id"]
    assert _post(client, "No", relation=f"replaces:{rule}").status_code == 422
    assert _post(client, "No", by="agent", relation=f"replaces:{current}").status_code == 403
    other_scope = _post(
        client, "No", scope="project", project="pa", relation=f"replaces:{current}"
    )
    assert other_scope.status_code == 422
    assert _post(client, "No", relation="replaces:m-nothing").status_code == 422
    assert _post(client, "No", relation="whatever").status_code == 422
    res = _post(client, "Cache the sdists", by="agent", relation=f"replaces:{candidate}")
    assert res.status_code == 201 and res.json()["state"] == "candidate"


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"source": {"type": "chat", "date": "2026-12-01"}}, 422),
        ({"source": {"type": "chat", "quote": "q"}}, 422),
        ({"source": {"type": "chat", "quote": " ", "date": "2026-12-01"}}, 422),
        ({"trust": "outside"}, 422),
        ({"by": "agent"}, 403),
        ({"by": "Sam"}, 403),  # coordinator of a disabled project only
        ({"scope": "project", "project": "pa", "by": "Noor"}, 403),
        ({"scope": "epic", "epic": "ep", "by": "Kim"}, 403),
    ],
)
def test_owner_rule_refusals(client, fields, status):
    # without a human token the caller's role is legacy
    assert client.get("/api/v1/auth/whoami").json()["role"] == "legacy"
    assert _post(client, kind="owner_rule", **fields).status_code == status
    assert _count(client) == 0


def test_privileged_writers_and_trust(client):
    def stored(fact_text, **fields):
        res = _post(client, fact_text, **fields)
        assert res.status_code == 201, res.text
        return res.json()["state"], res.json()["trust"]

    assert stored("one", by="  KIM ") == ("current", "coordinator")
    assert stored("two", scope="project", project="pa") == ("current", "coordinator")
    assert stored("three", scope="epic", epic="ep", by="noor") == ("current", "coordinator")
    assert stored("four", kind="owner_rule") == ("current", "owner")
    assert stored("five", by="agent") == ("candidate", "pipeline")
    assert stored("six", by="agent", trust="outside") == ("candidate", "outside")
    assert _post(client, "seven", by="agent", trust="owner").status_code == 403
    assert _post(client, "seven", by="agent", trust="coordinator").status_code == 403
    human = _human(client)
    res = client.post(
        f"{BASE}/facts",
        headers=human,
        json={"by": "me", "kind": "fact", "scope": "general", "text": "eight", "source": SOURCE},
    )
    assert (res.json()["state"], res.json()["trust"]) == ("current", "owner")


def test_scope_and_required_fields(client):
    assert _post(client, scope="project").status_code == 422
    assert _post(client, scope="project", project="nope").status_code in (404, 422)
    assert _post(client, scope="epic").status_code == 422
    assert _post(client, scope="epic", epic="nope").status_code == 422
    assert _post(client, "x" * 401).status_code == 422
    assert _post(client, "...").status_code == 422
    for missing in ("by", "kind", "scope", "text", "source"):
        body = {"by": "a", "kind": "fact", "scope": "general", "text": "t", "source": SOURCE}
        del body[missing]
        assert client.post(f"{BASE}/facts", json=body).status_code == 422, missing
    assert _post(client, source={"id": "1"}).status_code == 422
    assert _count(client) == 0


def test_equal_similar_same_and_addition(client):
    first = _post(client, "Run the tests before each merge").json()
    res = _post(client, "run the TESTS, before each merge!")
    assert (res.status_code, res.json()["id"]) == (200, first["id"])
    assert res.json()["confirmed_at"] > first["confirmed_at"]
    assert _count(client) == 1
    assert [h["action"] for h in _get(client, first["id"])["history"]] == ["create", "renew"]

    for fact_text, kind in (
        ("Run the tests before each deploy", "decision"),
        ("Run the tests before each merge", "lesson"),
    ):
        res = _post(client, fact_text, kind=kind)
        assert res.status_code == 409
        (similar,) = res.json()["detail"]["facts"]
        assert similar["id"] == first["id"] and similar["overlap"] >= 0.5
        assert similar["state"] == "current" and similar["kind"] == "decision"
    assert _count(client) == 1

    res = _post(client, "Run the tests before each deploy", relation="same")
    assert (res.status_code, res.json()["id"]) == (200, first["id"])
    assert _post(client, "Bananas", relation="same").status_code == 422
    res = _post(client, "Run the tests before each deploy", relation="addition")
    assert res.status_code == 201 and _count(client) == 2


def test_similar_list_is_capped(client):
    for n in range(6):
        assert _post(client, f"alpha beta gamma {n}", relation="addition").status_code == 201
    res = _post(client, "alpha beta gamma")
    assert len(res.json()["detail"]["facts"]) == 5


def test_same_on_owner_rule_needs_privilege(client):
    _post(client, kind="owner_rule")
    res = _post(client, RULE + " always", by="agent", relation="same")
    assert res.status_code == 403


def test_parallel_equal_writes(client):
    with ThreadPoolExecutor(2) as pool:
        codes = list(pool.map(lambda _: _post(client).status_code, range(2)))
    assert sorted(codes) == [200, 201]
    assert _count(client) == 1


def test_state_transitions(client):
    fact_id = _post(client, by="agent").json()["id"]
    assert _state(client, fact_id, "accept", by="agent").status_code == 403
    assert _state(client, fact_id, "confirm").status_code == 409
    assert _state(client, fact_id, "doubt").status_code == 409
    assert _state(client, fact_id, "restore").status_code == 409
    assert _state(client, fact_id, "accept").json()["state"] == "current"
    assert _state(client, fact_id, "accept").status_code == 409
    assert _state(client, fact_id, "retire", by="agent").status_code == 403
    before = _get(client, fact_id)["confirmed_at"]
    assert _state(client, fact_id, "confirm").json()["confirmed_at"] > before
    doubted = _state(client, fact_id, "doubt").json()
    assert (doubted["state"], doubted["doubt_reason"]) == ("doubtful", "because")
    assert _state(client, fact_id, "retire").json()["state"] == "retired"
    assert _state(client, fact_id, "retire").status_code == 409
    assert _state(client, fact_id, "restore", by="agent").status_code == 403
    assert _state(client, fact_id, "restore").json()["state"] == "doubtful"
    assert _state(client, fact_id, "confirm").json()["state"] == "current"
    history = _get(client, fact_id)["history"]
    assert [h["action"] for h in history] == [
        "create",
        "accept",
        "confirm",
        "doubt",
        "retire",
        "restore",
        "confirm",
    ]

    candidate = _post(client, "Something else", by="agent").json()["id"]
    assert _state(client, candidate, "retire", by="agent").json()["state"] == "retired"
    assert _state(client, candidate, "restore").json()["state"] == "candidate"
    assert _state(client, "m-nothing", "accept").status_code == 404
    assert client.get(f"{BASE}/facts/m-nothing").status_code == 404
    assert _state(client, fact_id, "doubt", reason=" ").status_code == 422


def test_owner_rule_retire_and_restore_need_quote_and_date(client):
    fact_id = _post(client, kind="owner_rule").json()["id"]
    owner = {"quote": "weg ermee", "date": "2026-12-02"}
    for action in ("retire", "restore"):
        assert _state(client, fact_id, action).status_code == 422
        assert _state(client, fact_id, action, quote="q").status_code == 422
        assert _state(client, fact_id, action, date="2026-12-02").status_code == 422
        assert _state(client, fact_id, action, **owner).status_code == 200
        assert _get(client, fact_id)["history"][-1]["after"]["owner"] == owner


def _fake_tokens():
    # built at runtime so the repo hygiene scan stays green
    return [
        ("github-token", "gh" + "p_" + "a1" * 20),
        ("credential-assignment", "pass" + "word=" + "z9" * 12),
    ]


@pytest.mark.parametrize(("name", "secret"), _fake_tokens())
def test_secret_is_refused_and_never_echoed(client, caplog, name, secret):
    caplog.set_level(logging.DEBUG)
    ok = {"by": "Kim", "kind": "fact", "scope": "general", "text": "t", "source": SOURCE}
    bodies = [
        {**ok, "text": secret},
        {**ok, "text": "x" * 500 + " " + secret},
        {"text": secret},
        {**ok, "why": secret},
        {**ok, "words": secret},
        {**ok, "by": secret},
        {**ok, "tags": [secret]},
        {**ok, "kind": secret},
        {**ok, "source": {"type": "chat", "quote": secret}},
        {**ok, "source": {"type": "chat", "id": secret}},
    ]
    replies = [client.post(f"{BASE}/facts", json=body) for body in bodies]
    replies.append(_state(client, "m-nothing", "doubt", reason=secret))
    replies.append(client.post(f"{BASE}/search", json={"phrasings": [secret]}))
    for res in replies:
        assert (res.status_code, res.json()["detail"]) == (422, f"refused: secret pattern {name}")
        assert secret not in res.text
    assert secret not in caplog.text
    assert _count(client) == 0


def test_validation_errors_do_not_echo_input(client):
    marker = "do-not-echo-" * 40
    res = client.post(f"{BASE}/facts", json={"text": marker})
    assert res.status_code == 422
    assert "do-not-echo" not in res.text
    assert all(set(e) == {"loc", "msg", "type"} for e in res.json()["detail"])
    res = client.post(
        f"{BASE}/facts", content=b"{do-not-echo", headers={"content-type": "application/json"}
    )
    assert res.status_code == 422 and "do-not-echo" not in res.text


def test_statement_timeout_is_503(client, monkeypatch):
    fact_id = _post(client).json()["id"]
    monkeypatch.setattr(memory, "STATEMENT_TIMEOUT_MS", 200)
    with client.app.state.engine.connect() as conn:
        conn.execute(text("LOCK TABLE memory_facts IN ACCESS EXCLUSIVE MODE"))
        for res in (
            client.get(f"{BASE}/facts/{fact_id}"),
            client.post(f"{BASE}/search", json={"phrasings": ["merge"]}),
            _post(client),
        ):
            assert (res.status_code, res.json()) == (503, {"detail": "memory query timed out"})
        conn.rollback()
