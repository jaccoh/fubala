"""Land poller: a merge refused as a conflict, on a forge that reports no
mergeable flag, reaches the conflict gate. mergeable None alone never does."""

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app import forge as forge_mod
from app import pr, runner
from app.models import Project, ProjectDelivery, Story, StoryStatus

SHA = "abc123"


class _Forge:
    supports_land_job_off = False

    def __init__(self, mergeable, merge_error=None, status="success"):
        self.status = status
        self.mergeable = mergeable
        self.merge_error = merge_error
        self.merges = 0

    def ci_paths(self):
        return (".gitea/",)

    def get_pull(self, *a, **k):
        return {
            "merged": False,
            "mergeable": self.mergeable,
            "state": "open",
            "head_sha": SHA,
        }

    def combined_status(self, *a, **k):
        return self.status

    def pull_files(self, *a, **k):
        return []

    def branch_head(self, *a, **k):
        return None

    def compare_merge_base(self, *a, **k):
        return None

    def expired_build_policies(self, *a, **k):
        return []

    def update_branch(self, *a, **k):
        raise pr.PullRequestUpToDateError("up to date")

    def merge_pull(self, *a, **k):
        self.merges += 1
        if self.merge_error:
            raise self.merge_error


@pytest.fixture
def landing(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("tok\n")
    engine = create_engine(f"sqlite:///{tmp_path / 'c.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
    with Session(engine) as db:
        project = Project(
            name="p", root=str(tmp_path), delivery=ProjectDelivery.PUSH,
            pr_api_base="https://forge.example", pr_repo="o/r", pr_base_branch="main",
            pr_token_file=str(token),
        )
        db.add(project)
        db.commit()
        story = Story(
            title="t", status=StoryStatus.LANDING, project_id=project.id, pr_index=7,
            pr_url="https://x/7", pushed_sha=SHA,
        )
        db.add(story)
        db.commit()
        yield db, story


def _poll(db, story, forge, monkeypatch, times=2):
    monkeypatch.setattr(forge_mod, "forge_for", lambda project: forge)
    for _ in range(times):
        runner._watch_one_landing(db, story)


def _conflict():
    err = pr.PullRequestConflictError("conflict")
    err.http_status = 409
    err.body = ""
    return err


@pytest.mark.usefixtures("stub_proof")
def test_none_mergeable_conflict_starts_conflict_round(landing, monkeypatch):
    db, story = landing
    rounds = []
    monkeypatch.setattr(
        runner, "start_conflict_round", lambda *a, **k: rounds.append(a) or True
    )
    forge = _Forge(None, _conflict())
    _poll(db, story, forge, monkeypatch)
    assert len(rounds) == 1
    assert story.status == StoryStatus.LANDING


@pytest.mark.usefixtures("stub_proof")
def test_none_mergeable_conflict_without_round_is_human_review(landing, monkeypatch):
    db, story = landing
    monkeypatch.setattr(runner, "start_conflict_round", lambda *a, **k: False)
    _poll(db, story, _Forge(None, _conflict()), monkeypatch)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == "land failed: merge conflict"


@pytest.mark.usefixtures("stub_proof")
def test_none_mergeable_successful_merge_is_done(landing, monkeypatch):
    db, story = landing
    _poll(db, story, _Forge(None), monkeypatch)
    assert story.status == StoryStatus.DONE


def test_bool_mergeable_keeps_its_verdict_for_conflict_error(landing, monkeypatch):
    db, story = landing
    rounds = []
    monkeypatch.setattr(
        runner, "start_conflict_round", lambda *a, **k: rounds.append(a) or True
    )
    _poll(db, story, _Forge(True, _conflict()), monkeypatch, times=1)
    assert rounds == []
    assert story.error != "land failed: merge conflict"


def test_mergeable_false_stamps_then_gates_after_dwell(landing, monkeypatch):
    db, story = landing
    rounds = []
    monkeypatch.setattr(
        runner, "start_conflict_round", lambda *a, **k: rounds.append(a) or True
    )
    monkeypatch.setattr(runner, "LAND_CONFLICT_MIN_DWELL", 0.0)
    forge = _Forge(False, status="pending")
    _poll(db, story, forge, monkeypatch, times=1)
    assert story.status == StoryStatus.LANDING
    assert story.land_state.startswith(runner._LAND_CONFLICT)
    assert rounds == []
    _poll(db, story, forge, monkeypatch, times=1)
    assert len(rounds) == 1


def test_none_mergeable_without_merge_error_never_stamps(landing, monkeypatch):
    db, story = landing
    rounds = []
    monkeypatch.setattr(
        runner, "start_conflict_round", lambda *a, **k: rounds.append(a) or True
    )
    forge = _Forge(None, status="pending")
    _poll(db, story, forge, monkeypatch, times=3)
    assert rounds == []
    assert not (story.land_state or "").startswith(runner._LAND_CONFLICT)
    assert story.status == StoryStatus.LANDING
