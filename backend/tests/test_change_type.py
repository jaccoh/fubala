"""Story.change_type: normal | move_only | refactor, default normal."""

import asyncio

import legacy_schema
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlmodel import SQLModel

from app import mcp_tools as mcp
from app import models  # noqa: F401  (registers the tables on the metadata)
from app.main import _migrate, create_app

API = "/api/v1/stories"


def test_create_without_change_type_is_normal(client):
    res = client.post(API, json={"title": "t"})
    assert res.status_code == 201, res.text
    assert res.json()["change_type"] == "normal"


def test_create_with_move_only_is_echoed(client):
    res = client.post(API, json={"title": "t", "change_type": "move_only"})
    assert res.status_code == 201, res.text
    assert res.json()["change_type"] == "move_only"
    assert client.get(f"{API}/{res.json()['id']}").json()["change_type"] == "move_only"


def test_patch_to_refactor_persists(client):
    sid = client.post(API, json={"title": "t"}).json()["id"]
    res = client.patch(f"{API}/{sid}", json={"change_type": "refactor"})
    assert res.status_code == 200, res.text
    assert res.json()["change_type"] == "refactor"
    assert client.get(f"{API}/{sid}").json()["change_type"] == "refactor"


def test_unknown_change_type_is_422_on_create_and_patch(client):
    assert client.post(API, json={"title": "t", "change_type": "bogus"}).status_code == 422
    sid = client.post(API, json={"title": "t"}).json()["id"]
    assert client.patch(f"{API}/{sid}", json={"change_type": "bogus"}).status_code == 422
    assert client.get(f"{API}/{sid}").json()["change_type"] == "normal"


def test_mcp_change_type_reaches_post_and_patch_bodies(monkeypatch):
    seen: dict = {}
    story = {
        "id": "s1", "title": "t", "status": "backlog", "depends_on": [],
        "spec_version": 1, "model": "m", "priority": "normal",
    }

    async def fake_post(path, body=None):
        seen["post"] = body
        return story

    async def fake_patch(path, body=None):
        seen["patch"] = body
        return story

    async def fake_get(path):
        return []

    monkeypatch.setattr(mcp, "_post", fake_post)
    monkeypatch.setattr(mcp, "_patch", fake_patch)
    monkeypatch.setattr(mcp, "_get", fake_get)

    asyncio.run(mcp.create_story("t", change_type="move_only"))
    assert seen["post"]["change_type"] == "move_only"
    asyncio.run(mcp.update_story("s1", change_type="refactor"))
    assert seen["patch"] == {"change_type": "refactor"}

    asyncio.run(mcp.create_story("t"))
    assert "change_type" not in seen["post"]


def test_migration_gives_existing_rows_normal_change_type(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    now = "2026-10-01 00:00:00"
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN change_type"))
        conn.execute(text(
            "INSERT INTO stories (id, title, description, acceptance, status, depends_on, "
            "created_by, kind, spec_version, spec_rejects, created_at, updated_at) "
            f"VALUES ('s1', 't', '', '', 'queued', '[]', 'test', 'code', 1, 0, '{now}', '{now}')"
        ))
    _migrate(engine)
    assert "change_type" in {c["name"] for c in inspect(engine).get_columns("stories")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT change_type FROM stories")).scalar() == "normal"


def test_legacy_db_keeps_change_type_across_the_rebuild(tmp_path, monkeypatch):
    """A legacy table (no `change_type`, model still NOT NULL) gains the column
    in `_migrate`, and the `_rebuild_stories` path the NOT NULL model triggers
    on SQLite must carry it across."""
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "legacy.db"))
    eng = legacy_schema.engine()
    try:
        date = legacy_schema.dt(eng)
        with eng.begin() as conn:
            conn.execute(text(f"""
                CREATE TABLE stories (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    title VARCHAR(200) NOT NULL,
                    description TEXT NOT NULL,
                    acceptance TEXT NOT NULL,
                    status VARCHAR NOT NULL,
                    model VARCHAR NOT NULL,
                    created_by VARCHAR NOT NULL DEFAULT 'local',
                    spec TEXT,
                    spec_version INTEGER NOT NULL DEFAULT 0,
                    created_at {date} NOT NULL,
                    updated_at {date} NOT NULL
                )"""))
            if eng.dialect.name != "sqlite":
                # only the SQLite rebuild adds these two, so a legacy Postgres table has them
                conn.execute(text("ALTER TABLE stories ADD COLUMN approved_by VARCHAR"))
                conn.execute(text("ALTER TABLE stories ADD COLUMN error TEXT"))
            conn.execute(text(
                "INSERT INTO stories (id, title, description, acceptance, status, model, "
                "spec_version, created_at, updated_at) VALUES ('legacy1', 'Old story', '', '', "
                "'backlog', 'm', 0, '2024-01-01', '2024-01-01')"
            ))
    finally:
        eng.dispose()

    with TestClient(create_app(gateway=None)) as client:
        assert client.get(f"{API}/legacy1").json()["change_type"] == "normal"
        assert "change_type" in legacy_schema.columns("stories")
        engine = client.app.state.engine
        if engine.dialect.name == "sqlite":
            # the rebuild ran: model lost its NOT NULL
            with engine.begin() as sql:
                info = sql.exec_driver_sql("PRAGMA table_info(stories)").fetchall()
            assert {r[1]: r[3] for r in info}["model"] == 0
        with engine.begin() as sql:
            assert sql.execute(text("SELECT change_type FROM stories")).scalar() == "normal"
        # the rebuilt table still takes the other values
        res = client.patch(f"{API}/legacy1", json={"change_type": "move_only"})
        assert res.status_code == 200, res.text
        assert res.json()["change_type"] == "move_only"
