# ruff: noqa: F811
"""Land-time "merge main" starts from the story's own head and never pushes
otherwise (bank PR #208); a merged PR without the approved files parks.

Real git repos (a bare remote, the project root, a second clone that plays
other writers). The parallel-restore race is forced by running another
story's fetch between a story's fetch and its `worktree add`.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlmodel import Session, select

from app import forge, runner, workspaces
from app import runner as runner_module
from app.db import init_db
from app.forge_errors import PullRequestConflictError
from app.models import Project, Story, StoryEvent, StoryStatus
from app.routers import stories as stories_router
from app.schemas import ConfirmLandedBody
from tests.test_land_conflict_round import FakeGateway, NoCliRegistry
from tests.test_local_merge_main import (  # noqa: F401
    BRANCH,
    SID,
    _poll,
    _SiteForge,
    commit_file,
    git,
    merge_commits,
    site,
    world,
)

A = "a" * 32
B = "b" * 32


def add_story(world, sid, name):
    """A story branch on the remote, forked from the current remote main."""
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "checkout", "-q", "-B", f"fubala/{sid}", "origin/main")
    commit_file(world.other, name, f"{name}\n", f"fubala/{sid}")
    git(world.other, "checkout", "-q", "main")
    return git(world.bare, "rev-parse", f"fubala/{sid}")


def advance_main(world, name="m.txt"):
    git(world.other, "pull", "-q", "origin", "main")
    commit_file(world.other, name, "m\n", "main")
    git(world.root, "pull", "-q", "origin", "main")


def parents(world, ref):
    return git(world.bare, "rev-list", "--parents", "-n1", ref).split()[1:]


def foreign_sha(world):
    """A commit that is no story's head, present in the project root."""
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "checkout", "-q", "-B", "foreign", "origin/main")
    commit_file(world.other, "foreign.txt", "foreign\n", "foreign")
    git(world.other, "checkout", "-q", "main")
    git(world.root, "fetch", "-q", "origin", "foreign")
    return git(world.bare, "rev-parse", "foreign")


def poison_checkout(monkeypatch, foreign):
    """merge_base_into_story starts from `foreign` instead of the story tip."""
    real = workspaces._git

    def spy(root, *args, **kw):
        if args[:2] == ("checkout", "-B"):
            args = (*args[:3], foreign, *args[4:])
        return real(root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", spy)


def race_on_worktree_add(monkeypatch, other_of):
    """Before a story's `worktree add`, run the other story's restore fetch."""
    real = workspaces._git

    def spy(root, *args, **kw):
        if args[:2] == ("worktree", "add"):
            sid = args[3].removeprefix("fubala/")
            real(root, "fetch", "origin", f"fubala/{other_of[sid]}")
        return real(root, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", spy)


def head_guard_notes(db, story):
    rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story.id)).all()
    return [
        json.loads(r.data) for r in rows if r.kind == "note" and "head_guard" in r.data
    ]


# ---- merge_base_into_story --------------------------------------------------


def test_parallel_restores_keep_each_story_on_its_own_head(world, monkeypatch):
    head_a, head_b = add_story(world, A, "a.txt"), add_story(world, B, "b.txt")
    advance_main(world)
    race_on_worktree_add(monkeypatch, {A: B, B: A})
    for sid in (A, B):
        assert workspaces.merge_base_into_story(str(world.root), sid, "main")[0] == "merged"
    assert parents(world, f"fubala/{A}")[0] == head_a
    assert parents(world, f"fubala/{B}")[0] == head_b


def test_foreign_first_parent_pushes_nothing(world, monkeypatch):
    tip = git(world.bare, "rev-parse", BRANCH)
    advance_main(world)
    poison_checkout(monkeypatch, foreign_sha(world))
    with pytest.raises(workspaces.HeadGuardError) as err:
        workspaces.merge_base_into_story(str(world.root), SID, "main")
    assert "first parent" in err.value.error
    assert err.value.expected == tip
    assert git(world.bare, "rev-parse", BRANCH) == tip


def test_tip_that_is_a_merge_with_an_unpushed_local_merge_is_pushed(world):
    root = str(world.root)
    story_head = git(world.bare, "rev-parse", BRANCH)
    advance_main(world, "m1.txt")
    workspaces.merge_base_into_story(root, SID, "main", pushed_sha=story_head)
    tip = git(world.bare, "rev-parse", BRANCH)
    assert len(parents(world, BRANCH)) == 2
    advance_main(world, "m2.txt")
    hook = world.bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(workspaces.WorkspaceError) as err:
        workspaces.merge_base_into_story(root, SID, "main", pushed_sha=story_head)
    assert not isinstance(err.value, workspaces.HeadGuardError)
    hook.unlink()
    # the local merge sits on top of a tip that is itself a merge commit
    status = workspaces.merge_base_into_story(root, SID, "main", pushed_sha=story_head)[0]
    assert status == "merged"
    assert parents(world, BRANCH)[0] == tip


def test_remote_tip_not_descending_from_pushed_sha_pushes_nothing(world):
    tip = git(world.bare, "rev-parse", BRANCH)
    advance_main(world)
    with pytest.raises(workspaces.HeadGuardError) as err:
        workspaces.merge_base_into_story(
            str(world.root), SID, "main", pushed_sha=foreign_sha(world)
        )
    assert "does not descend from pushed_sha" in err.value.error
    assert git(world.bare, "rev-parse", BRANCH) == tip


# ---- _land_local_merge and its callers -------------------------------------


def test_land_local_merge_parks_and_raises_land_parked(world, site, monkeypatch):
    db, story = site
    project = db.get(Project, story.project_id)
    tip = git(world.bare, "rev-parse", BRANCH)
    advance_main(world)
    foreign = foreign_sha(world)
    monkeypatch.setattr(forge, "forge_for", lambda p: _SiteForge("success"))
    poison_checkout(monkeypatch, foreign)
    with pytest.raises(runner.LandParked) as err:
        runner._land_local_merge(db, story, project, "t")
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == err.value.error
    assert "first parent" in story.error
    (note,) = head_guard_notes(db, story)
    assert note["expected"] == tip
    assert note["actual"] == foreign
    assert git(world.bare, "rev-parse", BRANCH) == tip


def test_direct_caller_after_a_behind_refusal_stays_parked(world, site, monkeypatch):
    db, story = site
    tip = git(world.bare, "rev-parse", BRANCH)
    advance_main(world)
    refusal = PullRequestConflictError("behind")
    refusal.http_status = 409
    refusal.body = "the head branch is behind the base branch"

    class Refusing(_SiteForge):
        def merge_pull(self, *a, **k):
            raise refusal

    monkeypatch.setattr(runner, "_land_behind", lambda *a, **k: (False, None))
    poison_checkout(monkeypatch, foreign_sha(world))
    _poll(db, story, Refusing("success"), monkeypatch, 2)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error.startswith("land failed: merge-main first parent")
    assert story.error.count("land failed:") == 1
    assert len(head_guard_notes(db, story)) == 1
    assert git(world.bare, "rev-parse", BRANCH) == tip


def test_retry_land_is_a_409_with_one_park(world, site, monkeypatch):
    db, story = site
    story.status = StoryStatus.HUMAN_REVIEW
    db.add(story)
    db.commit()
    project = db.get(Project, story.project_id)
    advance_main(world)
    monkeypatch.setattr(forge, "forge_for", lambda p: _SiteForge("success"))
    poison_checkout(monkeypatch, foreign_sha(world))
    with pytest.raises(HTTPException) as err:
        stories_router._update_branch_and_reland(db, story, project, "t")
    assert err.value.status_code == 409
    assert err.value.detail == story.error
    assert story.error.count("land failed:") == 1
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert len(head_guard_notes(db, story)) == 1


def test_land_local_merge_parks_a_poisoned_remote_branch(world, site, monkeypatch):
    db, story = site
    project = db.get(Project, story.project_id)
    tip = git(world.bare, "rev-parse", BRANCH)
    advance_main(world)
    story.pushed_sha = foreign_sha(world)
    monkeypatch.setattr(forge, "forge_for", lambda p: _SiteForge("success"))
    with pytest.raises(runner.LandParked):
        runner._land_local_merge(db, story, project, "t")
    assert "does not descend from pushed_sha" in story.error
    assert git(world.bare, "rev-parse", BRANCH) == tip


# ---- _conflict_round --------------------------------------------------------


@pytest.fixture
def rounds(world, tmp_path, monkeypatch):
    pushes = []

    def fake_land(engine, tasks, db, story, prev, by, **kw):
        wt = workspaces.worktree_path(str(world.root), story.id)
        git(wt, "push", "-q", "origin", f"HEAD:refs/heads/fubala/{story.id}")
        pushes.append((story.id, kw))
        story.status = StoryStatus.DONE
        db.add(story)
        db.commit()

    monkeypatch.setattr(stories_router, "_land_executed_story", fake_land)
    base = git(world.bare, "rev-parse", "main")
    heads = {A: add_story(world, A, "a.txt"), B: add_story(world, B, "b.txt")}
    advance_main(world)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'r.db'}", connect_args={"check_same_thread": False}
    )
    init_db(engine)
    with Session(engine) as db:
        project = Project(name="p", root=str(world.root), verify_command="true")
        db.add(project)
        db.commit()
        for sid, head in heads.items():
            db.add(
                Story(
                    id=sid, title="s", model="fake-model", status=StoryStatus.LANDING,
                    project_id=project.id, base_ref=base, pushed_sha=head,
                    approved_sha=head,
                    land_state="conflict_round:1",
                )
            )
        db.commit()
    run = runner_module.StoryRunner(engine, gateway=FakeGateway(), registry=NoCliRegistry())  # type: ignore[arg-type]
    return run, engine, heads, pushes


def _story(engine, sid):
    with Session(engine) as db:
        story = db.get(Story, sid)
        notes = [
            json.loads(r.data)
            for r in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
            if r.kind == "note"
        ]
        db.expunge(story)
        return story, notes


def test_conflict_rounds_in_parallel_restores_keep_their_own_heads(world, rounds, monkeypatch):
    run, engine, heads, pushes = rounds
    race_on_worktree_add(monkeypatch, {A: B, B: A})
    for sid in (A, B):
        asyncio.run(run._conflict_round(sid))
    assert [sid for sid, _kw in pushes] == [A, B]
    assert all(kw.get("conflict_round") is True for _sid, kw in pushes)
    for sid in (A, B):
        assert parents(world, f"fubala/{sid}")[0] == heads[sid]


def test_conflict_round_with_a_foreign_first_parent_parks(world, rounds, monkeypatch):
    run, engine, heads, pushes = rounds
    foreign = foreign_sha(world)
    real = workspaces.take_in_main

    def poisoned(project_root, story_id):
        wt = workspaces.worktree_path(project_root, story_id)
        git(wt, "reset", "-q", "--hard", foreign)
        return real(project_root, story_id)

    monkeypatch.setattr(workspaces, "take_in_main", poisoned)
    asyncio.run(run._conflict_round(A))
    story, notes = _story(engine, A)
    assert pushes == []
    assert git(world.bare, "rev-parse", f"fubala/{A}") == heads[A]
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "first parent" in story.error
    (note,) = [n for n in notes if n.get("head_guard")]
    assert note["expected"] == heads[A]
    assert note["actual"] == foreign


def test_conflict_round_from_a_poisoned_remote_branch_parks(world, rounds):
    run, engine, heads, pushes = rounds
    with Session(engine) as db:
        story = db.get(Story, A)
        story.pushed_sha = foreign_sha(world)
        db.add(story)
        db.commit()
    asyncio.run(run._conflict_round(A))
    story, _notes = _story(engine, A)
    assert pushes == []
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "does not descend from pushed_sha" in story.error


# ---- approved_files and the landed-diff check ------------------------------


@pytest.mark.parametrize("conflict_round", [False, True])
def test_approved_files_note_only_outside_a_conflict_round(
    world, site, monkeypatch, conflict_round
):
    db, story = site
    project = db.get(Project, story.project_id)
    tip = git(world.bare, "rev-parse", BRANCH)
    story.base_ref = git(world.bare, "rev-parse", "main")
    git(world.root, "fetch", "-q", "origin")  # the real push runs in this repo
    monkeypatch.setattr(forge, "forge_for", lambda p: _SiteForge("success"))
    monkeypatch.setattr(workspaces, "push", lambda *a, **k: tip)
    stories_router._deliver_push_inner(
        db, story, StoryStatus.HUMAN_REVIEW, project, "t", conflict_round=conflict_round
    )
    approved = [n for n in _all_notes(db, story) if "approved_files" in n]
    if conflict_round:
        assert approved == []
    else:
        assert approved == [{"approved_files": ["story.txt"], "pushed_sha": tip}]


def _all_notes(db, story):
    rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story.id)).all()
    return [json.loads(r.data) for r in rows if r.kind == "note"]


def _merged_main_commit(world):
    """A merged PR whose diff (merge^1..merge) is x.txt only."""
    git(world.other, "pull", "-q", "origin", "main")
    commit_file(world.other, "x.txt", "x\n", "main")
    return git(world.bare, "rev-parse", "main")


class _MergedForge(_SiteForge):
    def __init__(self, sha):
        super().__init__("success")
        self.sha = sha

    def get_pull(self, *a, **k):
        return {"merged": True, "merge_commit_sha": self.sha, "state": "closed"}


def _approved(db, story, files):
    if files is not None:
        runner.record_event(
            db, story.id, "note", {"approved_files": files, "pushed_sha": "p"}
        )
        db.commit()


def _statuses(db, story):
    rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story.id)).all()
    return [json.loads(r.data) for r in rows if r.kind == "status"]


def test_merged_pr_without_the_approved_files_parks(world, site, monkeypatch):
    db, story = site
    resumed = []
    monkeypatch.setattr(
        runner.unblock, "resume_blocked_dependents", lambda *a, **k: resumed.append(1) or []
    )
    story.approved_sha = foreign_sha(world)  # real, not on main: a proven no
    db.add(story)
    db.commit()
    sha = _merged_main_commit(world)
    _approved(db, story, ["story.txt"])
    _poll(db, story, _MergedForge(sha), monkeypatch, 1)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.landed_sha == sha
    assert "no overlap with the approved files" in story.error
    assert resumed == []
    assert not any(
        s.get("to") == StoryStatus.DONE or s.get("merged") for s in _statuses(db, story)
    )
    assert any(n.get("landed_diff_mismatch") for n in _all_notes(db, story))


def test_merged_pr_with_the_approved_files_is_done(world, site, monkeypatch, stub_proof):
    db, story = site
    sha = _merged_main_commit(world)
    _approved(db, story, ["story.txt", "x.txt"])
    _poll(db, story, _MergedForge(sha), monkeypatch, 1)
    assert story.status == StoryStatus.DONE
    assert story.landed_sha == sha


def test_merged_pr_without_an_approved_files_note_is_done_unchecked(
    world, site, monkeypatch, stub_proof
):
    db, story = site
    sha = _merged_main_commit(world)
    _poll(db, story, _MergedForge(sha), monkeypatch, 1)
    assert story.status == StoryStatus.DONE
    assert len([n for n in _all_notes(db, story) if n.get("landed_diff_unchecked")]) == 1


# ---- cumulative check, gate-poll dedupe, confirm-landed --------------------


def _merge_branch_into_main(world, empty_commit=False):
    """A --no-ff merge of the story branch into main; returns its sha."""
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    if empty_commit:
        git(world.other, "commit", "-q", "--allow-empty", "-m", "re-push")
        git(world.other, "push", "-q", "origin", f"HEAD:refs/heads/{BRANCH}")
    git(world.other, "checkout", "-q", "main")
    git(world.other, "pull", "-q", "origin", "main")
    git(world.other, "merge", "-q", "--no-ff", "-m", "merge pr", f"origin/{BRANCH}")
    git(world.other, "push", "-q", "origin", "main")
    return git(world.bare, "rev-parse", "main")


def _two_merges(world):
    first = _merge_branch_into_main(world)
    second = _merge_branch_into_main(world, empty_commit=True)
    return first, second


def test_earlier_merge_of_the_branch_carries_the_approved_file(
    world, site, monkeypatch, stub_proof
):
    db, story = site
    first, second = _two_merges(world)
    _approved(db, story, ["story.txt"])
    _poll(db, story, _MergedForge(second), monkeypatch, 1)
    assert story.status == StoryStatus.DONE
    (note,) = [n for n in _all_notes(db, story) if n.get("landed_diff_cumulative")]
    assert first in note["merges"]


def test_gate_polls_after_a_mismatch_add_nothing(world, site, monkeypatch):
    db, story = site
    story.approved_sha = foreign_sha(world)  # real, not on main: a proven no
    db.add(story)
    db.commit()
    sha = _merged_main_commit(world)
    _approved(db, story, ["story.txt"])
    fg = _MergedForge(sha)
    _poll(db, story, fg, monkeypatch, 1)
    assert story.status == StoryStatus.HUMAN_REVIEW

    def counts():
        return (
            len([n for n in _all_notes(db, story) if n.get("landed_diff_mismatch")]),
            len([s for s in _statuses(db, story) if s.get("landed_diff_mismatch")]),
        )

    assert counts() == (1, 1)
    for _ in range(3):
        runner._watch_one_gate_landing(db, story)
    assert counts() == (1, 1)
    # an explicit re-land (back to landing) records one more of each
    story.status = StoryStatus.LANDING
    db.add(story)
    db.commit()
    _poll(db, story, fg, monkeypatch, 1)
    assert counts() == (2, 2)


def _confirm(db, story, **body):
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=db.get_bind())))
    payload = ConfirmLandedBody(**{"by": "cc", **body})
    return stories_router.confirm_landed(story.id, payload, req)


def _parked(db, story, monkeypatch, sha):
    _approved(db, story, ["story.txt"])
    _poll(db, story, _MergedForge(sha), monkeypatch, 1)
    assert story.status == StoryStatus.HUMAN_REVIEW


def test_confirm_landed_closes_with_a_dependant_and_refuses_bad_input(
    world, site, monkeypatch, stub_proof
):
    db, story = site
    first = _merge_branch_into_main(world)
    git(world.other, "checkout", "-q", "-B", "side", git(world.bare, "rev-parse", BRANCH))
    commit_file(world.other, "story.txt", "off main\n", "side")
    side = git(world.bare, "rev-parse", "side")
    git(world.other, "push", "-q", "origin", "side")
    git(world.root, "fetch", "-q", "origin", "side")
    git(world.other, "checkout", "-q", "main")
    _parked(db, story, monkeypatch, _merged_main_commit(world))
    db.add(Story(id="d" * 32, title="dep", status=StoryStatus.BACKLOG,
                 project_id=story.project_id, depends_on=story.id))
    db.commit()
    project = db.get(Project, story.project_id)
    project.coordinator = "cc"
    db.add(project)
    db.commit()
    with pytest.raises(HTTPException) as e:
        _confirm(db, story, merge_sha=first, by="someone")
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        _confirm(db, story, merge_sha=side)
    assert e.value.status_code == 409
    assert "not an ancestor" in e.value.detail
    with pytest.raises(ValueError):
        ConfirmLandedBody(by="cc", merge_sha="--upload-pack=x")
    out = _confirm(db, story, merge_sha=first, by="CC", note="n")
    assert out.status == StoryStatus.DONE
    db.refresh(story)
    assert story.error is None
    assert story.landed_sha == first
    assert any(n.get("confirm_landed") for n in _all_notes(db, story))
    with pytest.raises(HTTPException) as e:
        _confirm(db, story, merge_sha=first)
    assert e.value.status_code == 409


def test_confirm_landed_falls_back_to_pr_base_branch(world, site, stub_proof):
    db, story = site
    project = db.get(Project, story.project_id)
    project.pr_base_branch = "release"
    db.add(project)
    story.status = StoryStatus.HUMAN_REVIEW
    story.error = "land failed: x"
    db.add(story)
    db.commit()
    _approved(db, story, ["story.txt"])
    git(world.other, "fetch", "-q", "origin")
    git(world.other, "checkout", "-q", "-B", "release", "origin/main")
    git(world.other, "merge", "-q", "--no-ff", "-m", "merge pr", f"origin/{BRANCH}")
    git(world.other, "push", "-q", "origin", "release")
    sha = git(world.bare, "rev-parse", "release")
    git(world.other, "checkout", "-q", "main")
    out = _confirm(db, story, merge_sha=sha)
    assert out.status == StoryStatus.DONE
    db.refresh(story)
    assert story.landed_sha == sha
