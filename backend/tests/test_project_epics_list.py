"""Per-project epic list with counts and the rank route."""

from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_mcp_http import app_client, call, call_raw  # noqa: F401

from app.db import init_db
from app.main import create_app
from app.models import Epic, EpicProject, Project, Story, StoryStatus
from app.routers.projects import EPIC_COUNT_BUCKET
from app.settings_store import set_api_token

URL = "/api/v1/projects/pa/epics"


def _seed(engine):
    with Session(engine) as db:
        db.add(Project(id="pa", name="alpha", root="/tmp/x"))
        db.add(Project(id="pb", name="beta", root="/tmp/y"))
        db.add(Epic(id="m", title="Maint", state="active", is_maintenance=True))
        for key, state in (("e1", "active"), ("e2", "planned"), ("e3", "planned")):
            db.add(Epic(id=key, title=key.upper(), state=state))
        db.add(Epic(id="d", title="Done", status="done"))
        db.add(Epic(id="a", title="Arch", status="archived"))
        links = [("m", "pa", 9), ("e1", "pa", 1), ("e2", "pa", 2), ("e3", "pa", 3),
                 ("d", "pa", 1), ("a", "pa", 2), ("e1", "pb", 5), ("e3", "pb", 6)]
        for epic_id, project_id, rank in links:
            db.add(EpicProject(epic_id=epic_id, project_id=project_id, rank=rank))
        db.commit()


def _ids(c, headers=None):
    return [e["id"] for e in c.get(URL, headers=headers).json()["epics"]]


def test_order_maintenance_first_closed_last(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    d = c.get(URL).json()
    assert [e["id"] for e in d["epics"]] == ["m", "e1", "e2", "e3", "d", "a"]
    assert d["epics"][0]["rank"] == 0 and d["epics"][0]["is_maintenance"]
    assert d["active_count"] == 1 and d["next_planned"] == {"id": "e2", "title": "E2"}
    assert c.get("/api/v1/projects/nope/epics").status_code == 404


def test_counts_every_status_and_project_scope(app_client):  # noqa: F811
    c = app_client
    c.portal.call(c.app.state.story_runner.stop)  # no pickup may move a seeded status
    _seed(c.app.state.engine)
    with Session(c.app.state.engine) as db:
        for s in StoryStatus.ALL:
            db.add(Story(title=s, status=s, project_id="pa", epic_id="e1"))
        db.add(Story(title="other", status="done", project_id="pb", epic_id="e1"))
        db.commit()
    e1 = next(e for e in c.get(URL).json()["epics"] if e["id"] == "e1")
    assert e1["counts"] == {"total": 13, "done": 1, "in_flight": 6, "backlog": 4, "failed": 2}


def test_every_status_is_bucketed():
    assert set(StoryStatus.ALL) <= set(EPIC_COUNT_BUCKET)


def test_rank_moves_and_isolates_other_project(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    r = c.put(f"{URL}/e3/rank", json={"rank": 1})
    assert r.status_code == 200
    open_ = [e for e in r.json()["epics"] if not e["is_maintenance"] and e["status"] == "open"]
    assert [(e["id"], e["rank"]) for e in open_] == [("e3", 1), ("e1", 2), ("e2", 3)]
    with Session(c.app.state.engine) as db:
        b = db.exec(select(EpicProject).where(EpicProject.project_id == "pb")).all()
    assert {x.epic_id: x.rank for x in b} == {"e1": 5, "e3": 6}
    assert c.put(f"{URL}/e3/rank", json={"rank": 99}).json()["epics"][3]["id"] == "e3"
    assert c.put(f"{URL}/e3/rank", json={"rank": 0}).status_code == 422


def test_rank_errors(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    assert c.put(f"{URL}/m/rank", json={"rank": 1}).status_code == 409
    assert c.put(f"{URL}/d/rank", json={"rank": 1}).status_code == 409
    assert c.put("/api/v1/projects/pb/epics/e2/rank", json={"rank": 1}).status_code == 404


def test_agent_gets_403(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    _seed(app.state.engine)
    with TestClient(app) as c:
        agent = {"Authorization": "Bearer fubal_legacy"}
        r = c.post(
            "/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=agent
        )
        human = {"Authorization": f"Bearer {r.json()['token']}"}
        assert c.put(f"{URL}/e1/rank", json={"rank": 2}, headers=agent).status_code == 403
        assert c.put(f"{URL}/e1/rank", json={"rank": 2}, headers=human).status_code == 200


def test_mcp_tools(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    text = call(c, "list_project_epics", {"project_id": "pa"})
    assert "#1 [active] E1" in text and "total 0" in text
    d = call_raw(c, "rank_epic", {"project_id": "pa", "epic_id": "e3", "rank": 1})
    assert d["epics"][1]["id"] == "e3"


def _set_limit(engine, limit):
    with Session(engine) as db:
        p = db.get(Project, "pa")
        p.active_limit = limit
        db.add(p)
        db.commit()


def _add_stories(engine, *specs):
    with Session(engine) as db:
        for epic_id, project_id, status in specs:
            db.add(Story(title="s", status=status, project_id=project_id, epic_id=epic_id))
        db.commit()


def test_ready_to_close_and_next_planned(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    _set_limit(c.app.state.engine, 1)
    _add_stories(c.app.state.engine, ("e1", "pa", "done"), ("e1", "pa", "superseded"),
                 ("m", "pa", "done"))
    d = c.get(URL).json()
    by = {e["id"]: e for e in d["epics"]}
    assert by["e1"]["ready_to_close"] is True
    assert by["m"]["ready_to_close"] is False and by["d"]["ready_to_close"] is False
    assert d["next_planned"] == {"id": "e2", "title": "E2"}
    with Session(c.app.state.engine) as db:
        assert db.get(Epic, "e1").state == "active" and db.get(Epic, "e2").state == "planned"


def test_zero_stories_not_ready_and_limit_reached_no_next(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    _set_limit(c.app.state.engine, 1)
    d = c.get(URL).json()
    assert d["epics"][1]["ready_to_close"] is False
    assert d["next_planned"] is None
    _add_stories(c.app.state.engine, ("e1", "pa", "queued"))
    d = c.get(URL).json()
    assert d["epics"][1]["ready_to_close"] is False and d["next_planned"] is None


def test_other_linked_project_open_story_blocks_ready(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    _add_stories(c.app.state.engine, ("e1", "pa", "done"), ("e1", "pb", "queued"))
    e1 = next(e for e in c.get(URL).json()["epics"] if e["id"] == "e1")
    assert e1["ready_to_close"] is False


def test_mcp_ready_marker_and_offer(app_client):  # noqa: F811
    c = app_client
    _seed(c.app.state.engine)
    _add_stories(c.app.state.engine, ("e1", "pa", "done"))
    text = call(c, "list_project_epics", {"project_id": "pa"})
    assert "READY TO CLOSE" in text and "next planned: E2 (e2), offer for activation" in text
