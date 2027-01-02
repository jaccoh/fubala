"""A batch that fails before it has a PR records why and returns its members."""

import asyncio
import json

import pytest
from finish_guard_helpers import git
from headless_helpers import wait_for_condition

from app import train, workspaces
from app.db import session_scope
from app.models import Project, Story, StoryStatus, TrainBatch, TrainBatchState
from tests.test_finish_guard import quiet, train_member  # noqa: F401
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


# ---- a ref git cannot resolve ------------------------------------------------


class _Forge:
    def __init__(self):
        self.pulls = []

    def create_pull(self, **kw):
        self.pulls.append(kw)
        return "http://forge/pulls/1", 1

    def public_pr_url(self, html_url, **kw):
        return html_url


@pytest.fixture
def flush_world(
    quiet,  # noqa: F811
    idle_scheduler,
    guard_client,
    guard_world,
    tmp_path,
    monkeypatch,
):
    """A forming batch of one landing story: (flush, check, root, bare, sid, bid, forge)."""
    root, bare = guard_world
    forge = _Forge()
    monkeypatch.setattr(train, "forge_for", lambda project: forge)
    pid, sid, bid = train_member(guard_client, root, extra=False)
    engine = guard_client.app.state.engine
    token = tmp_path / "token"
    token.write_text("t\n")
    with session_scope(engine) as db:
        db.get(Project, pid).pr_token_file = str(token)

    def flush():
        with session_scope(engine) as db:
            train._flush(db, db.get(Project, pid), db.get(TrainBatch, bid))

    def check(fn):
        with session_scope(engine) as db:
            fn(db.get(Story, sid), db.get(TrainBatch, bid))

    return flush, check, root, bare, sid, bid, forge


def _fail_once(monkeypatch, ref: str) -> list:
    """The next git resolve of `ref` fails; the returned list records it."""
    real_git = workspaces._git
    fired: list = []

    def flaky(project_root, *args, **kw):
        if (
            not fired
            and args[0] in ("rev-parse", "for-each-ref")
            and args[-1].removesuffix("^{commit}") == ref
        ):
            fired.append(args)
            raise workspaces.WorkspaceError("git failed: forced")
        return real_git(project_root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", flaky)
    return fired


def _assert_nothing_changed(check, root, bare, sid, bid, forge):
    def unchanged(story, batch):
        assert batch.state == TrainBatchState.FORMING
        assert json.loads(batch.story_ids) == [sid]
        assert story.status == StoryStatus.LANDING
        assert story.train_batch_id == bid

    assert git(bare, "branch", "--list", "train/*") == ""
    assert forge.pulls == []
    assert not train._batch_worktree(str(root), bid).exists()
    check(unchanged)


def test_failed_member_resolve_waits_then_merges_the_checked_sha(
    flush_world, monkeypatch
):
    flush, check, root, bare, sid, bid, forge = flush_world
    checked = git(root, "rev-parse", f"fubala/{sid}")
    fired = _fail_once(monkeypatch, workspaces.tracking(f"fubala/{sid}"))
    flush()
    assert fired
    _assert_nothing_changed(check, root, bare, sid, bid, forge)

    flush()
    assert len(forge.pulls) == 1
    head = f"refs/heads/{train._batch_branch(bid)}"
    assert git(bare, "rev-parse", f"{head}^2") == checked


def test_failed_base_resolve_changes_nothing(flush_world, monkeypatch):
    flush, check, root, bare, sid, bid, forge = flush_world
    fired = _fail_once(monkeypatch, workspaces.tracking("main"))
    flush()
    assert fired
    _assert_nothing_changed(check, root, bare, sid, bid, forge)


def _delete_branch(root, bare, branch: str) -> None:
    git(bare, "update-ref", "-d", f"refs/heads/{branch}")
    git(root, "update-ref", "-d", workspaces.tracking(branch))


def test_missing_member_branch_starts_a_conflict_round(flush_world):
    flush, check, root, bare, sid, _bid, forge = flush_world
    _delete_branch(root, bare, f"fubala/{sid}")
    flush()

    def bounced(story, batch):
        assert story.status == StoryStatus.LANDING
        assert story.land_state == "conflict_round:1"
        assert story.train_batch_id is None
        assert batch.state == TrainBatchState.RED
        assert batch.error == "no member merged (conflict round or bounce)"

    check(bounced)
    assert forge.pulls == []


def test_absent_base_fails_the_batch(flush_world):
    flush, check, root, bare, _sid, _bid, forge = flush_world
    _delete_branch(root, bare, "main")
    flush()

    def failed(story, batch):
        assert batch.state == TrainBatchState.RED
        assert "batch could not be built" in batch.error
        assert story.status == StoryStatus.HUMAN_REVIEW

    check(failed)
    assert forge.pulls == []


def test_failed_batch_is_never_committed_red_with_members(flush_world, monkeypatch):
    from app.forge_errors import PullRequestError

    flush, _check, _root, _bare, _sid, bid, forge = flush_world

    def boom(**kw):
        raise PullRequestError("HTTP 500 creating the pull request")

    monkeypatch.setattr(forge, "create_pull", boom)
    real_publish = train._publish_story
    seen: list = []

    def publish(db, story):
        real_publish(db, story)  # commits: what another session reads now
        with session_scope(db.get_bind()) as other:
            batch = other.get(TrainBatch, bid)
            seen.append((batch.state, json.loads(batch.story_ids)))

    monkeypatch.setattr(train, "_publish_story", publish)
    flush()
    assert seen == [(TrainBatchState.RED, [])]
