"""Epic.target_branch: validation, lock once started, output on every surface."""

import json

import anyio
import pytest
from sqlmodel import Session

from app import mcp_tools as mcp
from app.models import EpicProject, Project, Repo, Story, StoryStatus

EPICS = "/api/v1/epics"
STORIES = "/api/v1/stories"


@pytest.fixture(autouse=True)
def _one_project(client, tmp_path):
    """Epic create needs exactly one project to default to."""
    root = tmp_path / "proj"
    root.mkdir()
    client.post("/api/v1/projects", json={"name": "alpha", "root": str(root)})


@pytest.fixture
def via_client(client, monkeypatch):
    """Route the MCP tool functions through the TestClient."""

    async def request(method, path, body=None, timeout=60):
        res = client.request(method, f"/api/v1{path}", json=body)
        mcp._check(method, path, res)
        return mcp._parse(res)

    monkeypatch.setattr(mcp, "_request", request)
    return client


def _epic(client, **body):
    return client.post(EPICS, json={"title": "e", **body})


def _start(client, story_id):
    with Session(client.app.state.engine) as db:
        db.get(Story, story_id).base_ref = "abc123"
        db.commit()


def test_rest_create_and_patch_round_trip(client):
    epic = _epic(client, target_branch="proto/x").json()
    assert epic["target_branch"] == "proto/x"
    plain = _epic(client).json()
    assert plain["target_branch"] is None
    patched = client.patch(f"{EPICS}/{plain['id']}", json={"target_branch": "proto/x"}).json()
    assert patched["target_branch"] == "proto/x"
    cleared = client.patch(f"{EPICS}/{plain['id']}", json={"target_branch": None}).json()
    assert cleared["target_branch"] is None
    untouched = client.patch(f"{EPICS}/{epic['id']}", json={"title": "t"}).json()
    assert untouched["target_branch"] == "proto/x"
    assert {e["id"]: e["target_branch"] for e in client.get(EPICS).json()}[epic["id"]] == "proto/x"


def test_mcp_create_and_update(via_client):
    async def run():
        created = await mcp.create_epic("e", target_branch="proto/x", raw=True)
        epic_id = json.loads(created)["id"]
        updated = await mcp.update_epic(epic_id, target_branch="proto/y")
        listed = await mcp.list_epics()
        return created, updated, listed

    created, updated, listed = anyio.run(run)
    assert '"target_branch": "proto/x"' in created
    assert "[target proto/y]" in updated
    assert "[target proto/y]" in listed


@pytest.mark.parametrize("name", ["feature/x", "proto/X", "proto/a..b", "proto/", "proto/a.lock"])
def test_invalid_names_are_422(client, name):
    assert _epic(client, target_branch=name).status_code == 422
    epic = _epic(client).json()
    assert client.patch(f"{EPICS}/{epic['id']}", json={"target_branch": name}).status_code == 422


def test_linked_repo_default_branch_is_422(client):
    epic = _epic(client).json()
    with Session(client.app.state.engine) as db:
        repo = Repo(name="r", clone_url="x", default_branch="proto/main")
        db.add(repo)
        db.flush()
        project = Project(name="p", root="/tmp/p", primary_repo_id=repo.id)
        db.add(project)
        db.flush()
        db.add(EpicProject(epic_id=epic["id"], project_id=project.id))
        db.commit()
    res = client.patch(f"{EPICS}/{epic['id']}", json={"target_branch": "proto/main"})
    assert res.status_code == 422


def test_locked_once_a_story_started(client):
    epic = _epic(client, target_branch="proto/x").json()
    story = client.post(STORIES, json={"title": "s", "epic_id": epic["id"]}).json()
    _start(client, story["id"])
    same = client.patch(f"{EPICS}/{epic['id']}", json={"target_branch": "proto/x"})
    assert same.status_code == 200
    changed = client.patch(f"{EPICS}/{epic['id']}", json={"target_branch": "proto/y"})
    assert changed.status_code == 409
    assert client.patch(f"{EPICS}/{epic['id']}", json={"target_branch": None}).status_code == 409


def test_moving_started_story_to_other_target_is_409(client):
    a = _epic(client, target_branch="proto/a").json()
    b = _epic(client, target_branch="proto/b").json()
    plain = _epic(client).json()
    story = client.post(STORIES, json={"title": "s", "epic_id": a["id"]}).json()
    unstarted = client.post(STORIES, json={"title": "u", "epic_id": a["id"]}).json()
    res = client.patch(f"{STORIES}/{unstarted['id']}", json={"epic_id": b["id"]})
    assert res.status_code == 200
    _start(client, story["id"])
    for target in (b, plain):
        res = client.patch(f"{STORIES}/{story['id']}", json={"epic_id": target["id"]})
        assert res.status_code == 409
    c = _epic(client, target_branch="proto/a").json()
    assert client.patch(f"{STORIES}/{story['id']}", json={"epic_id": c["id"]}).status_code == 200


def test_story_and_my_work_output(client):
    epic = _epic(client, target_branch="proto/x").json()
    story = client.post(STORIES, json={"title": "s", "epic_id": epic["id"]}).json()
    assert story["target_branch"] == "proto/x"
    assert client.get(f"{STORIES}/{story['id']}").json()["target_branch"] == "proto/x"
    listed = {s["id"]: s for s in client.get(STORIES).json()}
    assert listed[story["id"]]["target_branch"] == "proto/x"
    legacy = client.post(STORIES, json={"title": "l"}).json()
    assert client.get(f"{STORIES}/{legacy['id']}").json()["target_branch"] is None

    with Session(client.app.state.engine) as db:
        db.add(Project(id="pa", name="pa", root="/tmp/pa", coordinator="X"))
        db.add(
            Story(
                id="g1", title="g", project_id="pa", epic_id=epic["id"],
                status=StoryStatus.HUMAN_REVIEW,
            )
        )
        db.commit()
    items = client.get("/api/v1/my_work", params={"as": "X"}).json()["items"]
    assert [i["target_branch"] for i in items if i["story_id"] == "g1"] == ["proto/x"]
