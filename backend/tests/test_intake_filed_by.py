"""Intake 2: filed_by and status on create, with the coordinator identity rule."""

import asyncio
import json

import pytest
from sqlalchemy import inspect, text
from sqlmodel import SQLModel, create_engine

from app import mcp_tools
from app.main import _migrate


def _project(client, tmp_path, coordinator):
    root = tmp_path / "p"
    root.mkdir()
    res = client.post("/api/v1/projects", json={"name": "p", "root": str(root)})
    assert res.status_code in (200, 201), res.text
    pid = res.json()["id"]
    if coordinator is not None:
        res = client.patch(f"/api/v1/projects/{pid}", json={"coordinator": coordinator})
        assert res.status_code == 200, res.text
    return pid


def _rest(client, pid, **extra):
    res = client.post("/api/v1/stories", json={"title": "t", "project_id": pid, **extra})
    assert res.status_code == 201, res.text
    return res.json()


def _mcp(pid, **extra):
    return json.loads(
        asyncio.run(mcp_tools.create_story(title="t", project=pid, raw=True, **extra))
    )


CASES = [
    ("Alice", {"filed_by": "bob", "status": "backlog"}, "unrefined"),
    ("Alice", {"filed_by": "  aLICE "}, "backlog"),
    ("Alice", {}, "backlog"),
    ("", {"status": "unrefined"}, "backlog"),
    ("", {"status": "unrefined", "filed_by": "bob"}, "backlog"),
    ("Alice", {"status": "unrefined"}, "unrefined"),
    ("Alice", {"filed_by": "   "}, "unrefined"),
]


@pytest.mark.parametrize(("coordinator", "extra", "expected"), CASES)
def test_rule_rest(client, tmp_path, coordinator, extra, expected):
    pid = _project(client, tmp_path, coordinator)
    story = _rest(client, pid, **extra)
    assert story["status"] == expected
    assert story["filed_by"] == extra.get("filed_by")


@pytest.mark.parametrize(("coordinator", "extra", "expected"), CASES)
def test_rule_mcp(client, tmp_path, coordinator, extra, expected):
    pid = _project(client, tmp_path, coordinator)
    story = _mcp(pid, **extra)
    assert story["status"] == expected
    assert story["filed_by"] == extra.get("filed_by")


def test_queued_status_is_422(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    res = client.post("/api/v1/stories", json={"title": "t", "project_id": pid, "status": "queued"})
    assert res.status_code == 422


def test_get_returns_filed_by(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    sid = _rest(client, pid, filed_by="bob")["id"]
    assert client.get(f"/api/v1/stories/{sid}").json()["filed_by"] == "bob"


def test_mcp_text_output(client, tmp_path):
    pid = _project(client, tmp_path, "Alice")
    out = asyncio.run(mcp_tools.create_story(title="t", project=pid, filed_by="bob"))
    assert out.startswith("created in unrefined")
    assert "- filed_by: bob" in out
    assert "- status: unrefined" in out


def test_migration_adds_filed_by(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN filed_by"))
    _migrate(engine)
    assert "filed_by" in {c["name"] for c in inspect(engine).get_columns("stories")}
