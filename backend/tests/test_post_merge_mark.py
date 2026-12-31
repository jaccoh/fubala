"""Post-merge check: the 'pending' mark on landed code stories."""

import inspect

import pytest
from db_rows import read_rows
from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_status,
)
from sqlmodel import Session, SQLModel, create_engine
from test_delivery_push import (
    ScriptedGW,
    _fake_gitea,
    _push_project,
    init_remote,
    init_repo,
)
from test_failed_lane import _as_legacy_failed, _fail_landing, _force_story_row, _shutdown

from app import post_merge, train
from app import runner as runner_module
from app.main import create_app
from app.models import Project, Story, StoryStatus
from app.routers import stories as stories_router


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mark.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _story(db, *, command="make check", merge_train=False, base_ref="abc", status=StoryStatus.DONE):
    project = Project(name="p", root="/tmp/p", post_merge_command=command, merge_train=merge_train)
    db.add(project)
    db.commit()
    story = Story(title="s", project_id=project.id, base_ref=base_ref, status=status)
    db.add(story)
    db.commit()
    return story


def _landing_publish(db, story):
    runner_module._landing_publish(db, story, None, {"from": StoryStatus.LANDING})


def _commit_and_publish(db, story):
    stories_router._commit_and_publish(db, story, "status", {"to": StoryStatus.DONE})


@pytest.mark.parametrize("publish", [_landing_publish, _commit_and_publish])
def test_landed_story_in_active_project_is_marked(db, publish):
    story = _story(db, status=StoryStatus.LANDING)
    story.status = StoryStatus.DONE
    publish(db, story)
    db.refresh(story)
    assert story.status == StoryStatus.DONE
    assert story.post_merge_state == "pending"


@pytest.mark.parametrize("publish", [_landing_publish, _commit_and_publish])
@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_ref": None},
        {"command": None},
        {"command": "   "},
        {"merge_train": True},
    ],
)
def test_story_stays_unmarked(db, publish, kwargs):
    story = _story(db, status=StoryStatus.LANDING, **kwargs)
    story.status = StoryStatus.DONE
    publish(db, story)
    db.refresh(story)
    assert story.post_merge_state is None


def test_not_done_is_not_marked(db):
    story = _story(db, status=StoryStatus.LANDING)
    _landing_publish(db, story)
    db.refresh(story)
    assert story.post_merge_state is None


def test_mark_rolls_back_with_the_status_and_never_commits(db):
    story = _story(db, status=StoryStatus.LANDING)
    story.status = StoryStatus.DONE
    post_merge.mark_pending(db, story)
    assert story.post_merge_state == "pending"
    db.rollback()
    db.refresh(story)
    assert story.status == StoryStatus.LANDING
    assert story.post_merge_state is None


def test_train_path_never_calls_mark_pending(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("train.py must not mark")

    monkeypatch.setattr(post_merge, "mark_pending", boom)
    assert "mark_pending" not in inspect.getsource(train)
    assert "post_merge" not in inspect.getsource(train)


@pytest.mark.usefixtures("stub_proof")
def test_reconcile_marks_a_self_healed_story(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pr_create_failures=99,
        pulls={
            7: {
                "merged": True,
                "mergeable": True,
                "state": "open",
                "merge_commit_sha": "abc123",
            }
        },
        compare_ahead=0,
    )
    db_path = tmp_path / "reconcile.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    try:
        use_script_fake(tmp_path, monkeypatch, ScriptedGW())
        with TestClient(create_app(gateway=ScriptedGW())) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "default_model": "echo/dev",
                    "project_root": repo,
                    "write_tools_enabled": True,
                },
            )
            pid = _push_project(client, repo, server, token_file)
            client.patch(f"/api/v1/projects/{pid}", json={"post_merge_command": "make check"})
            sid = _fail_landing(client, pid)
            failed = _as_legacy_failed(client, sid)
            _force_story_row(db_path, story_id=sid, pr_index=7)
            server.branches[f"fubala/{sid}"] = failed["pushed_sha"]
            wait_for_status(client, sid, ("done",))
            detail = client.get(f"/api/v1/stories/{sid}").json()
            assert any(e.get("kind") == "land_reconciled" for e in detail["events"])
            rows = read_rows(db_path, "SELECT post_merge_state FROM stories WHERE id=:i", i=sid)
            assert rows[0][0] == "pending"
    finally:
        _shutdown(server)
