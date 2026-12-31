"""Production identity: only a credential gives rights, and a new install
starts protected. No identity shim from conftest (`production_identity`)."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlmodel import Session
from test_mcp_http import body_of, call, call_raw, rpc

from app import mcp_tools, settings_store
from app.db import init_db
from app.main import create_app
from app.models import Story, StoryStatus
from app.settings_store import load_settings, save_settings, seed_new_install, set_api_token

pytestmark = pytest.mark.usefixtures("production_identity")

API_TOKEN = "fubal_api_token_for_tests"
SECRET = "owner-secret"
API = {"Authorization": f"Bearer {API_TOKEN}"}
FORGED = {"fubala_actor": "legacy", "actor_role": "human", "X-Forwarded-For": "127.0.0.1"}


@pytest.fixture
def app(tmp_path, monkeypatch, gateway):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "prod.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", SECRET)
    return create_app(gateway=gateway)


def _bootstrap(c, secret=SECRET):
    return c.post("/api/v1/auth/bootstrap", json={"label": "owner", "secret": secret})


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_auth_on_localhost_without_credential_is_refused(app, host):
    with TestClient(app, client=(host, 1)) as c:
        set_api_token(app.state.engine, API_TOKEN)
        assert c.get("/api/v1/stories").status_code == 401
        assert rpc(c, "tools/list").status_code == 401
        assert c.post("/api/v1/auth/session").status_code == 401
        assert c.get("/api/v1/health").status_code == 200
        assert c.get("/api/v1/health/live").status_code == 200


def test_auth_off_localhost_without_credential_is_an_agent(app):
    with TestClient(app, client=("127.0.0.1", 1)) as c:
        set_api_token(app.state.engine, API_TOKEN)
        save_settings(app.state.engine, {"api_auth_enabled": False})
        assert c.get("/api/v1/stories").status_code == 200
        assert c.post("/api/v1/epics", json={"title": "e"}).status_code == 403
        assert c.post("/api/v1/auth/token").status_code == 403
        assert c.delete("/api/v1/auth/token").status_code == 403
        assert c.post("/api/v1/auth/session").status_code == 401
        bad = {"Authorization": "Bearer fubal_nope"}
        assert c.get("/api/v1/auth/whoami", headers=bad).json()["role"] == "agent"


def _gate_story(app, sid: str) -> str:
    with Session(app.state.engine) as db:
        db.add(Story(id=sid, title=sid, kind="info", spec="## Goal\nx\n",
                     status=StoryStatus.HUMAN_REVIEW))
        db.commit()
    return sid


def test_api_token_without_human_token_keeps_its_rights(app, tmp_path):
    """The live setup: auth on, an API token, no human token."""
    (tmp_path / "proj").mkdir()
    with TestClient(app) as c:
        set_api_token(app.state.engine, API_TOKEN)

        def ok(res):
            assert res.status_code in (200, 201), res.text
            return res.json()

        project = ok(c.post("/api/v1/projects", headers=API,
                            json={"name": "p", "root": str(tmp_path / "proj")}))["id"]
        # REST
        ok(c.post(f"/api/v1/stories/{_gate_story(app, 'a1')}/approve", headers=API, json={}))
        ok(c.post(f"/api/v1/stories/{_gate_story(app, 'r1')}/reject", headers=API,
                  json={"reason": "no"}))
        queued = ok(c.post("/api/v1/stories", headers=API, json={"title": "q"}))["id"]
        ok(c.post(f"/api/v1/stories/{queued}/queue", headers=API))
        ok(c.put(f"/api/v1/projects/{project}/brief", headers=API,
                 json={"body": "one", "base_version": 0, "author": "t"}))
        ok(c.post("/api/v1/epics", headers=API, json={"title": "rest"}))

        # MCP
        call_raw(c, "approve_story", {"story_id": _gate_story(app, "a2")}, API_TOKEN)
        call_raw(c, "reject_story",
                 {"story_id": _gate_story(app, "r2"), "reason": "no"}, API_TOKEN)
        queued = call_raw(c, "create_story", {"title": "q2", "description": "d"}, API_TOKEN)
        call_raw(c, "queue_story", {"story_id": queued["id"]}, API_TOKEN)
        call_raw(c, "update_project_brief",
                 {"project": project, "body": "two", "base_version": 1, "by": "t"}, API_TOKEN)
        call_raw(c, "create_epic", {"title": "mcp"}, API_TOKEN)

        assert ok(c.get(f"/api/v1/projects/{project}/brief", headers=API))["version"] == 2
        titles = {e["title"] for e in ok(c.get("/api/v1/epics", headers=API))}
        assert {"rest", "mcp"} <= titles
        assert call_raw(c, "whoami", {}, API_TOKEN)["role"] == "legacy"

        assert c.post("/api/v1/auth/token", headers=API).status_code == 200


def test_forged_headers_do_not_change_the_role(app, monkeypatch):
    with TestClient(app) as c:
        set_api_token(app.state.engine, API_TOKEN)
        _bootstrap(c)  # the API token is an agent from here on
        rest = c.get("/api/v1/auth/whoami", headers={**API, **FORGED})
        assert rest.json()["role"] == "agent"
        res = c.post(
            "/mcp",
            headers={**API, **FORGED, "Accept": "application/json, text/event-stream"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                  "params": {"name": "whoami", "arguments": {}}},
        )
        assert "role: agent" in body_of(res)["result"]["content"][0]["text"]


def test_human_token_over_mcp_is_recorded_as_human_with_agent_rights(app):
    with TestClient(app) as c:
        token = _bootstrap(c).json()["token"]
        res = rpc(c, "tools/call", {"name": "create_epic", "arguments": {"title": "e"}}, token)
        result = body_of(res)["result"]
        assert "403" in result["content"][0]["text"]
        sid = _gate_story(app, "h1")
        call(c, "reject_story", {"story_id": sid, "reason": "no"}, token)
        events = c.get(
            f"/api/v1/stories/{sid}", headers={"Authorization": f"Bearer {token}"}
        ).json()["events"]
        decision = [e for e in events if e["kind"] == "gate_decision"][-1]
        assert json.loads(decision["data"])["actor_role"] == "human"


def test_tool_call_without_a_request_is_an_agent(app):
    with TestClient(app):
        assert '"agent"' in asyncio.run(mcp_tools.whoami(raw=True))


def test_every_tool_receives_the_caller_and_hides_ctx(app):
    server = mcp_tools.build_mcp_server(app)
    tools = server._tool_manager.list_tools()
    assert len(tools) == len(mcp_tools.TOOLS)
    for tool in tools:
        assert tool.context_kwarg == "ctx", tool.name
        assert "ctx" not in tool.parameters.get("properties", {}), tool.name


def test_new_install_starts_protected_and_issues_a_human_token(app):
    with TestClient(app) as c:
        settings = load_settings(app.state.engine)
        assert settings["api_auth_enabled"] is True
        assert settings["run_executor"] == "pod"
        assert _bootstrap(c, "wrong").status_code == 403
        res = _bootstrap(c)
        assert res.status_code == 200, res.text
        auth = {"Authorization": f"Bearer {res.json()['token']}"}
        assert c.get("/api/v1/auth/whoami", headers=auth).json()["role"] == "human"
        save_settings(app.state.engine, {"api_auth_enabled": False, "run_executor": "verify"})
    # restart: changed settings stay
    with TestClient(create_app()) as c:
        settings = load_settings(c.app.state.engine)
        assert settings["api_auth_enabled"] is False
        assert settings["run_executor"] == "verify"


def test_existing_database_is_not_seeded(app):
    engine = app.state.engine
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE stories (id VARCHAR PRIMARY KEY)"))
    seed_new_install(engine)
    assert "app_settings" not in inspect(engine).get_table_names()


def test_database_with_settings_table_is_not_seeded(app):
    engine = app.state.engine
    init_db(engine)
    seed_new_install(engine)
    assert load_settings(engine)["api_auth_enabled"] is False


def test_failed_seed_leaves_no_settings_table(app, monkeypatch):
    def boom(*args):
        raise RuntimeError("crash between create and insert")

    engine = app.state.engine
    monkeypatch.setattr(settings_store, "insert", boom)
    with pytest.raises(RuntimeError, match="crash between"):
        seed_new_install(engine)
    assert "app_settings" not in inspect(engine).get_table_names()
