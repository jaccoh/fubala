"""Prototype landings: no post-merge check, no review cycle."""

import json

import pytest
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

from app import post_merge, review_trigger, train
from app import runner as runner_module
from app.main import create_app
from app.models import Epic, Project, Story, StoryStatus, TrainBatch, TrainBatchState
from app.routers import stories as stories_router


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'target.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


@pytest.fixture
def dirty(monkeypatch):
    calls = []
    monkeypatch.setattr(review_trigger, "mark_dirty", calls.append)
    return calls


def _story(db, *, target=None, status=StoryStatus.LANDING):
    project = Project(name="p", root="/tmp/p", post_merge_command="make check", merge_train=False)
    db.add(project)
    db.commit()
    epic_id = None
    if target:
        epic = Epic(title="e", target_branch=target)
        db.add(epic)
        db.commit()
        epic_id = epic.id
    story = Story(
        title="s", project_id=project.id, base_ref="abc", status=status, epic_id=epic_id
    )
    db.add(story)
    db.commit()
    return story


def _landing_publish(db, story):
    runner_module._landing_publish(db, story, None, {"from": StoryStatus.LANDING})


def _commit_and_publish(db, story):
    stories_router._commit_and_publish(db, story, "status", {"to": StoryStatus.DONE})


@pytest.mark.parametrize("publish", [_landing_publish, _commit_and_publish])
def test_target_story_done_sets_no_mark_and_no_dirty(db, dirty, publish):
    story = _story(db, target="proto/x")
    story.status = StoryStatus.DONE
    publish(db, story)
    db.refresh(story)
    assert story.status == StoryStatus.DONE
    assert story.post_merge_state is None
    assert dirty == []


@pytest.mark.parametrize("publish", [_landing_publish, _commit_and_publish])
def test_default_branch_story_done_is_marked_and_dirty(db, dirty, publish):
    story = _story(db)
    story.status = StoryStatus.DONE
    publish(db, story)
    db.refresh(story)
    assert story.post_merge_state == "pending"
    assert dirty == [story.project_id]


def test_mark_pending_is_a_noop_on_a_target_story(db):
    story = _story(db, target="proto/x")
    story.status = StoryStatus.DONE
    post_merge.mark_pending(db, story)
    assert story.post_merge_state is None


@pytest.mark.parametrize(
    "target,expected_dirty", [("proto/x", False), (None, True)]
)
@pytest.mark.usefixtures("stub_proof")
def test_merged_batch_dirty_only_without_target(db, dirty, monkeypatch, target, expected_dirty):
    story = _story(db, target=target)
    story.pushed_sha = "def"
    batch = TrainBatch(
        project_id=story.project_id,
        state=TrainBatchState.OPEN,
        target_branch=target,
        story_ids=json.dumps([story.id]),
    )
    db.add(batch)
    db.commit()
    story.train_batch_id = batch.id
    db.add(story)
    db.commit()
    monkeypatch.setattr(train, "_fetch_origin", lambda root: None)
    monkeypatch.setattr(train, "_publish_story", lambda db, story: None)
    train._land_batch(db, db.get(Project, story.project_id), batch)
    db.refresh(story)
    assert story.status == StoryStatus.DONE
    assert dirty == ([] if not expected_dirty else [story.project_id])


@pytest.mark.usefixtures("stub_proof")
def test_reconcile_of_a_target_story_sets_no_mark_and_no_dirty(tmp_path, monkeypatch):
    dirty = []
    monkeypatch.setattr(review_trigger, "mark_dirty", dirty.append)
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
            with Session(client.app.state.engine) as s:
                epic = Epic(title="e", target_branch="proto/x")
                s.add(epic)
                s.commit()
                epic_id = epic.id
            _force_story_row(db_path, story_id=sid, pr_index=7, epic_id=epic_id)
            server.branches[f"fubala/{sid}"] = failed["pushed_sha"]
            wait_for_status(client, sid, ("done",))
            detail = client.get(f"/api/v1/stories/{sid}").json()
            assert any(e.get("kind") == "land_reconciled" for e in detail["events"])
            with Session(client.app.state.engine) as s:
                assert s.get(Story, sid).post_merge_state is None
            assert pid not in dirty
    finally:
        _shutdown(server)
