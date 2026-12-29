"""Owner asks: ask fields, fulfil_ask, my_work your_asks and stale_ask."""

import asyncio
import json
from datetime import datetime, timedelta

import legacy_schema
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session

from app import mcp_tools as mcp
from app.main import create_app
from app.models import Epic, EpicProject, Project, Story, StoryEvent, StoryStatus, utcnow
from app.wait_queue import as_utc

API = "/api/v1/stories"
EPICS = "/api/v1/epics"
MY = "/api/v1/my_work"
ASK_COLS = ("asked_by", "asked_at", "asked_words", "done_when", "fulfilled_at", "fulfilled_note")


def _project(client, pid="pa", coord="X"):
    with Session(client.app.state.engine) as db:
        db.add(Project(id=pid, name=f"proj-{pid}", root=f"/tmp/{pid}", coordinator=coord))
        db.commit()


def _ask(client, **kw):
    body = {"title": "t", "project_id": "pa", "asked_by": "owner", "done_when": "live", **kw}
    res = client.post(API, json=body)
    assert res.status_code == 201, res.text
    return res.json()


def _asks(client, name="owner"):
    return client.get(MY, params={"as": name}).json()["your_asks"]


def test_create_defaults_to_maintenance_epic_and_lists(client):
    _project(client)
    story = _ask(client, asked_words="please")
    assert story["epic_id"] and story["asked_at"] is not None
    rows = _asks(client)
    assert [r["id"] for r in rows] == [story["id"]]
    row = rows[0]
    assert row["kind"] == "story" and row["status"] == story["status"]
    assert row["epic_id"] == story["epic_id"] and row["epic_rank"] is None
    assert row["age_d"] == 0 and row["asked_words"] == "please" and row["done_when"] == "live"
    assert _asks(client, "X") == []


def _finished(client):
    return client.get(MY, params={"as": "owner"}).json()["finished_asks"]


def _mark(client, sid, **values):
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        for name, value in values.items():
            setattr(story, name, value)
        db.commit()


def test_done_stays_until_live_then_finished(client):
    _project(client)
    sid = _ask(client)["id"]
    _mark(client, sid, status=StoryStatus.DONE)
    assert [(r["id"], r["state"]) for r in _asks(client)] == [(sid, "merged")]
    assert client.post(f"{API}/{sid}/fulfil_ask", json={"note": "x"}).status_code == 409
    _mark(client, sid, live_at=utcnow())
    assert _asks(client) == []
    assert [(r["id"], r["state"]) for r in _finished(client)] == [(sid, "live")]
    res = client.post(f"{API}/{sid}/fulfil_ask", json={"note": "live in prod"})
    assert res.status_code == 200, res.text
    assert res.json()["fulfilled_at"] and res.json()["fulfilled_note"] == "live in prod"
    assert _asks(client) == []
    assert client.post(f"{API}/{sid}/fulfil_ask", json={"note": "again"}).status_code == 409


def test_fulfil_validation_and_superseded(client):
    _project(client)
    plain = client.post(API, json={"title": "p", "project_id": "pa"}).json()["id"]
    assert client.post(f"{API}/{plain}/fulfil_ask", json={"note": "x"}).status_code == 400
    sid = _ask(client)["id"]
    assert client.post(f"{API}/{sid}/fulfil_ask", json={"note": ""}).status_code == 400
    assert client.post(f"{API}/{sid}/fulfil_ask", json={"note": "a\nb"}).status_code == 400
    assert client.post(f"{API}/{sid}/fulfil_ask", json={"note": "x" * 301}).status_code == 400
    with Session(client.app.state.engine) as db:
        db.get(Story, sid).status = StoryStatus.SUPERSEDED
        db.commit()
    assert _asks(client) == []
    assert [(r["id"], r["state"]) for r in _finished(client)] == [(sid, "dropped")]


def test_patch_validation_and_roundtrip(client):
    _project(client)
    sid = client.post(API, json={"title": "p", "project_id": "pa"}).json()["id"]
    res = client.patch(f"{API}/{sid}", json={"asked_by": " owner ", "asked_words": "w"})
    assert res.status_code == 200, res.text
    got = client.get(f"{API}/{sid}").json()
    assert got["asked_by"] == "owner" and got["asked_at"] and got["asked_words"] == "w"
    assert client.patch(f"{API}/{sid}", json={"asked_by": "a", "title": "x"}).status_code == 400
    assert client.patch(f"{API}/{sid}", json={"done_when": "a\nb"}).status_code == 400
    assert client.patch(f"{API}/{sid}", json={"asked_words": "x" * 501}).status_code == 400
    assert client.patch(f"{API}/{sid}", json={"asked_by": "x" * 101}).status_code == 400
    res = client.patch(f"{API}/{sid}", json={"asked_words": ""})
    assert res.json()["asked_words"] is None


def test_epic_ask_roundtrip_fulfil_and_listing(client):
    _project(client)
    res = client.post(
        EPICS,
        json={"title": "E", "projects": ["pa"], "asked_by": "owner", "done_when": "shadow live"},
    )
    assert res.status_code == 201, res.text
    eid = res.json()["id"]
    assert res.json()["asked_at"]
    rows = _asks(client)
    assert [(r["kind"], r["id"]) for r in rows] == [("epic", eid)]
    assert rows[0]["epic_rank"] is not None
    assert client.patch(f"{EPICS}/{eid}", json={"asked_words": "hi"}).json()["asked_words"] == "hi"
    res = client.post(f"{EPICS}/{eid}/fulfil_ask", json={"note": "done"})
    assert res.status_code == 409 and "building" in res.text
    res = client.post(f"{EPICS}/{eid}/drop_ask", json={"reason": " ", "by": "X"})
    assert res.status_code == 400
    res = client.post(f"{EPICS}/{eid}/drop_ask", json={"reason": "not wanted", "by": "X"})
    assert res.status_code == 200 and res.json()["ask_dropped_reason"] == "not wanted"
    assert _asks(client) == []
    assert [(r["id"], r["state_detail"]) for r in _finished(client)] == [(eid, "not wanted")]


def test_ask_of_someone_else_is_still_fulfilled_by_note(client):
    _project(client)
    sid = _ask(client, asked_by="alice")["id"]
    res = client.post(f"{API}/{sid}/fulfil_ask", json={"note": "ok"})
    assert res.status_code == 200 and res.json()["fulfilled_note"] == "ok"
    assert client.post(f"{API}/{sid}/fulfil_ask", json={"note": "ok"}).status_code == 409
    assert _asks(client) == [] and _finished(client) == []


def test_epic_without_ask_cannot_be_fulfilled(client):
    _project(client)
    eid = client.post(EPICS, json={"title": "E", "projects": ["pa"]}).json()["id"]
    assert client.post(f"{EPICS}/{eid}/fulfil_ask", json={"note": "x"}).status_code == 400


def test_order_oldest_first_whatever_the_epic_rank(client):
    _project(client)
    a = _ask(client, title="old", asked_at="2026-01-01")
    b = _ask(client, title="new", asked_at="2026-02-01")
    with Session(client.app.state.engine) as db:
        e2 = Epic(title="E2", state="active")
        db.add(e2)
        db.flush()
        db.add(EpicProject(epic_id=e2.id, project_id="pa", rank=1))
        db.get(Story, b["id"]).epic_id = e2.id
        db.commit()
    rows = _asks(client)
    assert [r["id"] for r in rows] == [a["id"], b["id"]]
    assert [r["epic_rank"] for r in rows] == [None, 1]


def test_stale_ask_for_coordinator(client):
    _project(client)
    old = _ask(client, title="old")["id"]
    fresh = _ask(client, title="fresh")["id"]
    with Session(client.app.state.engine) as db:
        s = db.get(Story, old)
        s.created_at = utcnow() - timedelta(hours=80)
        db.add(
            StoryEvent(
                story_id=fresh,
                kind="status",
                data=json.dumps({"to": "backlog"}),
                created_at=utcnow(),
            )
        )
        db.commit()
    items = client.get(MY, params={"as": "X"}).json()["items"]
    stale = [i for i in items if i["kind"] == "stale_ask"]
    assert [i["story_id"] for i in stale] == [old]
    assert client.get(MY, params={"as": "owner"}).json()["your_asks"][0]["stale"] in (True, False)


def test_stale_ask_for_epic_ask(client):
    _project(client)
    res = client.post(
        EPICS,
        json={"title": "E", "projects": ["pa"], "asked_by": "owner", "done_when": "shadow live"},
    )
    assert res.status_code == 201, res.text
    eid = res.json()["id"]
    changed = utcnow() - timedelta(hours=80)
    with Session(client.app.state.engine) as db:
        db.get(Epic, eid).updated_at = changed
        db.commit()
    items = client.get(MY, params={"as": "X"}).json()["items"]
    stale = [i for i in items if i["kind"] == "stale_ask"]
    assert len(stale) == 1
    item = stale[0]
    assert item["story_id"] is None
    assert item["epic_id"] == eid
    assert item["link"] == f"/board?epic={eid}"
    assert item["stale"] is True
    assert as_utc(datetime.fromisoformat(item["since"])) == as_utc(changed)


def test_mcp_params_and_fulfil_tool(monkeypatch):
    seen = {}

    async def fake_post(path, body=None):
        seen["post"] = (path, body)
        return {"id": "s1", "title": "t", "status": "backlog"}

    async def fake_patch(path, body):
        seen["patch"] = body
        return {"id": "s1", "title": "t", "status": "backlog"}

    async def fake_get(path):
        return []

    async def fake_request(method, path, body):
        seen["req"] = (method, path, body)
        return {"id": "s1", "title": "t", "fulfilled_note": "n"}

    monkeypatch.setattr(mcp, "_post", fake_post)
    monkeypatch.setattr(mcp, "_patch", fake_patch)
    monkeypatch.setattr(mcp, "_get", fake_get)
    monkeypatch.setattr(mcp, "_request", fake_request)
    asyncio.run(mcp.create_story("t", asked_by="owner", done_when="live", asked_words="w"))
    assert seen["post"][1]["asked_by"] == "owner" and seen["post"][1]["done_when"] == "live"
    asyncio.run(mcp.update_story("s1", asked_by="owner"))
    assert seen["patch"] == {"asked_by": "owner"}
    asyncio.run(mcp.update_epic("e1", done_when="x"))
    assert seen["req"] == ("PATCH", "/epics/e1", {"done_when": "x"})
    asyncio.run(mcp.create_epic("E", asked_by="owner"))
    assert seen["req"][2]["asked_by"] == "owner"
    asyncio.run(mcp.fulfil_ask("n", story_id="s1"))
    assert seen["req"] == ("POST", "/stories/s1/fulfil_ask", {"note": "n"})
    asyncio.run(mcp.fulfil_ask("n", epic_id="e1"))
    assert seen["req"][1] == "/epics/e1/fulfil_ask"
    assert "exactly one" in asyncio.run(mcp.fulfil_ask("n"))


def test_rebuild_stories_keeps_ask_columns(tmp_path, monkeypatch):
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
                "spec_version, created_at, updated_at) VALUES ('legacy1', 'Old', '', '', "
                "'backlog', 'm', 0, '2024-01-01', '2024-01-01')"
            ))
    finally:
        eng.dispose()
    with TestClient(create_app(gateway=None)) as client:
        for col in ASK_COLS:
            assert col in legacy_schema.columns("stories")
        res = client.patch(f"{API}/legacy1", json={"asked_by": "owner", "done_when": "live"})
        assert res.status_code == 200, res.text
        client.patch(f"{API}/legacy1", json={"asked_by": "alice"})
        assert client.post(f"{API}/legacy1/fulfil_ask", json={"note": "ok"}).status_code == 200
        engine = client.app.state.engine
        with engine.begin() as sql:
            row = sql.execute(text(
                "SELECT asked_by, done_when, fulfilled_note FROM stories"
            )).one()
        assert tuple(row) == ("alice", "live", "ok")
