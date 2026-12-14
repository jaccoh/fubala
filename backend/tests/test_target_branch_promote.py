"""Prototype branches: POST /epics/{id}/promote files an unrefined story for the lead."""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_delivery_push import init_repo
from test_target_branch_sync_main import _client, _commit, _events, _git, _link_extra

from app import mcp_tools, review_trigger, train
from app import runner as runner_module
from app.db import init_db
from app.main import create_app
from app.models import (
    Epic,
    EpicProject,
    Project,
    Story,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
)
from app.routers import stories as stories_router
from app.settings_store import set_api_token
from app.target_branch import story_target_branch

TARGET = "proto/x"


def _repo_with_drift(tmp_path) -> tuple[str, str]:
    repo = init_repo(tmp_path)
    _commit(repo, "both.txt", "base\n", "base both")
    _git(repo, "checkout", "-q", "-b", TARGET)
    _commit(repo, "both.txt", "proto\n", "proto both")
    _commit(repo, "only-proto.txt", "p\n", "proto only")
    head = _git(repo, "rev-parse", TARGET)
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "both.txt", "main\n", "main both")
    _commit(repo, "only-main.txt", "m\n", "main only")
    return repo, head


def _seed(engine, repo: str, target: str | None = TARGET, coordinator: str | None = "lead"):
    with Session(engine) as db:
        db.add(Project(id="p1", name="p", root=repo, coordinator=coordinator))
        db.add(Epic(id="e1", title="Proto epic", target_branch=target))
        db.add(EpicProject(epic_id="e1", project_id="p1", rank=0))
        db.add(Story(id="done1", title="Done thing", status=StoryStatus.DONE, epic_id="e1",
                     project_id="p1"))
        db.commit()


def _promote_stories(engine) -> list[Story]:
    with Session(engine) as db:
        return list(db.exec(select(Story).where(Story.promote_of_epic == "e1")).all())


def _branch_exists(repo: str) -> bool:
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", "--quiet", TARGET]
    ).returncode == 0


def _check_story(engine, story: Story, head: str):
    with Session(engine) as db:
        assert story.status == StoryStatus.UNREFINED
        assert story.filed_by == "owner"
        assert story.epic_id != "e1"
        epic = db.get(Epic, story.epic_id)
        assert epic.is_maintenance
        assert story_target_branch(db, story) is None
    d = story.description
    for needle in (
        "e1", "Proto epic", TARGET, head, "done1", "Done thing",
        "only-proto.txt", "main only", "- both.txt",
    ):
        assert needle in d, needle
    assert "- only-main.txt" not in d.split("Files changed on both sides:")[1]


def test_rest_files_one_story_second_is_refused_until_decline(tmp_path, monkeypatch):
    repo, head = _repo_with_drift(tmp_path)
    with _client(tmp_path, monkeypatch) as c:
        engine = c.app.state.engine
        _seed(engine, repo)
        r = c.post("/api/v1/epics/e1/promote", json={"by": "owner"})
        assert r.status_code == 200, r.text
        assert r.json()["promote_of_epic"] == "e1"
        stories = _promote_stories(engine)
        assert len(stories) == 1 and stories[0].id == r.json()["id"]
        _check_story(engine, stories[0], head)
        assert len(_events(engine, "promote_filed")) == 1
        again = c.post("/api/v1/epics/e1/promote", json={"by": "owner"})
        assert again.status_code == 409 and stories[0].id in again.json()["detail"]
        # a decline reopens the way; the epic and the branch stay
        assert c.post(
            f"/api/v1/stories/{stories[0].id}/decline", json={"by": "lead", "reason": "no"}
        ).status_code == 200
        with Session(engine) as db:
            assert db.get(Epic, "e1").status == "open"
        assert _branch_exists(repo)
        assert c.post("/api/v1/epics/e1/promote", json={"by": "owner"}).status_code == 200
        assert len(_promote_stories(engine)) == 2


def test_mcp_files_one_unrefined_story(tmp_path, monkeypatch, client):
    repo, head = _repo_with_drift(tmp_path)
    engine = client.app.state.engine
    _seed(engine, repo)
    out = asyncio.run(mcp_tools.promote_epic("e1", "owner", raw=True))
    assert json.loads(out)["promote_of_epic"] == "e1", out
    stories = _promote_stories(engine)
    assert len(stories) == 1
    _check_story(engine, stories[0], head)


def test_no_target_branch_and_no_coordinator_are_409(tmp_path, monkeypatch):
    repo, _ = _repo_with_drift(tmp_path)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, target=None)
        assert c.post("/api/v1/epics/e1/promote", json={"by": "o"}).status_code == 409
        assert c.post("/api/v1/epics/nope/promote", json={"by": "o"}).status_code == 404
        with Session(c.app.state.engine) as db:
            db.get(Epic, "e1").target_branch = TARGET
            db.get(Project, "p1").coordinator = ""
            db.commit()
        r = c.post("/api/v1/epics/e1/promote", json={"by": "o"})
        assert r.status_code == 409 and "coordinator" in r.json()["detail"]
    assert _promote_stories(c.app.state.engine) == []


def test_writable_extra_repo_is_409(tmp_path, monkeypatch):
    repo, _ = _repo_with_drift(tmp_path)
    with _client(tmp_path, monkeypatch) as c:
        engine = c.app.state.engine
        _seed(engine, repo)
        _link_extra(engine, True)
        r = c.post("/api/v1/epics/e1/promote", json={"by": "owner"})
        assert r.status_code == 409
        assert r.json()["detail"] == (
            "prototype branches do not support writable extra repos (extra-w)"
        )
        assert _promote_stories(engine) == []
        assert _events(engine, "promote_filed") == []


def test_agent_is_forbidden(tmp_path, monkeypatch):
    repo, _ = _repo_with_drift(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    _seed(app.state.engine, repo)
    with TestClient(app) as c:
        agent = {"Authorization": "Bearer fubal_legacy"}
        r = c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=agent)
        human = {"Authorization": f"Bearer {r.json()['token']}"}
        body = {"by": "o"}
        assert c.post("/api/v1/epics/e1/promote", json=body, headers=agent).status_code == 403
        assert c.post("/api/v1/epics/e1/promote", json=body, headers=human).status_code == 200


def test_no_approve_route_and_no_create_pull():
    import inspect

    from app.routers import epics

    paths = {getattr(r, "path", "") for r in epics.router.routes}
    assert not any("promote" in p and "approve" in p for p in paths)
    assert "create_pull" not in inspect.getsource(epics.promote_epic)


# -- DONE paths ---------------------------------------------------------------


def _promote_story(engine) -> str:
    with Session(engine) as db:
        story = Story(
            title="promote", status=StoryStatus.LANDING, project_id="p1", base_ref="abc",
            promote_of_epic="e1", filed_by="owner", pushed_sha="def",
        )
        db.add(story)
        db.commit()
        return story.id


def _assert_promoted(engine, repo: str, head: str):
    with Session(engine) as db:
        assert db.get(Epic, "e1").status == "done"
    assert not _branch_exists(repo)
    assert len(_events(engine, "promote_done")) == 1
    assert _events(engine, "promote_branch_deleted")[0]["tip_sha"] == head


def _env(tmp_path, monkeypatch):
    repo, head = _repo_with_drift(tmp_path)
    monkeypatch.setattr(review_trigger, "mark_dirty", lambda *a: None)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "d.db"))
    app = create_app()
    init_db(app.state.engine)
    _seed(app.state.engine, repo)
    return app.state.engine, repo, head


@pytest.mark.parametrize("path", ["commit_and_publish", "landing_publish"])
def test_done_closes_epic_and_deletes_branch(tmp_path, monkeypatch, path):
    engine, repo, head = _env(tmp_path, monkeypatch)
    sid = _promote_story(engine)
    with Session(engine) as db:
        story = db.get(Story, sid)
        story.status = StoryStatus.DONE
        if path == "commit_and_publish":
            stories_router._commit_and_publish(db, story, "status", {"to": StoryStatus.DONE})
        else:
            runner_module._landing_publish(db, story, None, {"from": StoryStatus.LANDING})
    _assert_promoted(engine, repo, head)


def test_train_done_closes_epic_and_deletes_branch(tmp_path, monkeypatch):
    engine, repo, head = _env(tmp_path, monkeypatch)
    sid = _promote_story(engine)
    monkeypatch.setattr(train, "_fetch_origin", lambda root: None)
    monkeypatch.setattr(train, "_member_landed", lambda *a: (True, ""))
    with Session(engine) as db:
        batch = TrainBatch(
            project_id="p1", state=TrainBatchState.OPEN, story_ids=json.dumps([sid])
        )
        db.add(batch)
        db.commit()
        story = db.get(Story, sid)
        story.train_batch_id = batch.id
        db.add(story)
        db.commit()
        train._land_batch(db, db.get(Project, "p1"), batch)
        assert db.get(Story, sid).status == StoryStatus.DONE
    _assert_promoted(engine, repo, head)
