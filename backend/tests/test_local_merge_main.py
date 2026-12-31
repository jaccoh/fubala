"""Local merge-main fallback for forges whose update_branch is unsupported."""

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app import forge, runner, workspaces

SID = "s1"
BRANCH = f"fubala/{SID}"


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit_file(clone, name, text, push_ref):
    (clone / name).write_text(text)
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", f"edit {name}")
    git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{push_ref}")


@pytest.fixture
def world(tmp_path, monkeypatch):
    for k, v in (("NAME", "t"), ("EMAIL", "t@t")):
        monkeypatch.setenv(f"GIT_AUTHOR_{k}", v)
        monkeypatch.setenv(f"GIT_COMMITTER_{k}", v)
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    root = tmp_path / "project"
    git(tmp_path, "clone", "-q", str(bare), str(root))
    git(root, "checkout", "-q", "-b", "main")
    commit_file(root, "a.txt", "a\n", "main")
    git(root, "branch", "-q", "--set-upstream-to=origin/main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "checkout", "-q", "-b", BRANCH)
    commit_file(other, "story.txt", "story\n", BRANCH)
    git(other, "checkout", "-q", "main")
    return SimpleNamespace(root=root, bare=bare, other=other)


def merge_commits(w):
    return git(w.bare, "rev-list", "--merges", BRANCH).splitlines()


def test_merged_pushes_a_merge_commit_once(world):
    commit_file(world.other, "b.txt", "b\n", "main")
    base = git(world.bare, "rev-parse", "main")
    status, sha, conflicts = workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert (status, conflicts) == ("merged", [])
    assert git(world.bare, "rev-parse", BRANCH) == sha
    assert base in git(world.bare, "rev-list", "--parents", "-n1", BRANCH).split()
    assert len(merge_commits(world)) == 1
    again = workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert again[0] == "up_to_date"
    assert len(merge_commits(world)) == 1


def test_up_to_date_commits_nothing(world):
    tip = git(world.bare, "rev-parse", BRANCH)
    assert workspaces.merge_base_into_story(str(world.root), SID, "main")[:2] == (
        "up_to_date",
        tip,
    )
    assert git(world.bare, "rev-parse", BRANCH) == tip


def test_conflict_aborts_and_pushes_nothing(world):
    commit_file(world.other, "story.txt", "base wins\n", "main")
    tip = git(world.bare, "rev-parse", BRANCH)
    status, _, conflicts = workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert (status, conflicts) == ("conflict", ["story.txt"])
    assert git(world.bare, "rev-parse", BRANCH) == tip
    wt = workspaces.worktree_path(str(world.root), SID)
    assert git(wt, "status", "--porcelain") == ""


def test_merge_made_but_never_pushed_is_pushed_without_a_second_merge(world):
    commit_file(world.other, "b.txt", "b\n", "main")
    wt = workspaces.restore_worktree(str(world.root), SID)
    git(wt, "fetch", "-q", "origin")
    git(wt, "merge", "--no-ff", "-q", "origin/main", "-m", "merge main")
    local = git(wt, "rev-parse", "HEAD")
    status, sha, _ = workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert (status, sha) == ("merged", local)
    assert git(world.bare, "rev-parse", BRANCH) == local
    assert len(merge_commits(world)) == 1


def test_half_done_merge_is_aborted(world):
    commit_file(world.other, "b.txt", "b\n", "main")
    commit_file(world.other, "story.txt", "base\n", "main")
    wt = workspaces.restore_worktree(str(world.root), SID)
    git(wt, "fetch", "-q", "origin")
    subprocess.run(["git", "-C", str(wt), "merge", "--no-ff", "origin/main"], capture_output=True)
    assert (wt / ".git").exists()
    status, _, conflicts = workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert (status, conflicts) == ("conflict", ["story.txt"])


def test_dirty_worktree_is_refused(world):
    commit_file(world.other, "b.txt", "b\n", "main")
    wt = workspaces.restore_worktree(str(world.root), SID)
    (wt / "story.txt").write_text("uncommitted\n")
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert (wt / "story.txt").read_text() == "uncommitted\n"


def test_rejected_push_raises_and_no_git_call_forces(world, monkeypatch):
    calls = []
    real = workspaces._git

    def spy(root, *args, **kw):
        calls.append(args)
        return real(root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", spy)
    commit_file(world.other, "b.txt", "b\n", "main")
    hook = world.bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.merge_base_into_story(str(world.root), SID, "main")
    hook.unlink()
    workspaces.merge_base_into_story(str(world.root), SID, "main")
    # the restore fetch's `+` refspec is a per-story tracking ref, not a force push
    flat = [a for call in calls if "fetch" not in call for a in call]
    assert "push" in flat
    assert not any(a.startswith("--force") or a == "-f" or a.startswith("+") for a in flat)


class NoUpdateForge:
    supports_land_job_off = True

    def update_branch(self, *args, **kwargs):
        raise forge.ForgeUnsupported("no update_branch")

    def push_env(self, api_base, token):
        return None


@pytest.fixture
def land(world, monkeypatch):
    monkeypatch.setattr(forge, "forge_for", lambda project: NoUpdateForge())
    db = MagicMock()
    db.get.return_value = None
    story = SimpleNamespace(id=SID, pr_index=3, epic_id=None, pushed_sha=None)
    project = SimpleNamespace(
        root=str(world.root), primary_repo_id=None, pr_api_base="", pr_repo="o/r"
    )
    return db, story, project


def notes(db):
    return [c.args[0].data for c in db.add.call_args_list if hasattr(c.args[0], "data")]


def test_land_paths_merge_locally(world, land):
    db, story, project = land
    commit_file(world.other, "b.txt", "b\n", "main")
    old_head = git(world.bare, "rev-parse", BRANCH)
    assert runner._update_branch_or_local_merge(db, story, project, "tok") == "merged"
    assert f'"head_from": "{old_head}"' in notes(db)[0]
    assert len(merge_commits(world)) == 1
    assert '"local_merge_main": "merged"' in notes(db)[0]
    # the pushed merge commit is the remote tip: pushed_sha follows it
    assert story.pushed_sha == git(world.bare, "rev-parse", BRANCH)
    # a repeat poll (after a restart) finds the base already in: no second merge
    with pytest.raises(forge.ForgeUnsupported):
        runner._update_branch_or_local_merge(db, story, project, "tok")
    assert len(merge_commits(world)) == 1


def test_not_behind_keeps_the_unsupported_path(world, land):
    db, story, project = land
    commit_file(world.other, "b.txt", "b\n", "main")
    with pytest.raises(forge.ForgeUnsupported):
        runner._update_branch_or_local_merge(db, story, project, "tok", local=False)
    assert merge_commits(world) == []


def test_conflict_is_reported_for_the_gate(world, land):
    db, story, project = land
    commit_file(world.other, "story.txt", "base wins\n", "main")
    tip = git(world.bare, "rev-parse", BRANCH)
    assert runner._update_branch_or_local_merge(db, story, project, "tok") == "conflict"
    assert git(world.bare, "rev-parse", BRANCH) == tip


def test_no_worktree_keeps_the_unsupported_path(world, land):
    db, story, project = land
    project.root = None
    with pytest.raises(forge.ForgeUnsupported):
        runner._update_branch_or_local_merge(db, story, project, "tok")


# ---- the three land sites ---------------------------------------------------

HEAD = "a" * 40


class _SiteForge(NoUpdateForge):
    def __init__(self, status):
        self.status = status
        self.calls = []

    def ci_paths(self):
        return ()

    def get_pull(self, *a, **k):
        return {"merged": False, "mergeable": True, "state": "open", "head_sha": HEAD}

    def combined_status(self, *a, **k):
        return self.status

    def status_description(self, *a, **k):
        return None

    def pull_files(self, *a, **k):
        return []

    def merge_pull(self, *a, **k):
        self.calls.append("merge_pull")

    def find_latest_workflow_run(self, *a, **k):
        return None


@pytest.fixture
def site(world, tmp_path, monkeypatch):
    from sqlmodel import Session, SQLModel, create_engine

    from app.models import Project, ProjectDelivery, Story, StoryStatus

    token = tmp_path / "token"
    token.write_text("tok\n")
    engine = create_engine(f"sqlite:///{tmp_path / 's.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
    monkeypatch.setattr(runner, "_land_behind", lambda *a, **k: (True, "b" * 40))
    monkeypatch.setattr(runner, "_land_race_detected", lambda *a, **k: (True, "b" * 40))
    with Session(engine) as db:
        project = Project(
            name="p", root=str(world.root), delivery=ProjectDelivery.PUSH,
            pr_api_base="http://x", pr_repo="o/r", pr_base_branch="main",
            pr_token_file=str(token),
        )
        db.add(project)
        db.commit()
        story = Story(
            id=SID, title="t", status=StoryStatus.LANDING, project_id=project.id,
            pr_index=3, pr_url="https://x/3",
            pushed_sha=git(world.bare, "rev-parse", BRANCH),
            approved_sha=HEAD,  # the head _SiteForge reports
        )
        db.add(story)
        db.commit()
        yield db, story


def _poll(db, story, fg, monkeypatch, times):
    monkeypatch.setattr(forge, "forge_for", lambda project: fg)
    for _ in range(times):
        runner._watch_one_landing(db, story)


def _local_notes(db, story):
    import json

    from sqlmodel import select

    from app.models import StoryEvent

    rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story.id)).all()
    return [json.loads(r.data) for r in rows if r.kind == "note" and "local_merge_main" in r.data]


@pytest.mark.parametrize(
    "status,polls", [("failure", 1), ("success", 2)], ids=["race", "green-unmerged"]
)
def test_poller_site_merges_and_keeps_landing(world, site, monkeypatch, status, polls):
    from app.models import StoryStatus

    db, story = site
    commit_file(world.other, "b.txt", "b\n", "main")
    base = git(world.bare, "rev-parse", "main")
    fg = _SiteForge(status)
    _poll(db, story, fg, monkeypatch, polls)
    assert story.status == StoryStatus.LANDING
    assert len(merge_commits(world)) == 1
    assert base in git(world.bare, "rev-list", "--parents", "-n1", BRANCH).split()
    assert [n["local_merge_main"] for n in _local_notes(db, story)] == ["merged"]
    assert fg.calls == []


@pytest.mark.parametrize(
    "status,polls", [("failure", 1), ("success", 2)], ids=["race", "green-unmerged"]
)
def test_poller_site_conflict_takes_the_gate(world, site, monkeypatch, status, polls):
    from app.models import StoryStatus

    db, story = site
    gates = []
    monkeypatch.setattr(
        runner, "_land_conflict_gate", lambda db, s, extra=None: gates.append(extra)
    )
    commit_file(world.other, "story.txt", "base wins\n", "main")
    tip = git(world.bare, "rev-parse", BRANCH)
    _poll(db, story, _SiteForge(status), monkeypatch, polls)
    assert len(gates) == 1
    assert git(world.bare, "rev-parse", BRANCH) == tip
    assert story.status == StoryStatus.LANDING


def test_retry_land_merges_then_takes_the_rerun_path(world, site, monkeypatch):
    from app.models import Project, StoryStatus
    from app.routers import stories

    db, story = site
    story.status = StoryStatus.HUMAN_REVIEW
    db.add(story)
    db.commit()
    monkeypatch.setattr(forge, "forge_for", lambda project: _SiteForge("success"))
    commit_file(world.other, "b.txt", "b\n", "main")
    project = db.get(Project, story.project_id)
    stories._update_branch_and_reland(db, story, project, "t")
    assert story.status == StoryStatus.LANDING
    assert len(merge_commits(world)) == 1
    # the base is already in: the up-to-date rerun path, not a 409
    story.status = StoryStatus.HUMAN_REVIEW
    db.add(story)
    db.commit()
    stories._update_branch_and_reland(db, story, project, "t")
    assert story.status == StoryStatus.LANDING
    assert len(merge_commits(world)) == 1


def test_retry_land_conflict_is_a_409_at_the_gate(world, site, monkeypatch):
    from fastapi import HTTPException

    from app.models import Project
    from app.routers import stories

    db, story = site
    gates = []
    monkeypatch.setattr(stories, "_land_conflict_gate", lambda db, s, extra=None: gates.append(1))
    monkeypatch.setattr(forge, "forge_for", lambda project: _SiteForge("success"))
    commit_file(world.other, "story.txt", "base wins\n", "main")
    project = db.get(Project, story.project_id)
    with pytest.raises(HTTPException) as err:
        stories._update_branch_and_reland(db, story, project, "t")
    assert err.value.status_code == 409
    assert gates == [1]
