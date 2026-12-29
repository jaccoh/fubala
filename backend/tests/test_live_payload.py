"""Live D: story and project live payloads."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app import live
from app.models import Build, Project, Repo, Story, StoryStatus


@pytest.mark.parametrize(
    ("status", "landed", "live_at", "want"),
    [
        (StoryStatus.DONE, "a" * 40, datetime.now(UTC), "live"),
        (StoryStatus.DONE, "a" * 40, None, "not_live"),
        (StoryStatus.DONE, None, None, "unknown"),
        (StoryStatus.BACKLOG, "a" * 40, None, None),
    ],
)
def test_story_live_state(status, landed, live_at, want):
    story = Story(title="t", description="d", acceptance="a", status=status,
                  landed_sha=landed, live_at=live_at)
    assert live.story_live_state(story) == want


@pytest.mark.parametrize(
    ("status", "live_at", "kwargs", "want"),
    [
        (StoryStatus.DONE, None, {"proven_sha": "a" * 40}, "not_live"),
        (StoryStatus.DONE, None, {"is_live": True}, "live"),
        (StoryStatus.DONE, datetime.now(UTC), {"is_live": False}, "unknown"),
        (StoryStatus.DONE, datetime.now(UTC), {"is_live": None}, "live"),
        (StoryStatus.BACKLOG, None, {"proven_sha": "a" * 40, "is_live": False}, None),
    ],
)
def test_story_live_state_overrides(status, live_at, kwargs, want):
    story = Story(title="t", description="d", acceptance="a", status=status, live_at=live_at)
    assert live.story_live_state(story, **kwargs) == want


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        app = Repo(name="app", clone_url="x")
        lib = Repo(name="lib", clone_url="y")
        s.add(app)
        s.add(lib)
        s.commit()
        p = Project(name="p", root="/tmp/p", primary_repo_id=app.id,
                    extra_repo_ids=json.dumps([lib.id]))
        s.add(p)
        s.commit()
        now = datetime.now(UTC)
        for tag, age in (("T1", 2), ("T2", 1)):
            s.add(Build(project_id=p.id, repo="app", commit_sha=tag, image=f"reg/app:{tag}",
                        tag=tag, built_at=now - timedelta(hours=age)))
        s.commit()
        s.refresh(p)
        yield s, p


def test_project_live_newest_and_running(db):
    s, p = db
    p.live_check = json.dumps({
        "checked_at": "2026-01-01T00:00:00+00:00",
        "repos": {"app": {"status": "ok", "reason": None, "running_commits": ["T1"],
                          "running_image": "reg/app:T1"}},
    })
    out = live.project_live(s, p)
    row = out["repos"][0]
    assert row["repo"] == "app" and row["primary"] is True
    assert row["status"] == "ok"
    assert row["running_tag"] == "T1"
    assert row["newest_build"]["tag"] == "T2"


def test_project_live_never_checked(db):
    s, p = db
    out = live.project_live(s, p)
    lib = out["repos"][1]
    assert lib["status"] == "unknown"
    assert lib["reason"] == "live state not checked yet"
    assert lib["newest_build"] is None
    p.live_check = "{not json"
    assert live.project_live(s, p)["repos"][0]["status"] == "unknown"
