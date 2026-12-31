"""Epic scope: API and MCP round trip, EpicEvent actor_role, prompt blocks."""

import json

from fastapi.testclient import TestClient
from headless_helpers import (
    _headless_client,
    _init_repo,
    cli_prompts,
    wait_for_status,
)
from sqlmodel import Session, SQLModel, create_engine, select
from test_headless import _seed_provider
from test_mcp_http import app_client, call, call_raw  # noqa: F401
from test_scope_prompt import _Gw

from app import brief
from app.db import init_db
from app.main import create_app
from app.models import Epic, EpicEvent
from app.settings_store import set_api_token

SCOPE = {
    "goal": "G-ALPHA",
    "in_scope": "IN-BETA",
    "out_of_scope": "OUT-GAMMA",
    "done_criterion": "DONE-DELTA",
}


def _events(engine, epic_id):
    with Session(engine) as db:
        rows = db.exec(select(EpicEvent).where(EpicEvent.epic_id == epic_id)).all()
    return [(r.kind, json.loads(r.data)) for r in rows]


def _project(c, tmp_path, headers=None) -> str:
    r = c.post("/api/v1/projects", json={"name": "p", "root": str(tmp_path)}, headers=headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def test_api_round_trip(app_client, tmp_path):  # noqa: F811
    c = app_client
    _project(c, tmp_path)
    epic = c.post("/api/v1/epics", json={"title": "e", **SCOPE}).json()
    assert {k: epic[k] for k in SCOPE} == SCOPE
    patched = c.patch(f"/api/v1/epics/{epic['id']}", json={"goal": "NEW"}).json()
    assert patched["goal"] == "NEW" and patched["in_scope"] == "IN-BETA"
    listed = next(e for e in c.get("/api/v1/epics").json() if e["id"] == epic["id"])
    assert listed["goal"] == "NEW" and listed["done_criterion"] == "DONE-DELTA"
    plain = c.post("/api/v1/epics", json={"title": "p"}).json()
    assert all(plain[k] == "" for k in SCOPE)


def test_mcp_round_trip(app_client, tmp_path):  # noqa: F811
    c = app_client
    _project(c, tmp_path)
    made = call_raw(c, "create_epic", {"title": "m", "goal": "G1", "in_scope": "I1"})
    assert made["goal"] == "G1" and made["in_scope"] == "I1" and made["out_of_scope"] == ""
    upd = call_raw(c, "update_epic", {"epic_id": made["id"], "done_criterion": "D2"})
    assert upd["done_criterion"] == "D2" and upd["goal"] == "G1"
    got = call_raw(c, "get_epic", {"epic_id": made["id"]})
    assert got["goal"] == "G1" and got["done_criterion"] == "D2"


def test_events_record_actor_role(app_client, tmp_path):  # noqa: F811
    c = app_client
    _project(c, tmp_path)
    epic = c.post("/api/v1/epics", json={"title": "e", "goal": "g"}).json()
    c.patch(f"/api/v1/epics/{epic['id']}", json={"in_scope": "x"})
    c.delete(f"/api/v1/epics/{epic['id']}")
    ev = _events(c.app.state.engine, epic["id"])
    assert [k for k, _ in ev] == ["created", "updated", "deleted"]
    assert ev[1][1] == {"in_scope": "x", "actor_role": ev[1][1]["actor_role"]}


def test_events_record_legacy_then_agent_role(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "l.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    with TestClient(app) as c:
        auth = {"Authorization": "Bearer fubal_legacy"}
        _project(c, tmp_path, auth)
        first = c.post("/api/v1/epics", json={"title": "e"}, headers=auth).json()
        second = c.post("/api/v1/epics", json={"title": "e"}, headers=auth).json()
        # once a human token exists the legacy bearer is an agent; an agent
        # cannot create an epic or change its scope, so it edits the title
        r = c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=auth)
        assert r.status_code == 200
        c.patch(f"/api/v1/epics/{second['id']}", json={"title": "t"}, headers=auth)
        c.delete(f"/api/v1/epics/{second['id']}", headers=auth)
        legacy = _events(app.state.engine, first["id"])
        agent = _events(app.state.engine, second["id"])
    assert legacy[0][0] == "created" and legacy[0][1]["actor_role"] == "legacy"
    assert [k for k, _ in agent] == ["created", "updated", "deleted"]
    assert all(d["actor_role"] == "agent" for _, d in agent[1:])


def test_block_unit(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 's.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        blank = Epic(title="b", goal="  ", in_scope="\n")
        full = Epic(title="T", goal="g", done_criterion="d")
        db.add(blank)
        db.add(full)
        db.commit()
        assert brief.epic_scope_prompt_block(db, "") == ""
        assert brief.epic_scope_prompt_block(db, None) == ""
        assert brief.epic_scope_prompt_block(db, "nope") == ""
        assert brief.epic_scope_prompt_block(db, blank.id) == ""
        block = brief.epic_scope_prompt_block(db, full.id)
    assert block.startswith("## Epic scope: T (must lie within the project scope)")
    assert "### Goal\ng\n### In scope\n-\n### Out of scope\n-\n### Done when\nd" in block


def _run(tmp_path, monkeypatch, label, scope):
    """Run one story to its code gate; returns (spec system prompt, CODE REQUEST)."""
    sub = tmp_path / label
    sub.mkdir()
    gw = _Gw()
    log = sub / "cli.jsonl"
    client = _headless_client(
        sub,
        monkeypatch,
        gw,
        "script",
        app_gateway=gw,
        fake_env={**gw.script_env(), "FAKE_CLAUDE_PROMPT_LOG": str(log)},
    )
    try:
        _seed_provider(client)
        proj = client.post(
            "/api/v1/projects", json={"name": "d", "root": _init_repo(sub / "p")}
        ).json()
        body = {
            "title": "t",
            "project_id": proj["id"],
            "model": "echo/dev",
            "execution": "headless",
        }
        if scope is not None:
            new = {"title": "E", "projects": [proj["id"]], **scope}
            epic = client.post("/api/v1/epics", json=new).json()
            client.post(f"/api/v1/epics/{epic['id']}/activate")
            body["epic_id"] = epic["id"]
        story = client.post("/api/v1/stories", json=body).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        system = gw.systems[0]
        r = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert r.status_code == 200, r.text
        done = wait_for_status(client, story["id"], ("human_review", "failed"))
        assert done["status"] == "human_review", done.get("error")
        code = cli_prompts(log, "code")
        assert code
        return system, code[0]
    finally:
        client.__exit__(None, None, None)


def test_prompts_carry_epic_scope_only_when_set(tmp_path, monkeypatch):
    base_sys, base_code = _run(tmp_path, monkeypatch, "none", None)
    blank_sys, blank_code = _run(tmp_path, monkeypatch, "blank", {"goal": " "})
    assert "Epic scope" not in base_sys and "Epic scope" not in base_code
    assert "Epic scope" not in blank_sys and "Epic scope" not in blank_code

    sys_p, code_p = _run(tmp_path, monkeypatch, "full", SCOPE)
    for prompt in (sys_p, code_p):
        assert "## Epic scope: E (must lie within the project scope)" in prompt
        for word in SCOPE.values():
            assert word in prompt
