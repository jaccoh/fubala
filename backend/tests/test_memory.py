"""The memory store and search, on Postgres."""

import json
import logging
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from mcp.client import Client
from sqlalchemy import func, select, text, update
from sqlmodel import Session, SQLModel

from app import memory, memory_export, memory_pack, memory_repeats
from app.brief import approx_tokens
from app.main import create_app
from app.mcp_tools import build_mcp_server
from app.memory_models import memory_captures, memory_facts
from app.models import (
    Epic,
    EpicProject,
    Project,
    Repo,
    Story,
    StoryEvent,
    StoryExecution,
    StoryKind,
    StoryStatus,
    utcnow,
)
from app.runner import StoryRunner

BASE = "/api/v1/memory"
RULE = "Always merge through a pull request"
SOURCE = {"type": "chat", "quote": "altijd via een PR", "date": "2026-12-01"}


@pytest.fixture
def client(memory_pg, monkeypatch):
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    # the scheduler's sweep would overwrite the live_check a test seeds
    monkeypatch.setattr(StoryRunner, "_live_check_sync", lambda self: None)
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
    tables = {
        "memory_facts",
        "memory_log",
        "memory_texts",
        "memory_captures",
        "memory_uses",
        "memory_runs",
        "memory_contradictions",
    }
    assert not tables & set(SQLModel.metadata.tables)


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


@pytest.mark.parametrize("fact_text", [RULE, RULE + " always"])
@pytest.mark.parametrize(
    ("kind", "relation", "status"),
    [
        ("owner_rule", None, 403),
        ("owner_rule", "same", 403),
        ("owner_rule", "addition", 403),
        ("owner_rule", "replaces", 403),
        ("decision", None, 409),
        ("decision", "same", 403),
        ("decision", "addition", 201),
        ("decision", "replaces", 403),
    ],
)
def test_agent_cannot_refresh_owner_rule(client, fact_text, kind, relation, status):
    rule = _post(client, kind="owner_rule").json()
    if relation == "replaces":
        relation = f"replaces:{rule['id']}"
    res = _post(client, fact_text, by="agent", kind=kind, relation=relation)
    assert res.status_code == status, res.text
    fact = _get(client, rule["id"])
    assert fact["confirmed_at"] == rule["confirmed_at"]
    assert [h["action"] for h in fact["history"]] == ["create"]


def test_owner_rule_confirm_and_repeat_need_privilege(client):
    rule = _post(client, kind="owner_rule").json()
    assert _state(client, rule["id"], "confirm", by="agent").status_code == 403
    assert _get(client, rule["id"])["confirmed_at"] == rule["confirmed_at"]
    res = _post(client, kind="owner_rule")
    assert (res.status_code, res.json()["id"]) == (200, rule["id"])
    assert res.json()["confirmed_at"] > rule["confirmed_at"]


def test_current_fact_survives_the_limit(client):
    current = _post(client, "Lint runs before merge").json()["id"]
    # shorter texts, so a little above the current fact before its factor
    candidates = [_add(client, f"Lint ruff {n}", by="agent") for n in range(3)]

    def ids(limit):
        return [h["id"] for h in _search(client, "lint", "ruff", limit=limit)["hits"]]

    assert ids(1) == [current]
    first, second = ids(2)
    assert first == current and second in candidates
    # the premise: in the same state group the candidate's score beats the current fact
    assert _state(client, second, "accept").status_code == 200
    assert ids(1) == [second]


def test_nul_character_is_refused(client):
    nul = "a\x00b"
    ok = {"by": "Kim", "kind": "fact", "scope": "general", "text": "t", "source": SOURCE}
    bodies = [
        {**ok, "text": nul},
        {**ok, "why": nul},
        {**ok, "by": nul},
        {**ok, "tags": [nul]},
        {**ok, "source": {**SOURCE, "quote": nul}},
    ]
    replies = [client.post(f"{BASE}/facts", json=body) for body in bodies]
    replies.append(_state(client, "m-nothing", "doubt", reason=nul))
    replies.append(client.post(f"{BASE}/search", json={"phrasings": [nul]}))
    for res in replies:
        assert (res.status_code, res.json()) == (422, {"detail": "refused: NUL character"})
    assert _count(client) == 0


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


def _pack(client, **params):
    res = client.get(f"{BASE}/pack", params=params)
    assert res.status_code == 200, res.text
    body = res.json()
    size = approx_tokens(body["pack"])
    assert size == body["tokens"] <= body["budget"]
    assert f"| {size} of {body['budget']} tokens" in body["pack"].splitlines()[0]
    return body["pack"]


def _add(client, fact_text, **fields):
    res = _post(client, fact_text, relation="addition", **fields)
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _line(pack, fact_id):
    (line,) = [x for x in pack.splitlines() if x.startswith(f"- {fact_id} ")]
    return line


def _is_full(pack, fact_id):
    return "(source: " in _line(pack, fact_id)


def test_pack_layout_scopes_and_states(client):
    rule = _add(client, RULE, kind="owner_rule", scope="project", project="alpha")
    general = _add(client, "A general\n## decision")
    other = _add(client, "Beta only", scope="project", project="beta")
    epic = _add(client, "Epic lesson", kind="lesson", scope="epic", epic="ep", by="noor")
    candidate = _add(client, "A candidate", by="agent")
    retired = _add(client, "Retired one")
    _state(client, retired, "retire")
    replaced = _add(client, "Replaced one")
    _post(client, "Its successor", relation=f"replaces:{replaced}")
    pinned = _add(client, "Doubtful pinned", tags=["pinned"])
    _state(client, pinned, "doubt")

    pack = _pack(client, project="alpha")
    assert pack.startswith("# Memory: alpha | ")
    assert pack.index("## Owner rules") < pack.index("## Decisions")
    assert pack.endswith("## Left out\n- nothing")
    assert f'Quote: "{SOURCE["quote"]}"' in _line(pack, rule)
    assert SOURCE["date"] in _line(pack, rule) and "0d ago" in _line(pack, rule)
    assert "A general ## decision" in _line(pack, general)
    assert _line(pack, pinned).endswith("Doubtful: because")
    assert pack.index(general) < pack.index(pinned)
    for missing in (other, epic, candidate, retired, replaced):
        assert missing not in pack
    assert epic in _pack(client, epic="ep")
    assert _pack(client, project="beta", epic="ep").startswith("# Memory: beta / epic | ")


def test_pack_references_and_project_list(client):
    empty = _pack(client)
    assert empty.startswith("# Memory: general | ")
    assert "nothing recorded yet" in empty
    assert "- alpha pa\n- beta pb\n" in empty and "gamma" not in empty
    for value in ("zz-secret-value", "a\x00b"):
        res = client.get(f"{BASE}/pack", params={"project": value})
        assert res.status_code == 422
        assert res.json()["detail"].startswith("project not found, pass one of: ")
        assert "zz-secret" not in res.text and "a\\u0000b" not in res.text
    for param, notice in (("epic", "Unknown epic"), ("story", "Unknown story")):
        for value in ("zz-secret-value", "a\x00b"):
            pack = _pack(client, **{param: value})
            assert notice in pack and "- alpha pa" in pack and value not in pack
    assert "Unknown" not in _pack(client, project=" ", epic="", story=" ")
    with Session(client.app.state.engine) as db:
        for n in range(20):
            db.add(Project(id=f"x{n:02}", name=f"z{n:02}", root="/tmp/x"))
        db.commit()
    assert "and 2 more: list_projects" in _pack(client)


@pytest.mark.parametrize("budget", [1500, 8000])
def test_pack_stays_within_budget(client, budget):
    kinds = [kind for kind, _, _ in memory_pack.SECTIONS]
    ids = {kind: [] for kind in kinds}
    for kind in kinds:
        for n in range(30 if budget == 1500 else 90):
            ids[kind].append(_add(client, f"{kind} {n} " + "word " * 60, kind=kind))
    doubted = ids["lesson"][0]
    _state(client, doubted, "doubt")
    pack = _pack(client, budget=budget)
    for kind in kinds:
        full = sum(i in pack and _is_full(pack, i) for i in ids[kind])
        missing = len(ids[kind]) - full
        assert missing > 0
        assert f"- {kind}: {missing} not in full" in pack
    for fact_id in ids["owner_rule"] + ids["open_point"]:
        _line(pack, fact_id)
    assert 'search_memory(phrasings=["<your words>"], scope="general", kinds=[' in pack


def test_pack_huge_quote_shows_short_form(client):
    quote = {**SOURCE, "quote": "lang " * 3000}
    rule = _add(client, "R" * 80, kind="owner_rule", source=quote)
    pack = _pack(client, budget=1500)
    assert _line(pack, rule) == f"- {rule} " + "R" * 50
    assert "- owner_rule: 1 not in full (short form above), 0 doubtful" in pack
    assert 'kinds=["owner_rule"], sources="facts", limit=1)' in pack


def test_pack_story_and_pin_ranking(client):
    matching = _add(client, "Exports must be streamed", kind="lesson")
    newer = _add(client, "Bananas are yellow", kind="lesson")
    pack = _pack(client)
    assert pack.index(newer) < pack.index(matching)
    with Session(client.app.state.engine) as db:
        story = Story(
            id="s1",
            title="Add an export",
            description="the " + " ".join(f"w{n}" for n in range(400)),
            project_id="pb",
            epic_id="ep",
        )
        db.add(story)
        db.commit()
    pack = _pack(client, story="s1")
    assert pack.startswith("# Memory: beta / epic | ")
    assert pack.index(matching) < pack.index(newer)
    assert _pack(client, story="s1", project="alpha").startswith("# Memory: alpha / epic")
    pinned = _add(client, "Keep it small", kind="lesson", tags=["pinned"])
    pack = _pack(client, story="s1")
    assert pack.index(pinned) < pack.index(matching) < pack.index(newer)


def test_pack_unused_rule_space_moves_to_open_ends(client):
    points = [_add(client, f"point {n} " + "word " * 60, kind="open_point") for n in range(8)]
    pack = _pack(client, budget=1500)
    # the open ends share alone (1500 characters) holds at most 4 of these
    assert sum(_is_full(pack, i) for i in points) > 4


def test_pack_shrinks_facts_then_lessons_then_decisions(client):
    ids = {
        kind: _add(client, f"{kind} " + "word " * 60, kind=kind)
        for kind in ("decision", "lesson", "fact")
    }
    # rules in short form that together overflow their own share
    for n in range(12):
        source = {**SOURCE, "quote": "lang " * 3000}
        _add(client, f"rule {n} " + "x" * 60, kind="owner_rule", source=source)
    seen = []
    for budget in range(1500, 200, -10):
        res = client.get(f"{BASE}/pack", params={"budget": budget})
        if res.status_code == 422:
            break
        shown = tuple(ids[k] in res.json()["pack"] for k in ids)
        if not seen or seen[-1] != shown:
            seen.append(shown)
    assert seen == [
        (True, True, True),
        (True, True, False),
        (True, False, False),
        (False, False, False),
    ]


def test_pack_minimum_budget_and_role_defaults(client):
    for n in range(5):
        _add(client, f"rule {n}", kind="owner_rule")
    res = client.get(f"{BASE}/pack", params={"budget": 1})
    assert res.status_code == 422
    minimum = int(res.json()["detail"].split("minimum ")[1].split()[0])
    assert res.json()["detail"] == f"budget too small: minimum {minimum} tokens"
    _pack(client, budget=minimum)
    assert client.get(f"{BASE}/pack", params={"budget": minimum - 1}).status_code == 422
    assert client.get(f"{BASE}/pack").json()["budget"] == 8000
    for role in ("spec_writer", "coder", "reviewer"):
        assert client.get(f"{BASE}/pack", params={"role": role}).json()["budget"] == 1500


def test_start_pack_over_mcp(client):
    rule = _add(client, RULE, kind="owner_rule")
    out = _tool(client.app, "get_start_pack", {"project": "alpha", "role": "coder"})
    assert out.startswith("# Memory: alpha | ") and "of 1500 tokens" in out
    assert rule in out and out.endswith("## Left out\n- nothing")


def _story_row(db, sid, status=StoryStatus.DONE, days=5, pid="pa", **fields):
    at = utcnow() - timedelta(days=days)
    fields.setdefault("title", f"title {sid}")
    db.add(
        Story(id=sid, project_id=pid, status=status, created_at=at, updated_at=at, **fields)
    )
    db.add(
        StoryEvent(story_id=sid, kind="status", data=json.dumps({"to": status}), created_at=at)
    )


def _board(client):
    """alpha: repo `app` with a known live state, repo `lib` without one; beta has
    the same coordinator."""
    with Session(client.app.state.engine) as db:
        app_repo, lib, other = (Repo(name=n, clone_url=n) for n in ("app", "lib", "other"))
        db.add_all([app_repo, lib, other])
        db.commit()
        alpha = db.get(Project, "pa")
        alpha.primary_repo_id = app_repo.id
        alpha.extra_repo_ids = json.dumps([lib.id])
        alpha.live_check = json.dumps({"repos": {"app": {"status": "ok"}}})
        beta = db.get(Project, "pb")
        beta.coordinator, beta.primary_repo_id = "Kim", other.id
        _story_row(db, "late-new", days=3, landed_sha="a" * 40)
        _story_row(db, "late-old", days=9, landed_sha="b" * 40)
        _story_row(db, "no-sha", days=4)
        task = {"kind": StoryKind.TASK, "assignee": "Kim"}
        _story_row(db, "task-old", StoryStatus.BACKLOG, days=8, **task)
        _story_row(db, "fail-mid", StoryStatus.FAILED, days=6, fail_kind="deliberate")
        _story_row(db, "beta-late", pid="pb", landed_sha="c" * 40)
        _story_row(db, "beta-task", StoryStatus.BACKLOG, pid="pb", **task)
        _story_row(db, "beta-fail", StoryStatus.FAILED, pid="pb", fail_kind="deliberate")
        db.commit()


def _aged(client, fact_id, days):
    with client.app.state.engine.begin() as conn:
        conn.execute(
            memory_facts.update()
            .where(memory_facts.c.id == fact_id)
            .values(created_at=utcnow() - timedelta(days=days))
        )


def _open_ends(pack):
    if "## Open ends\n" not in pack:
        return []
    return pack.split("## Open ends\n")[1].split("\n\n")[0].splitlines()


def test_pack_open_ends_four_groups_and_my_work(client):
    _board(client)
    newer = _add(client, "Newer point", kind="open_point", tags=["pinned"])
    older = _add(client, "Older point", kind="open_point")
    decided = _add(client, "Move exports to a queue", tags=["needs-action"])
    _aged(client, older, 7)
    _aged(client, decided, 2)

    lines = _open_ends(_pack(client, project="alpha"))
    # lib has no stories, so it sorts by the project's creation date: just now
    assert lines[:6] == [
        "- Not live: late-old title late-old (open 9d)",
        "- Live state unknown: alpha/app: no landed commit recorded, 1 landed stories (open 9d)",
        "- Not live: late-new title late-new (open 3d)",
        "- Live state unknown: alpha/lib: live state not checked yet, 0 landed stories",
        "- Only you can do: task-old title task-old (open 8d)",
        "- Failed, needs a decision: fail-mid title fail-mid (open 6d)",
    ]
    assert lines[6] == (
        f"- Decided, not carried out: {decided} Move exports to a queue (no story yet, open 2d)"
    )
    assert lines[7].startswith(f"- {older} Older point") and lines[7].endswith("(open 7d)")
    assert lines[8].startswith(f"- {newer} Newer point") and lines[8].endswith("(open 0d)")
    assert len(lines) == 9

    res = client.get("/api/v1/my_work", params={"as": "Kim"})
    items = [i for i in res.json()["items"] if i["project_id"] == "pa"]
    expected = set()
    for item in items:
        if item["kind"] == "not_live":
            expected |= {("Not live", s["id"]) for s in item["stories"]}
            if item["unknown"] or item["unknown_count"]:
                expected.add(("Live state unknown", f"{item['title']}:"))
        elif item["kind"] == "coordinator_task":
            expected.add(("Only you can do", item["story_id"]))
        elif item["kind"] == "deliberate_fail":
            expected.add(("Failed, needs a decision", item["story_id"]))
    shown = set()
    for line in lines[:6]:
        label, rest = line[2:].split(": ", 1)
        shown.add((label, rest.split()[0]))
    assert shown == expected
    assert "beta" not in "\n".join(lines)
    assert not any("Not live" in line and "lib" in line for line in lines)


def test_pack_decisions_not_carried_out(client):
    with Session(client.app.state.engine) as db:
        _story_row(db, "done0000aaaa")
        external = StoryExecution.EXTERNAL  # the scheduler never picks it up
        _story_row(db, "open0000bbbb", StoryStatus.QUEUED, execution=external)
        db.commit()
    tags = ["needs-action"]
    done = _add(client, "Done", carried_by="done0000", tags=tags)
    unfinished = _add(client, "Unfinished", carried_by="done0000aaaa, open0000")
    unknown = _add(client, "Unknown", carried_by="nothing-here")
    short_prefix = _add(client, "Short prefix", carried_by="done000")
    tagged = _add(client, "Tagged", tags=tags)
    untagged = _add(client, "Untagged")
    doubtful = _add(client, "Doubtful", tags=tags)
    _state(client, doubtful, "doubt")

    # forced pickup pass: always red here if open0000 is not external
    client.portal.call(client.app.state.story_runner._tick, 1)
    pack = _pack(client, project="alpha")
    lines = "\n".join(_open_ends(pack))
    for listed, reason in (
        (unfinished, "open0000 queued"),
        (unknown, "nothing-here unknown story"),
        (short_prefix, "done000 unknown story"),
        (tagged, "no story yet"),
    ):
        assert f"{listed} " in lines
        assert f"({reason}, open 0d)" in lines
        _line(pack, listed)  # the decision stays in Decisions
    for absent in (done, untagged, doubtful):
        assert absent not in lines


def test_pack_open_ends_without_coordinator_or_project(client):
    _board(client)
    decided = _add(client, "Decided", tags=["needs-action"])
    point = _add(client, "A point", kind="open_point")
    with Session(client.app.state.engine) as db:
        db.get(Project, "pa").coordinator = "  "
        db.commit()
    lines = _open_ends(_pack(client, project="alpha"))
    assert lines[0] == memory_pack.NO_COORDINATOR
    assert len(lines) == 3 and decided in lines[1] and point in lines[2]
    lines = _open_ends(_pack(client))
    assert len(lines) == 2 and decided in lines[0] and point in lines[1]


@pytest.mark.parametrize("role", ["spec_writer", "coder", "reviewer"])
def test_pack_other_roles_have_no_open_ends(client, role):
    _board(client)
    _add(client, "Decided", tags=["needs-action"])
    point = _add(client, "A point", kind="open_point")
    pack = _pack(client, project="alpha", role=role)
    assert "Open ends" not in pack and "open_point" not in pack and point not in pack


def test_pack_open_ends_over_budget_keeps_every_id(client):
    _board(client)
    with Session(client.app.state.engine) as db:
        for n in range(30):
            _story_row(db, f"more-{n:02}", landed_sha="d" * 40, title="word " * 40)
        db.commit()
    point = _add(client, "A point " + "word " * 60, kind="open_point")
    pack = _pack(client, project="alpha", budget=1500)
    lines = _open_ends(pack)
    ids = ["late-new", "late-old", "task-old", "fail-mid", point]
    for ident in ids + [f"more-{n:02}" for n in range(30)]:
        assert ident in "\n".join(lines)
    # 34 not live, 2 unknown, 1 task, 1 fail; full lines end in an age
    board = [x for x in lines if point not in x]
    full = sum(x.endswith("d)") for x in board)
    full += sum(x.endswith("0 landed stories") and "not checked" in x for x in board)
    assert 0 < len(board) - full
    assert f"decisions not carried out: {len(board) - full} not in full" in pack


def _export(client, **params):
    res = client.get(f"{BASE}/export", params={"project": "alpha", **params})
    assert res.status_code == 200, res.text
    return res.text


def _copy_time(markdown):
    return markdown.split()[2].removesuffix(".")


def _changes(client, since, **params):
    res = client.get(f"{BASE}/changes", params={"since": since, **params})
    assert res.status_code == 200, res.text
    return res.json()


def _by_id(body):
    return {c["id"]: c for c in body["changes"]}


def test_export_layout_and_scopes(client):
    fact = _add(client, "A general\n## fact", kind="fact")
    rule = _add(client, RULE, kind="owner_rule", scope="project", project="alpha")
    epic = _add(client, "Epic lesson", kind="lesson", scope="epic", epic="ep", by="noor")
    other = _add(client, "Beta only", scope="project", project="beta")
    candidate = _add(client, "A candidate", by="agent")
    retired = _add(client, "Retired one")
    _state(client, retired, "retire")
    replaced = _add(client, "Replaced one")
    successor = _post(client, "Its successor", relation=f"replaces:{replaced}").json()["id"]
    doubted = _add(client, "Shaky", kind="open_point")
    _state(client, doubted, "doubt")

    res = client.get(f"{BASE}/export", params={"project": " alpha ", "epic": "ep"})
    assert res.headers["content-type"] == "text/markdown; charset=utf-8"
    assert res.headers["cache-control"] == "no-store"
    markdown = res.text
    copied = _copy_time(markdown)
    lines = markdown.splitlines()
    assert lines[0] == (
        f"Copy of {copied}. It gets old. Ask memory_changes(since={copied}) for what changed."
    )
    assert copied.endswith("Z") and len(copied) == len("2026-12-28T14:00:00.000000Z")
    assert f'memory_changes(since={copied}, project="pa", epic="ep")' in lines[1]
    digits = copied[:19].replace("-", "").replace(":", "")
    assert res.headers["content-disposition"] == f'attachment; filename="memory-pa-{digits}Z.md"'
    pack, facts = markdown.split("\n# All facts\n")
    assert "# Memory: alpha / epic | " in pack
    headings = [x for x in facts.splitlines() if x.startswith("## ")]
    assert headings == ["## Owner rules", "## Open ends", "## Decisions", "## Lessons", "## Facts"]
    for fact_id, state in ((fact, "current"), (rule, "current"), (doubted, "doubtful")):
        line = _line(facts, fact_id)
        assert f"[{state}]" in line and "source: chat, 2026-12-01" in line
        assert f"confirmed {copied[:10]}" in line
    assert "A general ## fact" in _line(facts, fact)
    assert f'quote: "{SOURCE["quote"]}"' in _line(facts, rule)
    assert _line(facts, doubted).endswith("doubtful: because")
    assert _line(facts, epic) and _line(facts, successor)
    for missing in (other, candidate, retired, replaced):
        assert missing not in markdown


def test_export_pack_has_the_open_ends(client):
    _board(client)
    assert _open_ends(_export(client)) == _open_ends(_pack(client, project="alpha"))
    assert "Not live: late-old" in _export(client)


def test_export_without_room_for_the_pack(client, monkeypatch):
    fact_id = _add(client, RULE, kind="owner_rule")
    monkeypatch.setitem(memory_pack.DEFAULT_BUDGETS, "coordinator", 1)
    markdown = _export(client)
    assert "budget too small: minimum " in markdown
    assert _line(markdown, fact_id)


def _epic(client, eid, *projects, **fields):
    with Session(client.app.state.engine) as db:
        db.add(Epic(id=eid, **{"title": f"title {eid}", **fields}))
        db.add_all(EpicProject(epic_id=eid, project_id=p) for p in projects or ("pa",))
        db.commit()


def _in_epic(client, eid, fact_text, **fields):
    return _add(client, fact_text, scope="epic", epic=eid, **fields)


def _section(pack, heading):
    if f"## {heading}\n" not in pack:
        return []
    return pack.split(f"## {heading}\n")[1].split("\n\n")[0].splitlines()


def _timeless(pack):
    return pack.split("\n", 1)[1]


def test_pack_takes_the_facts_of_the_projects_epics(client):
    _epic(client, "epic-one-long-id", title="A\n## very long title of the first epic")
    _epic(client, "epic-two", "pa", "pb")
    lesson = _in_epic(client, "epic-one-long-id", "A lesson", kind="lesson")
    rule = _in_epic(client, "epic-two", RULE, kind="owner_rule")

    pack = _pack(client, project="alpha")
    assert "nothing recorded yet" not in pack
    assert _line(pack, lesson).startswith(
        f"- {lesson} [epic epic-one A ## very long title of the fi] A lesson (source: "
    )
    assert _line(pack, rule).startswith(f"- {rule} [epic epic-two title epic-two] {RULE}")
    assert f'Quote: "{SOURCE["quote"]}"' in _line(pack, rule)
    assert pack.endswith("## Left out\n- nothing")
    assert rule in _pack(client, project="beta")
    assert lesson not in _pack(client, project="beta")
    assert rule not in _pack(client)


@pytest.mark.parametrize("named", [None, "mine"])
def test_other_roles_and_prompts_ignore_other_epics(client, named):
    _epic(client, "mine")
    _epic(client, "other")
    _add(client, "General lesson about exports", kind="lesson")
    _in_epic(client, "mine", "Named lesson about exports", kind="lesson")
    params = {"project": "alpha", **({"epic": named} if named else {})}

    def read():
        with client.app.state.engine.connect() as conn:
            block = memory_pack.prompt_block(
                conn,
                role="coder",
                project_id="pa",
                epic_id=named,
                story_text="exports",
                cited=set(),
            )
        packs = [
            _timeless(_pack(client, role=role, **params))
            for role in ("spec_writer", "coder", "reviewer")
        ]
        return block, packs

    before = read()
    for kind, _, _ in memory_pack.SECTIONS:
        _in_epic(client, "other", f"Other {kind} about exports", kind=kind, tags=["pinned"])
    assert read() == before


def test_pack_other_epics_over_budget(client):
    _epic(client, "epic-act", state="active")
    _epic(client, "epic-old", state="planned")
    active = [_in_epic(client, "epic-act", f"a {n:02} " + "word " * 60) for n in range(20)]
    idle = [_in_epic(client, "epic-old", f"i {n:02} " + "word " * 60) for n in range(20)]

    pack = _pack(client, project="alpha", budget=1500)
    shown = [i for i in active + idle if i in pack]
    assert 0 < len(shown) < len(active) and set(shown) <= set(active)
    left = pack.split("## Left out\n")[1].splitlines()
    assert left == [
        f"- epic {eid} title {eid}: {count} not in full: "
        f'search_memory(phrasings=["<your words>"], epic="{eid}", kinds=["decision"], '
        f'sources="facts", limit={count})'
        for eid, count in (("epic-act", 20 - len(shown)), ("epic-old", 20))
    ]


def test_pack_orders_other_epics_by_their_newest_fact(client):
    _epic(client, "ea", status="done")
    _epic(client, "eb", state="planned")
    first = _in_epic(client, "ea", "First", kind="lesson")
    second = _in_epic(client, "eb", "Second", kind="lesson")
    _aged(client, first, 1)
    _aged(client, second, 2)
    pack = _pack(client, project="alpha")
    assert pack.index(first) < pack.index(second)
    _aged(client, first, 3)
    pack = _pack(client, project="alpha")
    assert pack.index(second) < pack.index(first)


def test_pack_many_epics_keep_the_minimum_small(client):
    for n in range(60):
        eid = f"e{n:02}"
        _epic(client, eid)
        _in_epic(client, eid, f"rule {n} " + "word " * 20, kind="owner_rule")
        _in_epic(client, eid, f"point {n} " + "word " * 20, kind="open_point")
    pack = _pack(client, project="alpha", budget=2000)
    assert ' more epics: export_memory(project="pa")' in pack.splitlines()[-1]
    res = client.get(f"{BASE}/pack", params={"project": "alpha", "budget": 1})
    minimum = int(res.json()["detail"].split("minimum ")[1].split()[0])
    assert minimum < 100
    pack = _pack(client, project="alpha", budget=minimum)
    assert pack.endswith('- 120 facts of 60 more epics: export_memory(project="pa")')


def test_pack_named_epic_first_and_base_before_other_epics(client):
    _epic(client, "mine")
    _epic(client, "other", state="active")
    ids = {}
    for kind, _, _ in memory_pack.SECTIONS:
        ids[kind] = [
            _add(client, f"general {kind}", kind=kind),
            _add(client, f"project {kind}", kind=kind, scope="project", project="alpha"),
            _in_epic(client, "mine", f"named {kind}", kind=kind),
            _in_epic(client, "other", f"other {kind}", kind=kind),
        ]
        _aged(client, ids[kind][0], 9)

    pack = _pack(client, project="alpha", epic="mine")
    for kind, heading, _ in memory_pack.SECTIONS:
        general, project, named, other = ids[kind]
        lines = _section(pack, heading)
        assert [x.split()[1] for x in lines][0] == named
        assert lines[-1].startswith(f"- {other} [epic other title other] ")
        assert {x.split()[1] for x in lines[1:-1]} == {general, project}


def test_pack_full_base_leaves_no_room_for_other_epics(client):
    _epic(client, "other")
    for kind, _, _ in memory_pack.SECTIONS:
        for n in range(20):
            _add(client, f"{kind} {n} " + "word " * 60, kind=kind)
    others = [
        _in_epic(client, "other", f"other {kind} " + "word " * 75, kind=kind)
        for kind, _, _ in memory_pack.SECTIONS
    ]
    pack = _pack(client, project="alpha", budget=1500)
    assert not any(i in pack for i in others)
    assert "- epic other title other: 5 not in full: " in pack


def test_pack_open_ends_of_other_epics(client):
    _epic(client, "other")
    decided = _in_epic(client, "other", "Move exports to a queue", tags=["needs-action"])
    point = _in_epic(client, "other", "A point", kind="open_point")
    lines = _open_ends(_pack(client, project="alpha"))
    assert lines[0] == (
        f"- Decided, not carried out: {decided} [epic other title other] "
        "Move exports to a queue (no story yet, open 0d)"
    )
    assert lines[1].startswith(f"- {point} [epic other title other] A point (source: ")
    assert lines[1].endswith("(open 0d)") and len(lines) == 2


def test_changes_and_export_take_the_projects_epics(client, monkeypatch):
    _epic(client, "mine")
    _epic(client, "theirs", "pb")
    since = _changes(client, "2026-01-01")["time"]
    lesson = _in_epic(client, "mine", "Accepted lesson", kind="lesson", by="agent")
    _state(client, lesson, "accept")
    general = _add(client, "General")
    hidden = _in_epic(client, "theirs", "Not ours", kind="lesson")

    assert set(_by_id(_changes(client, since, project="alpha"))) == {lesson, general}
    markdown = _export(client)
    assert "(pa) and its epics." in markdown
    facts = markdown.split("\n# All facts\n")[1]
    assert "[current] epic mine title mine: Accepted lesson" in _line(facts, lesson)
    assert hidden not in markdown and hidden not in _pack(client, project="alpha")

    monkeypatch.setattr(memory_export, "FACTS_CHARS", 1)
    seen, offset = [], 0
    while offset is not None:
        part = _export(client, offset=offset).split("\n# All facts\n")[1]
        seen += [x.split()[1] for x in part.splitlines() if x.startswith("- m-")]
        offset = len(seen) if "\nCut: " in part else None
    assert sorted(seen) == sorted([lesson, general])


def test_export_and_changes_refusals(client):
    for params, detail in (
        ({"project": " "}, "Unknown or ambiguous project"),
        ({"project": "alpha", "epic": "zz-secret-value"}, "Unknown epic"),
        ({"project": "alpha", "epic": "a\x00b"}, "Unknown epic"),
    ):
        for path in ("export", "changes"):
            if path == "changes" and not params["project"].strip():
                continue
            res = client.get(f"{BASE}/{path}", params={"since": "2026-01-01", **params})
            assert (res.status_code, res.json()) == (422, {"detail": detail})
    for path in ("export", "changes"):
        params = {"since": "2026-01-01", "project": "zz-secret-value"}
        res = client.get(f"{BASE}/{path}", params=params)
        assert res.status_code == 422 and "zz-secret-value" not in res.text
        assert res.json()["detail"].startswith("project not found, pass one of: ")
        assert "alpha (pa)" in res.json()["detail"]
    expected = "since must be an ISO 8601 time, for example 2026-12-28T14:00:00Z"
    for since in ("zz-secret-value", "", "0001-01-01T00:00:00+01:00"):
        res = client.get(f"{BASE}/changes", params={"since": since})
        assert (res.status_code, res.json()) == (422, {"detail": expected})
    assert client.get(f"{BASE}/changes").status_code == 422
    assert client.get(f"{BASE}/export").status_code == 422


def test_changes_after_a_replacement_and_a_retirement(client):
    old = _add(client, "Port is 5173", scope="project", project="alpha")
    gone = _add(client, "Node B runs the shop")
    _add(client, "Unchanged")
    copied = _copy_time(_export(client))
    new = _post(
        client,
        "Port is 8000",
        scope="project",
        project="alpha",
        why="vite was dropped",
        relation=f"replaces:{old}",
    ).json()["id"]
    _state(client, gone, "retire", reason="the node is gone")
    for params in ({}, {"project": "alpha"}):
        body = _changes(client, copied, **params)
        entries = _by_id(body)
        assert len(body["changes"]) == 2 and set(entries) == {old, gone}
        assert [c["id"] for c in body["changes"]] == [gone, old]
        assert (entries[old]["change"], entries[old]["new_id"]) == ("replaced", new)
        assert entries[old]["reason"] == "vite was dropped"
        assert entries[old]["new_text"] == "Port is 8000"
        assert (entries[gone]["change"], entries[gone]["reason"]) == (
            "retired",
            "the node is gone",
        )
        assert (body["left"], body["next_offset"]) == (0, None)
    assert set(_by_id(_changes(client, copied, project="beta"))) == {gone}
    later = _changes(client, body["time"])
    assert (later["changes"], later["answer"]) == ([], "nothing changed")


def test_change_labels(client):
    accepted = _add(client, "To accept", by="agent")
    doubted = _add(client, "To doubt")
    confirmed = _add(client, "To confirm")
    restored = _add(client, "To restore")
    both = _add(client, "Doubted then retired")
    renewed = _add(client, "Only renewed")
    candidate = _add(client, "Stays a candidate", by="agent")
    _state(client, confirmed, "doubt")
    _state(client, restored, "retire")
    since = _changes(client, "2026-01-01")["time"]
    _state(client, accepted, "accept")
    _state(client, doubted, "doubt")
    _state(client, confirmed, "confirm")
    _state(client, restored, "restore")
    _state(client, both, "doubt")
    _state(client, both, "retire")
    _state(client, renewed, "confirm")
    assert _post(client, "Only renewed").status_code == 200
    _state(client, candidate, "retire")
    body = _changes(client, since)
    assert len(body["changes"]) == 5
    assert {c["id"]: c["change"] for c in body["changes"]} == {
        accepted: "new",
        doubted: "doubtful",
        confirmed: "confirmed",
        restored: "restored",
        both: "retired",
    }
    assert {(c["by"], c["reason"]) for c in body["changes"]} == {("Kim", "because")}
    created = _add(client, "Brand new")
    entry = _by_id(_changes(client, since))[created]
    assert (entry["change"], entry["reason"]) == ("new", "source: chat, 2026-12-01")


def test_caps_and_offsets(client, monkeypatch):
    since = "2026-01-01T00:00:00Z"
    ids = {_add(client, f"fact {n}", why="w" * 900) for n in range(5)}
    monkeypatch.setattr(memory_export, "CHANGES_CAP", 2)
    monkeypatch.setattr(memory_export, "LINE_CHARS", 200)
    monkeypatch.setattr(memory_export, "FACTS_CHARS", 700)

    seen, offset = [], 0
    while offset is not None:
        body = _changes(client, since, offset=offset)
        assert bool(body["time"]) == (offset == 0)
        for c in body["changes"]:
            assert len(c["reason"]) == 500
            assert c["reason"].endswith(f"(cut: get_fact {c['id']})")
        seen += [c["id"] for c in body["changes"]]
        assert body["left"] == 5 - len(seen)
        offset = body["next_offset"]
    assert sorted(seen) == sorted(ids)

    seen, offset = [], 0
    while offset is not None:
        markdown = _export(client, offset=offset)
        assert ("# Memory: " in markdown) == (offset == 0)
        part = markdown[markdown.index("# All facts") :].rstrip("\n")
        assert len(part) <= 700
        lines = [x for x in part.splitlines() if x.startswith("- m-")]
        for line in lines:
            assert len(line) == 200 and line.endswith(f"(cut: get_fact {line.split()[1]})")
        seen += [line.split()[1] for line in lines]
        offset = None
        if part.splitlines()[-1].startswith("Cut: "):
            offset = len(seen)
            assert f"Cut: {5 - offset} facts left." in part
            assert f'export_memory(project="pa", offset={offset}); keep the time' in part
    assert len(seen) == 5 and set(seen) == ids

    out = _tool(client.app, "memory_changes", {"since": since, "project": "alpha"})
    assert "cut: 3 left. Next: memory_changes(" in out
    assert f'since="{since}", project="alpha", offset=2)' in out


def test_write_in_flight_is_not_lost(client):
    engine = client.app.state.engine
    doc = {"text": "In flight", "words": "", "why": "", "source": SOURCE, "trust": None}
    with ThreadPoolExecutor(1) as pool:
        with memory.transaction(engine) as conn:
            _, fact = memory.remember(
                conn,
                role="agent",
                by="Kim",
                kind="fact",
                scope="general",
                project_id=None,
                epic_id=None,
                doc={**doc, "valid_from": None},
                relation=None,
            )
            download = pool.submit(_export, client)
            time.sleep(0.3)
            assert not download.done()
        markdown = download.result()
    later = _changes(client, _copy_time(markdown))
    assert fact["id"] in markdown or fact["id"] in _by_id(later)


def test_download_and_changes_over_mcp(client):
    fact_id = _add(client, RULE)
    markdown = _tool(client.app, "export_memory", {"project": "alpha"})
    assert markdown.startswith("Copy of ") and fact_id in markdown
    raw = _tool(client.app, "export_memory", {"project": "alpha", "raw": True})
    assert json.loads(raw)["markdown"].startswith("Copy of ")
    since = _copy_time(markdown)
    assert "nothing changed\nnext since: " in _tool(client.app, "memory_changes", {"since": since})
    _state(client, fact_id, "retire")
    out = _tool(client.app, "memory_changes", {"since": since})
    assert f"retired {fact_id} [retired]" in out and "by Kim" in out and "next since: " in out
    assert "422" in _tool(client.app, "export_memory", {"project": "nope"})


# ---- landings ---------------------------------------------------------------


def _landing(client, fact_text, story_id="s1", day=1, state="current", pid="pa") -> str:
    """A fact the capture ledger calls a landing, as the sweep stores it."""
    at = (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day)).isoformat()
    doc = {
        "text": fact_text,
        "words": "",
        "why": "landed",
        "source": {"type": "story", "id": story_id, "by": "fubala", "at": at},
        "valid_from": at[:10],
    }
    fact = {"kind": "fact", "scope": "project", "project_id": pid, "epic_id": None, "doc": doc}
    key = f"story_event:{secrets.token_hex(8)}"
    with memory.transaction(client.app.state.engine) as conn:
        assert memory.capture(conn, key, "landed", fact=fact, role="system")
        fact_id = conn.scalar(
            select(memory_captures.c.fact_id).where(memory_captures.c.event_key == key)
        )
        if state != "current":
            conn.execute(
                update(memory_facts).where(memory_facts.c.id == fact_id).values(state=state)
            )
    return fact_id


@pytest.mark.parametrize("budget", [1500, 8000])
def test_landings_push_nothing_out_of_the_pack(client, budget):
    for n in range(6):
        for kind in ("owner_rule", "open_point", "decision", "lesson", "fact"):
            _add(client, f"{kind} number {n} " + "word " * 20, kind=kind, project="pa",
                 scope="project")

    def lines(pack):
        return [x for x in pack.splitlines() if x.startswith("- m-")]

    without = lines(_pack(client, project="pa", budget=budget))
    ids = [_landing(client, f"Landed: story {n}", day=n % 300) for n in range(200)]
    ids += [_landing(client, f"Landed: late {n}", day=300 + n) for n in range(300)]
    pack = _pack(client, project="pa", budget=budget)
    shown = [x.split()[1] for x in lines(pack) if x.split()[1] in ids]
    assert [x for x in lines(pack) if x.split()[1] not in ids] == without
    assert shown == ids[::-1][: len(shown)]
    if budget == 8000:
        assert shown and f"- landings: {500 - len(shown)} not shown" in pack


def test_only_landings_are_not_nothing_and_raise_no_minimum(client):
    def minimum():
        res = client.get(f"{BASE}/pack", params={"project": "pa", "budget": 1})
        return int(re.search(r"minimum (\d+) tokens", res.text)[1])

    before = minimum()
    fact_id = _landing(client, "Landed: Order export")
    assert minimum() <= before
    pack = _pack(client, project="pa")
    assert _line(pack, fact_id) and "nothing recorded yet" not in pack


def test_prompt_block_holds_a_landing_only_when_cited(client):
    _add(client, "Order export streams the rows", project="pa", scope="project")

    def block(cited=()):
        with memory.transaction(client.app.state.engine) as conn:
            return memory_pack.prompt_block(
                conn,
                role="coder",
                project_id="pa",
                epic_id=None,
                story_text="order export rows",
                cited=set(cited),
            )

    before = block()
    fact_id = _landing(client, "Landed: Order export rows")
    assert block() == before
    assert fact_id in block([fact_id])[1]


PROJECT_ROUTES = [
    "/facts",
    "/search",
    "/migrate-brief",
    "/owner-rules",
    "/owner-rules/accept",
    "/pack",
    "/export",
    "/changes",
]


def _with_project(client, route, value):
    if route == "/facts":
        return _post(client, scope="project", project=value)
    bodies = {
        "/search": {"phrasings": ["merge"]},
        "/migrate-brief": {"by": "Kim", "mode": "preview"},
        "/owner-rules/accept": {"by": "Kim", "list_id": "x", "quote": "q", "date": "2026-12-01"},
    }
    if route in bodies:
        return client.post(f"{BASE}{route}", json={**bodies[route], "project": value})
    params = {"project": value}
    if route == "/changes":
        params["since"] = "2026-01-01"
    return client.get(f"{BASE}{route}", params=params)


@pytest.mark.parametrize("route", PROJECT_ROUTES)
def test_unknown_project_is_never_echoed(client, route):
    res = _with_project(client, route, " zz-secret-value ")
    assert res.status_code == 422, res.text
    assert "zz-secret-value" not in res.text
    assert res.json()["detail"].startswith("project not found, pass one of: ")
    assert "alpha (pa)" in res.json()["detail"]


@pytest.mark.parametrize("route", PROJECT_ROUTES)
def test_ambiguous_project_lists_only_the_matches(client, route):
    with Session(client.app.state.engine) as db:
        db.add(Project(id="t1", name="Twin", root="/tmp/t1"))
        db.add(Project(id="t2", name="twin", root="/tmp/t2"))
        db.commit()
    res = _with_project(client, route, "TWIN")
    assert res.status_code == 422, res.text
    detail = res.json()["detail"]
    assert detail.startswith("project name is ambiguous, one of: ")
    assert "Twin (t1)" in detail and "twin (t2)" in detail
    assert "TWIN" not in res.text and "alpha" not in res.text


def test_project_id_prefix_and_name_resolve_alike(client):
    pid = "0123456789abcdef"
    with Session(client.app.state.engine) as db:
        db.add(Project(id=pid, name="Delta", root="/tmp/d", coordinator="Kim"))
        db.commit()
    for n, value in enumerate((pid, pid[:8], "Delta", "dELTA")):
        res = _post(client, f"Delta rule {n}", scope="project", project=value, relation="addition")
        assert res.status_code == 201, res.text
        assert res.json()["project_id"] == pid
        assert _pack(client, project=value).startswith("# Memory: Delta | ")


def test_unknown_epic_is_never_echoed_and_blank_search_project_refused(client):
    res = _post(client, scope="epic", epic="zz-secret-value")
    assert (res.status_code, res.json()) == (422, {"detail": "Unknown epic"})
    res = client.post(f"{BASE}/search", json={"phrasings": ["merge"], "project": " "})
    assert (res.status_code, res.json()) == (422, {"detail": "Unknown or ambiguous project"})


def test_pack_story_with_unresolved_project_is_a_notice(client):
    with Session(client.app.state.engine) as db:
        _story_row(db, "lost", pid="zz-gone-project")
        db.commit()
    pack = _pack(client, story="lost")
    assert "Unknown or ambiguous project" in pack and "zz-gone-project" not in pack


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [({"a", "b"}, {"b", "c"}, 1 / 3), ({"a", "b"}, {"a", "b"}, 1.0), ({"a"}, {"b"}, 0.0)],
)
def test_word_overlap(a, b, expected):
    assert memory.word_overlap(a, b) == expected


def test_source_label():
    label = memory.source_label
    assert label({"type": "story"}) == "story"
    assert label({"type": "story", "id": "c-1"}) == "story c-1"
    dated = {"type": "story", "id": "c-1", "date": "2026-12-01"}
    assert label(dated) == "story c-1, 2026-12-01"
    assert label(dated, dated=False) == "story c-1"
    spaced = {**dated, "id": "c-1 "}
    assert label(spaced, clean=str) == "story c-1 , 2026-12-01"
    assert label(spaced, clean=memory_pack.flat) == "story c-1, 2026-12-01"


def test_repeat_overlap_of_empty_texts_is_no_match():
    assert memory_repeats._overlap([set()], [set()]) is False


PHRASINGS_LINE = "- search with up to 6 phrasings: everyday Dutch, technical English, likely titles"


def test_pack_left_out_advises_phrasings_once_and_counts_it(client):
    for n in range(12):
        _add(client, f"general {n} " + "word " * 50)
        _add(client, f"alpha {n} " + "word " * 50, scope="project", project="alpha")
    left = _pack(client, project="alpha", budget=1500).split("## Left out\n")[1].splitlines()
    calls = [i for i, line in enumerate(left) if "search_memory(" in line]
    assert len(calls) == 2
    assert left.count(PHRASINGS_LINE) == 1 and left.index(PHRASINGS_LINE) == calls[-1] + 1

    res = client.get(f"{BASE}/pack", params={"project": "alpha", "budget": 1})
    minimum = int(res.json()["detail"].split("minimum ")[1].split()[0])
    assert PHRASINGS_LINE in _pack(client, project="alpha", budget=minimum)
    res = client.get(f"{BASE}/pack", params={"project": "alpha", "budget": minimum - 1})
    assert res.status_code == 422


def test_pack_without_search_calls_has_no_phrasings_line(client):
    assert _pack(client, project="alpha").endswith("## Left out\n- nothing")
    _board(client)
    with Session(client.app.state.engine) as db:
        for n in range(60):
            task = {"kind": StoryKind.TASK, "assignee": "Kim", "title": "word " * 30}
            _story_row(db, f"task-{n:02}", StoryStatus.BACKLOG, **task)
        db.commit()
    left = _pack(client, project="alpha", budget=1500).split("## Left out\n")[1]
    assert "my_work" in left
    assert "search_memory" not in left and PHRASINGS_LINE not in left
