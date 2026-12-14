"""Project settings active_limit and maintenance_rank: API, defaults, human-only, MCP."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from test_mcp_http import call_raw

from app import auth
from app.main import create_app


@pytest.fixture
def mcp_client(tmp_path, monkeypatch, gateway):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mcp.db"))
    with TestClient(create_app(gateway=gateway)) as c:
        yield c


def _project(client, tmp_path):
    res = client.post("/api/v1/projects", json={"name": "alpha", "root": str(tmp_path)})
    assert res.status_code == 201, res.text
    return res.json()


def _get(client, pid):
    return next(p for p in client.get("/api/v1/projects").json() if p["id"] == pid)


def test_new_project_reports_defaults(client, tmp_path):
    made = _project(client, tmp_path)
    assert (made["active_limit"], made["maintenance_rank"]) == (2, 0)
    got = _get(client, made["id"])
    assert (got["active_limit"], got["maintenance_rank"]) == (2, 0)


def test_human_patch_is_stored_and_zero_limit_is_422(client, tmp_path):
    pid = _project(client, tmp_path)["id"]
    url = f"/api/v1/projects/{pid}"
    res = client.patch(url, json={"active_limit": 3, "maintenance_rank": 5})
    assert res.status_code == 200
    assert (res.json()["active_limit"], res.json()["maintenance_rank"]) == (3, 5)
    got = _get(client, pid)
    assert (got["active_limit"], got["maintenance_rank"]) == (3, 5)
    assert client.patch(url, json={"active_limit": 0}).status_code == 422
    reset = client.patch(url, json={"active_limit": None, "maintenance_rank": None}).json()
    assert (reset["active_limit"], reset["maintenance_rank"]) == (2, 0)


@pytest.mark.parametrize("body", [{"active_limit": 3}, {"maintenance_rank": 5}])
def test_agent_patch_is_refused(client, tmp_path, monkeypatch, body):
    pid = _project(client, tmp_path)["id"]
    monkeypatch.setattr(auth, "caller_role", lambda request: "agent")
    url = f"/api/v1/projects/{pid}"
    res = client.patch(url, json={**body, "weight": 4})
    assert res.status_code == 403
    assert res.json()["detail"].startswith("human-only action")
    got = _get(client, pid)
    assert (got["active_limit"], got["maintenance_rank"], got["weight"]) == (2, 0, 1)


def test_agent_create_is_refused(client, tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "caller_role", lambda request: "agent")
    res = client.post(
        "/api/v1/projects", json={"name": "b", "root": str(tmp_path), "active_limit": 3}
    )
    assert res.status_code == 403


def test_mcp_update_project_passes_both_values(mcp_client, tmp_path):
    pid = _project(mcp_client, tmp_path)["id"]
    out = call_raw(mcp_client, "update_project", {
        "project_id": pid,
        "fields": {"active_limit": 3, "maintenance_rank": 5},
    })
    assert (out["active_limit"], out["maintenance_rank"]) == (3, 5)
    got = _get(mcp_client, pid)
    assert (got["active_limit"], got["maintenance_rank"]) == (3, 5)
