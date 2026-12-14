"""Project scope: versioned, human-only write; coordinator is human-only too."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from test_mcp_http import app_client, call, call_raw  # noqa: F401

from app.db import init_db
from app.main import create_app
from app.settings_store import set_api_token

LEGACY = "fubal_legacy"
HINT = "propose the change as a tier-3 story"
BODY = {"in_scope": "a", "out_of_scope": "b", "boundaries": "c", "base_version": 0}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "scope.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, LEGACY)
    with TestClient(app) as c:
        yield c


def _project(c, headers, root) -> str:
    r = c.post("/api/v1/projects", json={"name": "p", "root": str(root)}, headers=headers)
    assert r.status_code in (200, 201), r.text
    return r.json()["id"]


def _human(c) -> dict:
    r = c.post(
        "/api/v1/auth/bootstrap",
        json={"label": "owner", "secret": "s3cret"},
        headers={"Authorization": f"Bearer {LEGACY}"},
    )
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_scope_store_read_and_versions(env, tmp_path):
    legacy = {"Authorization": f"Bearer {LEGACY}"}
    pid = _project(env, legacy, tmp_path)
    url = f"/api/v1/projects/{pid}/scope"
    empty = env.get(url, headers=legacy).json()
    assert {k: empty[k] for k in ("version", "in_scope", "out_of_scope", "boundaries")} == {
        "version": 0,
        "in_scope": "",
        "out_of_scope": "",
        "boundaries": "",
    }
    # legacy writes succeed while no owner exists
    r = env.put(url, json={**BODY, "author": "me"}, headers=legacy)
    assert r.status_code == 200 and r.json()["version"] == 1
    r = env.put(url, json={**BODY, "in_scope": "a2", "base_version": 1}, headers=legacy)
    assert r.json()["version"] == 2
    assert env.get(url, headers=legacy).json()["in_scope"] == "a2"
    assert env.get(url + "?version=1", headers=legacy).json()["in_scope"] == "a"
    assert env.get(url + "?version=9", headers=legacy).status_code == 404
    versions = env.get(url + "/versions", headers=legacy).json()
    assert [v["version"] for v in versions] == [2, 1]
    assert env.get(f"/api/v1/projects/{pid}/brief", headers=legacy).json()["scope"]["version"] == 2
    listed = env.get("/api/v1/projects", headers=legacy).json()
    assert listed[0]["scope"]["in_scope"] == "a2"


def test_stale_base_version_is_409(env, tmp_path):
    legacy = {"Authorization": f"Bearer {LEGACY}"}
    pid = _project(env, legacy, tmp_path)
    url = f"/api/v1/projects/{pid}/scope"
    assert env.put(url, json=BODY, headers=legacy).status_code == 200
    r = env.put(url, json=BODY, headers=legacy)
    assert r.status_code == 409
    assert r.json()["detail"]["current"]["version"] == 1


def test_agent_refused_human_allowed(env, tmp_path):
    legacy = {"Authorization": f"Bearer {LEGACY}"}
    pid = _project(env, legacy, tmp_path)
    human = _human(env)
    url = f"/api/v1/projects/{pid}/scope"
    purl = f"/api/v1/projects/{pid}"
    # the legacy token is an agent now
    r = env.put(url, json=BODY, headers=legacy)
    assert r.status_code == 403 and HINT in r.json()["detail"]
    r = env.patch(purl, json={"coordinator": "me"}, headers=legacy)
    assert r.status_code == 403 and HINT in r.json()["detail"]
    assert env.get(purl + "/brief", headers=legacy).json()["scope"]["version"] == 0
    assert env.get("/api/v1/projects", headers=legacy).json()[0]["coordinator"] is None
    # other fields still work for an agent
    assert env.patch(purl, json={"weight": 3}, headers=legacy).status_code == 200
    # a human writes both
    assert env.put(url, json=BODY, headers=human).status_code == 200
    r = env.patch(purl, json={"coordinator": "me"}, headers=human)
    assert r.status_code == 200 and r.json()["coordinator"] == "me"
    assert r.json()["scope"]["version"] == 1


def test_mcp_scope_read_and_refusal(app_client, tmp_path):  # noqa: F811
    p = app_client.post("/api/v1/projects", json={"name": "alpha", "root": str(tmp_path)}).json()
    assert call_raw(app_client, "get_project_scope", {"project": "alpha"})["version"] == 0
    assert "scope: not set" in call(app_client, "get_project", {"project": p["id"]})
    assert "scope: not set" in call(app_client, "get_project_brief", {"project": p["id"]})
    app_client.put(f"/api/v1/projects/{p['id']}/scope", json=BODY)
    assert "in scope: a" in call(app_client, "get_project", {"project": p["id"]})
    text = call(app_client, "update_project_scope", {
        "project": "alpha", "in_scope": "x", "out_of_scope": "", "boundaries": "",
        "base_version": 0, "by": "mcp",
    })
    assert "stale base_version" in text
