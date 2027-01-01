"""The project-root and configured-target rules of app.target_branch."""

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import Epic, Project, ProjectDelivery, Story
from app.settings_store import save_settings
from app.target_branch import configured_target, project_root_or_default


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_project_root_wins(db):
    assert project_root_or_default(db, Project(name="p", root="/srv/p")) == "/srv/p"


@pytest.mark.parametrize("project", [Project(name="p", root=""), None])
def test_project_root_falls_back_to_setting(db, project):
    save_settings(db.get_bind(), {"project_root": "/srv/default"})
    assert project_root_or_default(db, project) == "/srv/default"


def test_epic_target_wins_over_push_base(db):
    epic = Epic(title="e", target_branch="proto/x")
    db.add(epic)
    db.commit()
    project = Project(name="p", delivery=ProjectDelivery.PUSH, pr_base_branch="trunk")
    story = Story(title="s", epic_id=epic.id)
    assert configured_target(db, story, project) == "proto/x"


def test_push_delivery_returns_pr_base_branch(db):
    project = Project(name="p", delivery=ProjectDelivery.PUSH, pr_base_branch="trunk")
    assert configured_target(db, Story(title="s"), project) == "trunk"


def test_merge_delivery_has_no_configured_target(db):
    project = Project(name="p", delivery=ProjectDelivery.MERGE, pr_base_branch="trunk")
    assert not configured_target(db, Story(title="s"), project)
