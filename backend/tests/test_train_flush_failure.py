"""A batch that fails before it has a PR records why and returns its members."""

import asyncio

from headless_helpers import wait_for_condition

from tests.test_merge_train import (
    Train,
    _close_clients,
    _fake_train_gitea,
    _make_train,
    _run_story,
    _stop_server,
)


def _fail_and_check(t, client, sid) -> dict:
    from app import mcp_tools
    from app import train as train_module

    train_module.TRAIN_HOLD_FORMING = False
    wait_for_condition(
        lambda: any(b["state"] == "red" for b in t.batches()), what="the red batch"
    )
    batch = next(b for b in t.batches() if b["state"] == "red")
    assert batch["error"], batch
    assert batch["members"] == []
    story = t.story(sid)
    assert story["status"] == "human_review"
    assert batch["error"] in story["error"]
    assert any(
        n.get("merge_train") and n.get("reason") == batch["error"]
        for n in story["_notes"]
    ), story["_notes"]

    async def fake_call(*a, **k):
        return t.batches(), None

    async def fake_get(*a, **k):
        return []

    mcp_tools._call, real_call = fake_call, mcp_tools._call
    mcp_tools._get, real_get = fake_get, mcp_tools._get
    try:
        text = asyncio.run(mcp_tools.get_project_train(t.project_id))
    finally:
        mcp_tools._call, mcp_tools._get = real_call, real_get
    assert "error " in text and batch["error"][:40] in text
    return batch


def test_failed_pr_create_returns_members_to_the_gate(tmp_path, monkeypatch):
    from app import pr as pr_module
    from app.forge_errors import PullRequestError

    def boom(*a, **k):
        raise PullRequestError("HTTP 500 creating the pull request")

    monkeypatch.setattr(pr_module, "create_pull", boom)
    server = _fake_train_gitea()
    client = None
    try:
        client, project, _repo, _bare = _make_train(tmp_path, monkeypatch, server)
        t = Train(client, server, project["id"])
        sid = _run_story(client, project["id"])
        batch = _fail_and_check(t, client, sid)
        assert "PR create failed" in batch["error"]
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)


def test_failed_branch_build_returns_members_to_the_gate(tmp_path, monkeypatch):
    from app import train as train_module
    from app.workspaces import WorkspaceError

    real_git = train_module._git

    def git(cwd, *args, **kw):
        if args and args[0] == "push" and "--force" in args:
            raise WorkspaceError("push rejected")
        return real_git(cwd, *args, **kw)

    monkeypatch.setattr(train_module, "_git", git)
    server = _fake_train_gitea()
    client = None
    try:
        client, project, _repo, _bare = _make_train(tmp_path, monkeypatch, server)
        t = Train(client, server, project["id"])
        sid = _run_story(client, project["id"])
        batch = _fail_and_check(t, client, sid)
        assert "could not be built" in batch["error"]
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)


def test_landing_story_pointing_at_a_memberless_red_batch_is_bounced(
    tmp_path, monkeypatch
):
    from sqlmodel import create_engine

    from app import train as train_module
    from app.db import init_db, session_scope
    from app.models import Project, Story, StoryStatus, TrainBatch

    engine = create_engine(
        f"sqlite:///{tmp_path / 'orphan.db'}",
        connect_args={"check_same_thread": False},
    )
    init_db(engine)
    with session_scope(engine) as db:
        db.add(Project(id="p1", name="p", root=str(tmp_path), merge_train=True))
        db.add(
            Story(
                id="s1",
                title="s",
                project_id="p1",
                status=StoryStatus.LANDING,
                train_batch_id="b1",
            )
        )
        db.add(TrainBatch(id="b1", project_id="p1", state="red", story_ids="[]"))
    monkeypatch.setattr(train_module, "train_ready", lambda project: True)
    with session_scope(engine) as db:
        train_module.train_tick(db)
    with session_scope(engine) as db:
        story = db.get(Story, "s1")
        batch = db.get(TrainBatch, "b1")
        assert story.status == StoryStatus.HUMAN_REVIEW
        assert story.train_batch_id is None
        assert "batch b1 went red without holding this story" in story.error
        assert batch.error == "batch b1 went red without holding this story"
