"""Epic activation cap: activate/plan routes, PATCH state, MCP tools."""

import json

from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_mcp_http import app_client, call, call_raw  # noqa: F401

from app.db import init_db
from app.main import create_app
from app.models import Epic, EpicEvent, EpicProject, Project
from app.settings_store import set_api_token


def _seed(engine, projects, epics):
    """projects: {key: (name, limit)}; epics: [(key, title, state, [project keys], flags)]."""
    with Session(engine) as db:
        for key, (name, limit) in projects.items():
            db.add(Project(id=key, name=name, root="/tmp/x", active_limit=limit))
        for key, title, state, links, extra in epics:
            db.add(Epic(id=key, title=title, state=state, **extra))
            for p in links:
                db.add(EpicProject(epic_id=key, project_id=p, rank=0))
        db.commit()


def _act(c, epic_id, headers=None):
    return c.post(f"/api/v1/epics/{epic_id}/activate", headers=headers)


def test_cap_refuses_and_names_project_limit_epics(app_client):  # noqa: F811
    c = app_client
    _seed(
        c.app.state.engine,
        {"pa": ("alpha", 2)},
        [
            ("e1", "First", "active", ["pa"], {}),
            ("e2", "Second", "active", ["pa"], {}),
            ("e3", "Third", "planned", ["pa"], {}),
        ],
    )
    r = _act(c, "e3")
    assert r.status_code == 409
    d = r.json()["detail"]
    assert "alpha" in d and "2" in d and "First" in d and "Second" in d
    assert c.post("/api/v1/epics/e3/plan").json()["state"] == "planned"
    assert _act(c, "e1").json()["state"] == "active"  # already active: no cap check


def test_maintenance_never_counts(app_client):  # noqa: F811
    c = app_client
    _seed(
        c.app.state.engine,
        {"pa": ("alpha", 2)},
        [
            ("m", "Maint", "active", ["pa"], {"is_maintenance": True}),
            ("e1", "First", "active", ["pa"], {}),
            ("e2", "Second", "planned", ["pa"], {}),
        ],
    )
    assert _act(c, "e2").status_code == 200
    for route in ("activate", "plan"):
        assert c.post(f"/api/v1/epics/m/{route}").status_code == 409


def test_over_limit_after_migration_then_closing(app_client):  # noqa: F811
    c = app_client
    _seed(
        c.app.state.engine,
        {"pa": ("alpha", None)},
        [(f"e{i}", f"E{i}", "active", ["pa"], {}) for i in range(3)]
        + [("e9", "Nine", "planned", ["pa"], {})],
    )
    assert _act(c, "e9").status_code == 409
    for i in (0, 1):
        r = c.patch(f"/api/v1/epics/e{i}", json={"status": "done"})
        assert r.json()["state"] is None
    assert _act(c, "e9").status_code == 200


def test_one_full_project_refuses(app_client):  # noqa: F811
    c = app_client
    _seed(
        c.app.state.engine,
        {"pa": ("alpha", 1), "pb": ("beta", 5)},
        [
            ("e1", "First", "active", ["pa"], {}),
            ("e2", "Second", "planned", ["pa", "pb"], {}),
        ],
    )
    r = _act(c, "e2")
    assert r.status_code == 409 and "alpha" in r.json()["detail"]
    assert "beta" not in r.json()["detail"]


def test_patch_close_and_reopen_keep_state(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine, {"pa": ("alpha", 2)}, [("e1", "First", "active", ["pa"], {})])
    assert c.patch("/api/v1/epics/e1", json={"status": "open"}).json()["state"] == "active"
    done = c.patch("/api/v1/epics/e1", json={"status": "done"}).json()
    assert done["state"] is None
    for route in ("activate", "plan"):
        assert c.post(f"/api/v1/epics/e1/{route}").status_code == 409
    assert c.patch("/api/v1/epics/e1", json={"status": "open"}).json()["state"] == "planned"
    assert c.post("/api/v1/epics/nope/plan").status_code == 404


def test_agent_gets_403_human_200(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    _seed(app.state.engine, {"pa": ("alpha", 2)}, [("e1", "First", "planned", ["pa"], {})])
    with TestClient(app) as c:
        agent = {"Authorization": "Bearer fubal_legacy"}
        r = c.post(
            "/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=agent
        )
        human = {"Authorization": f"Bearer {r.json()['token']}"}
        for route in ("activate", "plan"):
            assert c.post(f"/api/v1/epics/e1/{route}", headers=agent).status_code == 403
            assert c.post(f"/api/v1/epics/e1/{route}", headers=human).status_code == 200


def test_mcp_tools_return_refusal_text(app_client):  # noqa: F811
    c = app_client
    _seed(
        c.app.state.engine,
        {"pa": ("alpha", 1)},
        [("e1", "First", "active", ["pa"], {}), ("e2", "Second", "planned", ["pa"], {})],
    )
    assert "alpha" in call(c, "activate_epic", {"epic_id": "e2"})
    assert call_raw(c, "plan_epic", {"epic_id": "e1"})["state"] == "planned"
    assert call_raw(c, "activate_epic", {"epic_id": "e2"})["state"] == "active"


def _agent_client(tmp_path, monkeypatch, coordinator):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "c.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    _seed(
        app.state.engine,
        {"pa": ("alpha", 1)},
        [("e1", "First", "active", ["pa"], {}), ("e2", "Second", "planned", ["pa"], {})],
    )
    with Session(app.state.engine) as db:
        db.get(Project, "pa").coordinator = coordinator
        db.commit()
    return app


def _agent(c):
    """Mint a human token so the legacy token counts as an agent; return its headers."""
    h = {"Authorization": "Bearer fubal_legacy"}
    c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=h)
    return h


def test_coordinator_agent_activates_plans_and_logs(tmp_path, monkeypatch):
    app = _agent_client(tmp_path, monkeypatch, "Lead")
    with TestClient(app) as c:
        h = _agent(c)
        by = {"by": " lead "}
        assert c.post("/api/v1/epics/e1/plan", json=by, headers=h).status_code == 200
        assert c.post("/api/v1/epics/e2/activate", json=by, headers=h).status_code == 200
        r = c.put("/api/v1/projects/pa/epics/e1/rank", json={"rank": 1, **by}, headers=h)
        assert r.status_code == 200
    with Session(app.state.engine) as db:
        rows = {e.kind: json.loads(e.data) for e in db.exec(select(EpicEvent)).all()}
    for kind in ("planned", "activated", "ranked"):
        assert rows[kind]["actor_role"] == "agent" and rows[kind]["by"] == " lead "


def test_non_coordinator_agent_refused(tmp_path, monkeypatch, fresh_pg_schema):
    cases = (("Lead", {"by": "other"}), ("Lead", None), ("", {"by": "lead"}))
    for i, (coordinator, body) in enumerate(cases):
        (tmp_path / str(i)).mkdir()
        fresh_pg_schema()
        app = _agent_client(tmp_path / str(i), monkeypatch, coordinator)
        with TestClient(app) as c:
            h = _agent(c)
            for route in ("activate", "plan"):
                r = c.post(f"/api/v1/epics/e2/{route}", json=body, headers=h)
                assert r.status_code == 403
                assert (coordinator.lower() or "none set") in r.json()["detail"].lower()
            url = "/api/v1/projects/pa/epics/e2/rank"
            r = c.put(url, json={"rank": 1, **(body or {})}, headers=h)
            assert r.status_code == 403
            assert (coordinator.lower() or "none set") in r.json()["detail"].lower()


def test_coordinator_activation_past_limit_409(tmp_path, monkeypatch):
    app = _agent_client(tmp_path, monkeypatch, "Lead")
    with TestClient(app) as c:
        h = _agent(c)
        r = c.post("/api/v1/epics/e2/activate", json={"by": "lead"}, headers=h)
        assert r.status_code == 409
