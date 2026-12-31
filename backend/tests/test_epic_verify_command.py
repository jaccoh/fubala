"""Epic.verify_command: scoped verify for stories of a prototype epic."""

import json
from contextlib import asynccontextmanager

import anyio
import pytest
from sqlmodel import Session
from test_land_conflict_round import Env, git

from app import mcp_tools as mcp
from app import runner as runner_module
from app.config import Settings
from app.db import init_db, make_engine
from app.models import Epic, Project, Story
from app.runner import StoryRunner, resolve_verify_command

EPICS = "/api/v1/epics"


def _setup(tmp_path, *, target_branch, epic_command="sh scoped.sh", promote=False):
    engine = make_engine(Settings(database_path=tmp_path / "v.db"))
    init_db(engine)
    with Session(engine) as db:
        project = Project(name="p", root=str(tmp_path), verify_command="make test")
        epic = Epic(title="e", target_branch=target_branch, verify_command=epic_command)
        db.add(project)
        db.add(epic)
        db.commit()
        story = Story(
            title="s",
            project_id=project.id,
            epic_id=epic.id,
            promote_of_epic=epic.id if promote else None,
        )
        db.add(story)
        db.commit()
        return engine, project.id, story.id


def test_prototype_story_uses_the_epic_command(tmp_path):
    engine, pid, sid = _setup(tmp_path, target_branch="proto/x")
    with Session(engine) as db:
        assert resolve_verify_command(db, pid, sid)[0] == "sh scoped.sh"
        assert resolve_verify_command(db, pid)[0] == "make test"


def test_story_targeting_main_keeps_the_project_command(tmp_path):
    engine, pid, sid = _setup(tmp_path, target_branch=None)
    with Session(engine) as db:
        assert resolve_verify_command(db, pid, sid)[0] == "make test"


def test_promote_story_keeps_the_project_command(tmp_path):
    engine, pid, sid = _setup(tmp_path, target_branch="proto/x", promote=True)
    with Session(engine) as db:
        assert resolve_verify_command(db, pid, sid)[0] == "make test"


def test_blank_epic_command_keeps_the_project_command(tmp_path):
    engine, pid, sid = _setup(tmp_path, target_branch="proto/x", epic_command="  ")
    with Session(engine) as db:
        assert resolve_verify_command(db, pid, sid)[0] == "make test"


def test_conflict_round_verifies_with_the_epic_command(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    git(env.repo, "branch", "proto/x")
    with Session(env.engine) as db:
        epic = Epic(title="e", target_branch="proto/x", verify_command="sh scoped.sh")
        db.add(epic)
        db.commit()
        db.get(Story, env.sid).epic_id = epic.id
        db.commit()
    env.main_commit("b.txt", "b changed on main\n")
    env.conflict(["a.txt"])
    commands: list[str] = []

    @asynccontextmanager
    async def slot(self, story_id):
        yield

    def fake_verify(wt, command, timeout, *rest, **kw):
        commands.append(command)
        return 0, "ok"

    monkeypatch.setattr(StoryRunner, "_test_slot", slot)
    monkeypatch.setattr(runner_module, "_run_verify_command", fake_verify)
    env.run()
    assert commands == ["sh scoped.sh"]


@pytest.fixture
def via_client(client, monkeypatch):
    async def request(method, path, body=None, timeout=60):
        res = client.request(method, f"/api/v1{path}", json=body)
        mcp._check(method, path, res)
        return mcp._parse(res)

    monkeypatch.setattr(mcp, "_request", request)
    return client


@pytest.fixture
def one_project(client, tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    client.post("/api/v1/projects", json={"name": "alpha", "root": str(root)})


def test_rest_patch_sets_and_clears(client, one_project):
    epic = client.post(EPICS, json={"title": "e", "target_branch": "proto/x"}).json()
    assert epic["verify_command"] is None
    url = f"{EPICS}/{epic['id']}"
    assert client.patch(url, json={"verify_command": "  sh t.sh a "}).json()["verify_command"] == (
        "sh t.sh a"
    )
    assert client.patch(url, json={"title": "t"}).json()["verify_command"] == "sh t.sh a"
    assert client.patch(url, json={"verify_command": ""}).json()["verify_command"] is None
    client.patch(url, json={"verify_command": "x"})
    assert client.patch(url, json={"verify_command": None}).json()["verify_command"] is None
    assert client.patch(url, json={"verify_command": "x" * 2001}).status_code == 422


def test_mcp_update_epic_sets_and_clears(via_client, one_project):
    async def run():
        created = await mcp.create_epic("e", target_branch="proto/x", raw=True)
        epic_id = json.loads(created)["id"]
        set_ = await mcp.update_epic(epic_id, verify_command="sh t.sh a", raw=True)
        cleared = await mcp.update_epic(epic_id, verify_command="", raw=True)
        return set_, cleared

    set_, cleared = anyio.run(run)
    assert json.loads(set_)["verify_command"] == "sh t.sh a"
    assert json.loads(cleared)["verify_command"] is None


def test_conflict_round_full_scope_uses_the_epic_command(
    tmp_path, monkeypatch, land_calls
):
    from test_land_conflict_round import _fake_slot, _scope_env

    env = _scope_env(tmp_path, monkeypatch, "src/mod.py")
    git(env.repo, "branch", "proto/x")
    with Session(env.engine) as db:
        epic = Epic(title="e", target_branch="proto/x", verify_command="sh scoped.sh")
        db.add(epic)
        db.commit()
        db.get(Story, env.sid).epic_id = epic.id
        db.commit()
    commands = _fake_slot(monkeypatch, [0])
    env.run()
    assert commands == ["sh scoped.sh"]
    assert len(land_calls) == 1
