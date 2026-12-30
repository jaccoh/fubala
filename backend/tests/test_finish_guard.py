"""A code story is done only when git proves the merge (finish.py)."""

import ast
import json
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlmodel import Session, SQLModel

from app import finish, forge_errors, runner, secretbox, train, workspaces
from app.db import session_scope
from app.main import _add_missing_columns, create_app
from app.models import (
    Epic,
    Project,
    ProjectDelivery,
    Repo,
    RepoCredKind,
    Story,
    StoryKind,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
)
from app.routers import stories

APP = Path(__file__).resolve().parent.parent / "app"


def git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def commit_file(cwd, name: str, content: str = "x\n") -> str:
    (Path(cwd) / name).write_text(content)
    git(cwd, "add", "-A")
    git(cwd, "commit", "-qm", name)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    """A project root with a bare origin."""
    root, bare = tmp_path / "root", tmp_path / "origin.git"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(root, "init", "-q", "-b", "main")
    commit_file(root, "README.md")
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "origin", "main")
    return root, bare


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "t.db"))
    with TestClient(create_app()) as c:
        yield c


def seed(client, root, delivery=ProjectDelivery.MERGE, *, work: bool = True) -> str:
    """A code story at the code gate with a worktree; `work` adds a file."""
    with session_scope(client.app.state.engine) as db:
        project = Project(name="p", root=str(root), delivery=delivery,
                          pr_base_branch="main")
        db.add(project)
        db.flush()
        story = Story(title="s", spec="## Goal\nx\n", status=StoryStatus.HUMAN_REVIEW,
                      project_id=project.id)
        db.add(story)
        db.flush()
        wt, base, _ = workspaces.create(str(root), story.id)
        story.base_ref = base
        sid = story.id
    if work:
        (wt / "feature.txt").write_text("work\n")
    return sid


def approve(client, sid):
    return client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})


def get(client, sid) -> dict:
    return client.get(f"/api/v1/stories/{sid}").json()


# ---- the guard ---------------------------------------------------------------


@pytest.mark.parametrize("proof", [None, finish.Proof(None), finish.Proof(False)])
def test_unproven_code_story_is_never_done(client, proof):
    with Session(client.app.state.engine) as db:
        story = Story(title="s", status=StoryStatus.LANDING)
        assert finish.set_final(db, story, StoryStatus.DONE, proof=proof) is False
        assert story.status == StoryStatus.LANDING
        assert story.merged is (False if proof and proof.ok is False else None)


def test_proven_code_story_and_other_kinds(client):
    with Session(client.app.state.engine) as db:
        story = Story(title="s", status=StoryStatus.LANDING)
        proof = finish.Proof(True, sha="abc", branch="proto/x")
        assert finish.set_final(db, story, StoryStatus.DONE, proof=proof)
        assert (story.merged, story.merged_sha, story.merged_branch) == (
            True, "abc", "proto/x",
        )
        info = Story(title="i", kind=StoryKind.INFO)
        assert finish.set_final(db, info, StoryStatus.DONE)
        assert finish.merged_state(info) is None
        failed = Story(title="f")
        assert finish.set_final(db, failed, StoryStatus.FAILED)
        assert finish.merged_state(Story(title="n")) == "no"
        assert finish.merged_state(Story(title="o", status=StoryStatus.DONE)) == "not_checked"


def test_merge_fields_cannot_be_set_by_a_client(client):
    body = {"title": "s", "merged": True, "approved_sha": "a", "no_code_reason": "r"}
    assert client.post("/api/v1/stories", json=body).status_code == 422
    sid = client.post("/api/v1/stories", json={"title": "s"}).json()["id"]
    client.patch(f"/api/v1/stories/{sid}", json=body)
    story = get(client, sid)
    assert (story["merged"], story["approved_sha"], story["no_code_reason"]) == (
        None, None, None,
    )


# ---- approve -----------------------------------------------------------------


@pytest.mark.parametrize("delivery", [ProjectDelivery.MERGE, ProjectDelivery.PUSH])
def test_empty_branch_is_refused_twice(client, world, delivery):
    root, bare = world
    sid = seed(client, root, delivery, work=False)
    for _ in range(2):
        response = approve(client, sid)
        assert response.status_code == 409, response.text
        story = get(client, sid)
        assert story["status"] == "human_review"
        assert story["error"] == finish.NO_CHANGES
        assert story["approved_sha"] is None and story["merged"] is not True
    assert git(bare, "branch", "--list", "fubala/*") == ""


@pytest.mark.parametrize("delivery", [ProjectDelivery.MERGE, ProjectDelivery.PUSH])
def test_branch_with_only_a_target_merge_is_refused(client, world, delivery):
    root, _ = world
    sid = seed(client, root, delivery, work=False)
    commit_file(root, "other.txt")
    git(root, "push", "-q", "origin", "main")
    git(workspaces.worktree_path(str(root), sid), "merge", "-q", "--no-ff", "main",
        "-m", "merge main")
    assert approve(client, sid).status_code == 409
    assert get(client, sid)["error"] == finish.NO_CHANGES


def test_merge_delivery_parks_until_the_target_is_pushed(client, world):
    root, _ = world
    sid = seed(client, root)
    assert approve(client, sid).status_code == 200
    story = get(client, sid)
    assert story["status"] == "human_review"
    assert "push main, then approve again" in story["error"]
    assert story["merged_state"] == "no" and story["approved_sha"]
    git(root, "push", "-q", "origin", "main")
    assert approve(client, sid).status_code == 200
    story = get(client, sid)
    assert (story["status"], story["merged"], story["merged_branch"]) == (
        "done", True, "main",
    )
    assert story["merged_sha"] == story["approved_sha"]


def test_push_only_parks_until_merged(client, world):
    root, bare = world
    sid = seed(client, root, ProjectDelivery.PUSH)
    assert approve(client, sid).status_code == 200
    story = get(client, sid)
    assert story["status"] == "human_review" and "not merged into main" in story["error"]
    git(bare, "update-ref", "refs/heads/main", story["pushed_sha"])
    assert approve(client, sid).status_code == 200
    assert get(client, sid)["status"] == "done"


@pytest.mark.parametrize("delivery", [ProjectDelivery.MERGE, ProjectDelivery.PUSH])
def test_remote_down_parks_and_a_retry_succeeds(client, world, delivery, monkeypatch):
    monkeypatch.setattr(workspaces, "PUSH_BACKOFF_BASE", 0.0)
    root, bare = world
    sid = seed(client, root, delivery)
    head = git(root, "rev-parse", "HEAD")
    away = bare.with_name("away.git")
    bare.rename(away)
    response = approve(client, sid)
    assert response.status_code == 409 and "push failed" in response.text
    story = get(client, sid)
    assert story["status"] == "human_review"
    assert story["error"].startswith("land failed: push failed:")
    assert story["approved_sha"] is None
    assert git(root, "rev-parse", "HEAD") == head
    assert workspaces.worktree_exists(str(root), sid)
    away.rename(bare)
    assert approve(client, sid).status_code == 200


def test_merge_delivery_without_origin_leaves_root_alone(client, world):
    root, _ = world
    git(root, "remote", "remove", "origin")
    sid = seed(client, root)
    head = git(root, "rev-parse", "HEAD")
    assert approve(client, sid).status_code == 409
    assert git(root, "rev-parse", "HEAD") == head


# ---- no code -----------------------------------------------------------------


def close(client, sid, **body):
    return client.post(
        f"/api/v1/stories/{sid}/close-no-code", json={"by": "t", **body}
    )


def test_close_no_code(client, world):
    root, _ = world
    sid = seed(client, root, work=False)
    assert close(client, sid, reason="  ").status_code == 422
    assert close(client, sid, reason="already on main").status_code == 200
    story = get(client, sid)
    assert (story["status"], story["merged"], story["merged_state"]) == (
        "done", False, "no_code",
    )
    assert story["no_code_reason"] == "already on main"


def test_close_no_code_refused_with_unmerged_work(client, world):
    root, _ = world
    sid = seed(client, root)
    response = close(client, sid, reason="r")
    assert response.status_code == 409 and "uncommitted" in response.text
    git(workspaces.worktree_path(str(root), sid), "add", "-A")
    git(workspaces.worktree_path(str(root), sid), "commit", "-qm", "work")
    response = close(client, sid, reason="r")
    assert response.status_code == 409 and "not on origin/main" in response.text


def test_close_no_code_only_by_the_coordinator_among_agents(client, world, monkeypatch):
    root, _ = world
    sid = seed(client, root, work=False)
    with session_scope(client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).coordinator = "lead"
    monkeypatch.setattr("app.auth.caller_role", lambda request: "agent")
    assert close(client, sid, reason="r").status_code == 403
    assert get(client, sid)["status"] == "human_review"
    response = client.post(
        f"/api/v1/stories/{sid}/close-no-code", json={"by": "lead", "reason": "r"}
    )
    assert response.status_code == 200 and response.json()["merged"] is False


def test_a_refused_approve_keeps_the_earlier_approval(client, world):
    root, _ = world
    sid = seed(client, root, work=False)
    earlier = "d" * 40
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.approved_sha, story.merged = earlier, False
        story.merged_sha, story.merged_branch = "e" * 40, "main"
    assert approve(client, sid).status_code == 409
    story = get(client, sid)
    assert (story["approved_sha"], story["merged"]) == (earlier, False)
    assert (story["merged_sha"], story["merged_branch"]) == ("e" * 40, "main")


# ---- git checks --------------------------------------------------------------


def branch_with(root, name: str) -> str:
    git(root, "checkout", "-q", "-b", name, "main")
    head = commit_file(root, f"{Path(name).name}.txt")
    git(root, "checkout", "-q", "main")
    return head


def publish(root) -> None:
    git(root, "push", "-q", "origin", "main")
    git(root, "fetch", "-q", "origin")


def test_only_target_merges_and_own_work(world):
    root, _ = world
    base = git(root, "rev-parse", "main")
    approved = branch_with(root, "story")
    commit_file(root, "main2.txt")
    publish(root)
    git(root, "checkout", "-q", "story")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in main")
    merged = git(root, "rev-parse", "HEAD")
    assert workspaces.only_target_merges(str(root), approved, merged, ["main"]) == (True, [])
    extra = commit_file(root, "late.txt")
    assert workspaces.only_target_merges(str(root), approved, extra, ["main"]) == (
        False, [extra],
    )
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", "story", "-m", "land")
    publish(root)
    assert workspaces.own_work_after_landing(str(root), merged, "main", base) is True
    # a fast-forwarded empty branch sits on the target's first-parent line
    tip = git(root, "rev-parse", "main")
    assert workspaces.own_work_after_landing(str(root), tip, "main", base) is False


@pytest.mark.parametrize("changed", [False, True])
def test_squash_merge_is_proven_only_when_the_tree_matches(client, world, changed):
    root, _ = world
    head = branch_with(root, "story")
    git(root, "merge", "-q", "--squash", "story")
    if changed:
        (root / "story.txt").write_text("edited by hand\n")
        git(root, "add", "-A")
    git(root, "commit", "-qm", "squash")
    publish(root)
    squash = git(root, "rev-parse", "main")
    with Session(client.app.state.engine) as db:
        project = Project(name="p", root=str(root), delivery=ProjectDelivery.PUSH,
                          pr_base_branch="main")
        db.add(project)
        db.flush()
        story = Story(title="s", project_id=project.id, approved_sha=head)
        db.add(story)
        db.commit()
        proof = finish.prove_pr(db, story, squash, head)
        assert proof.ok is (not changed), proof


# ---- bypass ------------------------------------------------------------------

_FINAL_NAMES = {"DONE", "FAILED", "SUPERSEDED"}
_FINAL_VALUES = {"done", "failed", "superseded"}
# (file, function): why this `.status` assignment is no bypass
_ALLOWED = {
    ("finish.py", "set_final"): "the guard",
    ("promote.py", "on_story_done"): "an epic's status, not a story's",
    ("review_trigger.py", "complete_cycle_if_done"): "a review cycle's status",
    ("runner.py", "_finish"): "final values go through set_final in the branch above",
    ("runner.py", "_tick"): "restores a working status",
    ("train.py", "__init__"): "an HTTP error code, not a story",
    ("unblock.py", "_resume"): "restores a waiting status",
    ("wait_queue.py", "_release"): "the waiting story's resume status",
    ("routers/stories.py", "retry_story"): "RETRY_STAGES holds working statuses",
    ("routers/stories.py", "_reopen_cascade_dependents"): "restores a waiting status",
    ("routers/stories.py", "unveto_story"): "restores a waiting status",
}


def _is_final(value: ast.AST) -> bool:
    if isinstance(value, ast.Constant):
        return value.value in _FINAL_VALUES
    return (
        isinstance(value, ast.Attribute)
        and value.attr in _FINAL_NAMES
        and isinstance(value.value, ast.Name)
        and value.value.id == "StoryStatus"
    )


def _is_constant_status(value: ast.AST) -> bool:
    if isinstance(value, ast.IfExp):
        return _is_constant_status(value.body) and _is_constant_status(value.orelse)
    if isinstance(value, ast.Constant):
        return True
    return isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name) and (
        value.value.id.endswith("Status") or value.value.id.endswith("State")
    )


def bypasses(source: str, name: str) -> list[str]:
    found: list[str] = []

    def visit(node: ast.AST, func: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        where = f"{name}:{getattr(node, 'lineno', 0)} ({func})"
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Attribute) and t.attr == "status" for t in targets):
                if (name, func) not in _ALLOWED:
                    if _is_final(node.value):
                        found.append(f"final status assigned at {where}")
                    elif not _is_constant_status(node.value):
                        found.append(f"dynamic status assigned at {where}")
        if isinstance(node, ast.Call):
            called = getattr(node.func, "id", getattr(node.func, "attr", ""))
            if called in ("Story", "values") and any(
                k.arg == "status" and _is_final(k.value) for k in node.keywords
            ):
                found.append(f"final status in {called}() at {where}")
            if called == "Proof" and name != "finish.py":
                found.append(f"proof built at {where}")
            if any(k.arg == "no_code" for k in node.keywords) and (
                (name, func) != ("routers/stories.py", "close_no_code")
            ):
                found.append(f"no-code form used at {where}")
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(ast.parse(source), "")
    return found


def test_no_bypass_of_the_guard():
    found = [
        hit
        for path in sorted(APP.rglob("*.py"))
        for hit in bypasses(path.read_text(), path.relative_to(APP).as_posix())
    ]
    assert found == []


@pytest.mark.parametrize(
    "source",
    [
        "story.status = StoryStatus.DONE",
        "Story(title='t', status=StoryStatus.FAILED)",
        "update(Story).values(status='superseded')",
        "story.status = anything",
        "finish.Proof(True)",
        "finish.set_final(db, story, s, no_code='x')",
    ],
)
def test_the_bypass_scan_catches(source):
    assert bypasses(source, "runner.py")


# ---- PR paths ----------------------------------------------------------------


class Forge:
    """A PR whose state the test sets; git does the real merging."""

    def __init__(self):
        self.pull = {"merged": False, "state": "open", "mergeable": True}

    def get_pull(self, *a, **k):
        return dict(self.pull)

    def combined_status(self, *a, **k):
        return None

    def status_description(self, *a, **k):
        return None

    def push_env(self, *a, **k):
        return {}


@pytest.fixture
def pr(client, world, tmp_path, monkeypatch):
    """A landing story with an open PR on a pushed branch: (db, story, forge)."""
    root, _ = world
    forge = Forge()
    monkeypatch.setattr("app.forge.forge_for", lambda project: forge)
    token = tmp_path / "token"
    token.write_text("t\n")
    base = git(root, "rev-parse", "main")
    head = branch_with(root, "fubala/s1")
    git(root, "push", "-q", "origin", "fubala/s1")
    with Session(client.app.state.engine) as db:
        project = Project(name="p", root=str(root), delivery=ProjectDelivery.PUSH,
                          pr_api_base="http://x", pr_repo="o/r", pr_base_branch="main",
                          pr_token_file=str(token))
        db.add(project)
        db.commit()
        story = Story(id="s1", title="s", project_id=project.id, pr_index=1,
                      status=StoryStatus.LANDING, base_ref=base, pushed_sha=head,
                      approved_sha=head)
        db.add(story)
        db.commit()
        yield db, story, forge


def land(root, ref: str) -> str:
    """Merge `ref` into main on the remote with a merge commit."""
    git(root, "checkout", "-q", "main")
    git(root, "merge", "-q", "--no-ff", ref, "-m", f"land {ref}")
    publish(root)
    return git(root, "rev-parse", "main")


def poll(db, story):
    runner._watch_one_landing(db, story)
    db.refresh(story)


def test_merged_pr_is_done_after_an_unreachable_poll(pr, world):
    db, story, forge = pr
    root, bare = world
    merge = land(root, "fubala/s1")
    forge.pull = {"merged": True, "merge_commit_sha": merge,
                  "head_sha": story.approved_sha}
    away = bare.with_name("away.git")
    bare.rename(away)
    poll(db, story)
    poll(db, story)
    assert (story.status, story.merged) == (StoryStatus.LANDING, None)
    assert notes(db, story, "proof_unknown") == ["the remote cannot be read"]
    away.rename(bare)
    poll(db, story)
    assert (story.status, story.merged_sha, story.merged_branch) == (
        StoryStatus.DONE, merge, "main",
    )


def test_pr_merged_at_an_older_head_parks_with_both_shas(pr, world):
    db, story, forge = pr
    root, _ = world
    older = story.approved_sha
    git(root, "checkout", "-q", "fubala/s1")
    story.approved_sha = commit_file(root, "second.txt")
    git(root, "push", "-q", "origin", "fubala/s1")
    db.add(story)
    db.commit()
    merge = land(root, older)
    forge.pull = {"merged": True, "merge_commit_sha": merge,
                  "head_sha": story.approved_sha}
    poll(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW and story.merged is False
    assert story.error == (
        f"land failed: PR merged at {older}, approved {story.approved_sha}"
    )


def test_merge_commit_not_on_target_dwells_then_parks(pr, world, monkeypatch):
    db, story, forge = pr
    forge.pull = {"merged": True, "merge_commit_sha": "f" * 40}
    poll(db, story)
    assert story.status == StoryStatus.LANDING
    monkeypatch.setattr(train, "LAND_MISSING_MIN_DWELL", 0.0)
    poll(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == f"land failed: merge commit {'f' * 40} not found on main"


def test_commits_after_the_approval_return_to_the_gate(pr, world):
    db, story, forge = pr
    root, _ = world
    commit_file(root, "main2.txt")
    publish(root)
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in main")
    forge.pull["head_sha"] = git(root, "rev-parse", "HEAD")
    poll(db, story)
    assert story.status == StoryStatus.LANDING
    forge.pull["head_sha"] = extra = commit_file(root, "late.txt")
    git(root, "push", "-q", "origin", "fubala/s1")
    poll(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == finish.extra_commits_error([extra])


def test_migrated_rows_without_an_approval_note(pr, world):
    """No M: the fallback needs own work after landing for an unconfirmed sha."""
    db, story, _ = pr
    root, _ = world
    # a fast-forwarded branch sits on the target's first-parent line
    git(root, "push", "-q", "origin", f"{story.approved_sha}:refs/heads/main")
    proof = finish.prove_pr(db, story, None, None)
    assert (proof.ok, proof.why) == (False, "no_changes")


@pytest.mark.parametrize("with_merge_sha", [True, False])
def test_migrated_row_with_own_work_is_proven(pr, world, with_merge_sha):
    db, story, _ = pr
    root, _ = world
    merge = land(root, "fubala/s1")
    proof = finish.prove_pr(
        db, story, merge if with_merge_sha else None, story.approved_sha
    )
    assert proof.ok is True, proof


def test_train_member_proofs(pr, world):
    db, story, _ = pr
    root, _ = world
    base = story.base_ref
    git(root, "checkout", "-q", "-b", "train/b", "main")
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "train b: story s1")
    head = git(root, "rev-parse", "HEAD")
    absent = finish.prove_member(db, story, base, None, head)
    assert (absent.ok, absent.why) == (False, "absent")
    merge = land(root, "train/b")
    proof = finish.prove_member(db, story, base, merge, head)
    assert (proof.ok, proof.sha) == (True, story.pushed_sha), proof
    in_base = finish.prove_member(db, story, merge, merge, head)
    assert (in_base.ok, in_base.why) == (False, "in_base")


def test_train_member_through_a_squash(pr, world):
    db, story, _ = pr
    root, _ = world
    head = story.pushed_sha
    git(root, "merge", "-q", "--squash", "fubala/s1")
    git(root, "commit", "-qm", "squash")
    publish(root)
    squash = git(root, "rev-parse", "main")
    proof = finish.prove_member(db, story, story.base_ref, squash, head)
    assert (proof.ok, proof.sha) == (True, squash), proof


def test_confirm_needs_a_remote_commit_with_the_approved_work(pr, world):
    db, story, _ = pr
    root, _ = world
    local_only = commit_file(root, "local.txt")
    assert finish.prove_confirm(db, story, local_only).ok is False
    git(root, "reset", "-q", "--hard", "HEAD~1")
    unrelated = commit_file(root, "other.txt")
    publish(root)
    assert finish.prove_confirm(db, story, unrelated).ok is False
    merge = land(root, "fubala/s1")
    assert finish.prove_confirm(db, story, merge[:10]).sha == merge


def notes(db, story, key: str) -> list:
    return [n.get("cause", n[key]) for n in finish._notes(db, story.id) if key in n]


# ---- work that came in after the approval ------------------------------------


def merge_unapproved_side_branch(root) -> None:
    """fubala/s1 takes in a branch nobody approved; ends checked out on it."""
    branch_with(root, "side")
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "side", "-m", "take in side")


def test_a_side_branch_merged_after_approval_is_unproven_once_landed(pr, world):
    db, story, forge = pr
    root, _ = world
    merge_unapproved_side_branch(root)
    head = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "fubala/s1")
    merge = land(root, "fubala/s1")
    forge.pull = {"merged": True, "merge_commit_sha": merge, "head_sha": head}
    poll(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW and story.merged is False
    assert story.error == finish.extra_commits_error([head])


@pytest.mark.parametrize("side", [False, True])
def test_fast_forward_landing(pr, world, side):
    db, story, _ = pr
    root, _ = world
    commit_file(root, "main2.txt")
    publish(root)
    finish.record_approval(db, story, story.approved_sha, "t")  # notes the tip
    if side:
        merge_unapproved_side_branch(root)
    else:
        git(root, "checkout", "-q", "fubala/s1")
        git(root, "merge", "-q", "--no-ff", "main", "-m", "take in main")
    head = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "fubala/s1", "fubala/s1:main")
    proof = finish.prove_pr(db, story, head, head)
    assert (proof.ok, proof.why) == ((False, "extra") if side else (True, "")), proof


def test_train_member_with_a_side_branch_after_approval(pr, world):
    db, story, _ = pr
    root, _ = world
    merge_unapproved_side_branch(root)
    story.pushed_sha = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "-b", "train/b", "main")
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "train b: story s1")
    head = git(root, "rev-parse", "HEAD")
    merge = land(root, "train/b")
    proof = finish.prove_member(db, story, story.base_ref, merge, head)
    assert (proof.ok, proof.why) == (False, "extra"), proof


def test_merge_tree_error_is_unknown_and_a_conflict_is_false(world):
    root, _ = world
    ours = branch_with(root, "a")
    git(root, "checkout", "-q", "-b", "b", "main")
    theirs = commit_file(root, "a.txt", "other\n")
    assert workspaces.merged_tree_matches(str(root), ours, theirs, ours) is False
    git(root, "checkout", "-q", "--orphan", "c")
    unrelated = commit_file(root, "c.txt")
    assert workspaces.merged_tree_matches(str(root), ours, unrelated, ours) is None


def test_first_approve_on_a_target_branch_that_origin_lacks(client, world):
    root, bare = world
    git(root, "branch", "proto/x")
    sid = seed(client, root)
    with session_scope(client.app.state.engine) as db:
        epic = Epic(title="e", target_branch="proto/x")
        db.add(epic)
        db.flush()
        db.get(Story, sid).epic_id = epic.id
    assert approve(client, sid).status_code == 200
    story = get(client, sid)
    assert story["approved_sha"] and "push proto/x" in story["error"], story
    git(root, "push", "-q", "origin", "proto/x")
    assert approve(client, sid).status_code == 200
    story = get(client, sid)
    assert (story["status"], story["merged_branch"]) == ("done", "proto/x")
    assert git(bare, "rev-parse", "proto/x") != git(bare, "rev-parse", "main")


def test_close_no_code_without_an_origin(client, world):
    root, _ = world
    git(root, "remote", "remove", "origin")
    sid = seed(client, root)
    wt = workspaces.worktree_path(str(root), sid)
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "work")
    response = close(client, sid, reason="r")
    assert response.status_code == 409 and "not on main" in response.text
    git(root, "merge", "-q", "--no-ff", f"fubala/{sid}", "-m", "by hand")
    assert close(client, sid, reason="r").status_code == 200


def test_close_no_code_runs_git_without_a_session(quiet, client, world, monkeypatch):
    root, _ = world
    sid = seed(client, root, work=False)
    held: dict[int, int] = {}  # connection record -> the thread that took it
    calls: list[tuple[str, bool]] = []

    def checkout(conn, record, proxy):
        held[id(record)] = threading.get_ident()

    def checkin(conn, record):
        held.pop(id(record), None)

    def watch(name):
        real = getattr(workspaces, name)

        def wrapped(*args, **kwargs):
            calls.append((name, threading.get_ident() in held.values()))
            return real(*args, **kwargs)

        monkeypatch.setattr(workspaces, name, wrapped)

    watch("fetch_branch")
    watch("current_branch")
    engine = client.app.state.engine
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    try:
        response = close(client, sid, reason="r")
    finally:
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "checkin", checkin)
    assert response.status_code == 200, response.text
    assert {name for name, _ in calls} == {"fetch_branch", "current_branch"}
    assert not any(holding for _, holding in calls), calls


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("status", StoryStatus.SUPERSEDED, "only stories in human review"),
        ("base_ref", "f" * 40, "the story changed during the check"),
    ],
)
def test_close_no_code_refuses_a_story_changed_during_the_check(
    quiet, client, world, monkeypatch, field, value, detail
):
    root, _ = world
    sid = seed(client, root, work=False)
    real = workspaces.fetch_branch

    def fetch(*args, **kwargs):
        with session_scope(client.app.state.engine) as db:
            setattr(db.get(Story, sid), field, value)
        return real(*args, **kwargs)

    monkeypatch.setattr(workspaces, "fetch_branch", fetch)
    response = close(client, sid, reason="r")
    assert response.status_code == 409 and detail in response.text, response.text
    story = get(client, sid)
    assert story["status"] == (value if field == "status" else "human_review")
    assert not story["no_code_reason"]


def test_close_no_code_with_repo_credentials(quiet, client, world, monkeypatch):
    root, bare = world
    sid = seed(client, root, work=False)
    with session_scope(client.app.state.engine) as db:
        repo = Repo(name="r", clone_url=str(bare), cred_kind=RepoCredKind.TOKEN,
                    cred_blob=secretbox.encrypt("tok"))
        db.add(repo)
        db.flush()
        db.get(Project, db.get(Story, sid).project_id).primary_repo_id = repo.id
    real, askpass = workspaces._git, []

    def spy(path, *args, **kwargs):
        if args[0] == "fetch":
            askpass.append("GIT_ASKPASS" in (kwargs.get("env") or {}))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", spy)
    response = close(client, sid, reason="r")
    assert response.status_code == 200, response.text
    assert askpass and all(askpass)


@pytest.mark.parametrize("lost", [False, True])
def test_close_no_code_with_an_unreadable_token(client, world, tmp_path, lost):
    root, _ = world
    sid = seed(client, root, work=False)
    with session_scope(client.app.state.engine) as db:
        project = db.get(Project, db.get(Story, sid).project_id)
        project.pr_token_file = str(tmp_path / "missing")
    if lost:
        patches = runner.data_dir_for_artifacts() / "headless" / sid
        patches.mkdir(parents=True)
        (patches / "1-lost-work.patch").write_text("x\n")
    response = close(client, sid, reason="r")
    assert response.status_code == 409, response.text
    assert response.json()["detail"].startswith(
        "cannot close as no code: a lost-work patch exists"
        if lost
        else "cannot close as no code: the remote cannot be read: cannot read token file"
    )


def test_retry_landing_needs_an_approved_commit(pr):
    db, story, _ = pr
    story.status, story.approved_sha = StoryStatus.FAILED, None
    db.add(story)
    db.commit()
    with pytest.raises(HTTPException) as refused:
        stories._refuse_retry(db, story, "landing", False)
    assert refused.value.status_code == 409
    assert "approve again" in refused.value.detail


def test_retry_landing_keeps_the_approval(pr, client):
    db, story, _ = pr
    approved = story.approved_sha
    story.status = StoryStatus.FAILED
    db.add(story)
    db.commit()
    response = client.post(
        f"/api/v1/stories/{story.id}/retry", json={"stage": "landing", "by": "t"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["approved_sha"] == approved


def test_landed_diff_note_is_written_once_and_only_after_the_proof(pr, world):
    db, story, forge = pr
    root, _ = world
    forge.pull = {"merged": True, "merge_commit_sha": "f" * 40}
    poll(db, story)
    assert notes(db, story, "landed_diff_unchecked") == []
    project = db.get(Project, story.project_id)
    merge = land(root, "fubala/s1")
    for _ in range(2):
        runner._park_on_landed_diff(db, project, story, merge)
    assert notes(db, story, "landed_diff_unchecked") == [True]


# ---- auto-approve and migration ----------------------------------------------


def test_migration_copies_the_pushed_sha_of_stories_in_flight(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    SQLModel.metadata.create_all(engine)
    rows = {
        "landing": (StoryStatus.LANDING, None),
        "parked": (StoryStatus.HUMAN_REVIEW, "land failed: x"),
        "gate": (StoryStatus.HUMAN_REVIEW, None),
        "done": (StoryStatus.DONE, None),
    }
    with Session(engine) as db:
        for sid, (status, error) in rows.items():
            db.add(Story(id=sid, title=sid, status=status, error=error,
                         pushed_sha="abc"))
        db.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN approved_sha"))
    _add_missing_columns(engine)
    with Session(engine) as db:
        got = {sid: db.get(Story, sid).approved_sha for sid in rows}
        assert got == {"landing": "abc", "parked": "abc", "gate": None, "done": None}
        assert finish.merged_state(db.get(Story, "done")) == "not_checked"


@pytest.mark.parametrize("seeded_head", [True, False])
def test_remote_default_branch_names_the_branch(world, seeded_head):
    root, _ = world
    git(root, "fetch", "-q", "origin")
    if seeded_head:
        git(root, "remote", "set-head", "origin", "main")
    assert workspaces.remote_default_branch(str(root)) == "main"


def test_train_flush_waits_on_an_unknown_commit_check(client, world, monkeypatch):
    root, bare = world
    with session_scope(client.app.state.engine) as db:
        project = Project(name="p", root=str(root), delivery=ProjectDelivery.PUSH,
                          pr_base_branch="main")
        db.add(project)
        db.flush()
        story = Story(title="s", status=StoryStatus.LANDING, project_id=project.id)
        db.add(story)
        db.flush()
        sid = story.id
        batch = TrainBatch(project_id=project.id, state=TrainBatchState.FORMING,
                           story_ids=json.dumps([sid]))
        db.add(batch)
        db.flush()
        story.train_batch_id = batch.id
        git(root, "push", "-q", "origin",
            f"{branch_with(root, f'fubala/{sid}')}:refs/heads/fubala/{sid}")
        monkeypatch.setattr(finish, "check_commits", lambda *args: (None, []))
        train._flush(db, project, batch)
        assert (batch.state, story.status) == (
            TrainBatchState.FORMING, StoryStatus.LANDING,
        )
    assert git(bare, "branch", "--list", "train/*") == ""


# ---- the refusal before the merge --------------------------------------------


@pytest.fixture
def quiet(monkeypatch):
    """The app's own landing and train ticks stay out: the test drives them."""
    monkeypatch.setattr(runner.StoryRunner, "_poll_landing_sync", lambda self: None)
    monkeypatch.setattr(train, "train_tick", lambda db: None)


class MergingForge(Forge):
    """merge_pull records the call and really merges on the bare origin."""

    def __init__(self, bare):
        super().__init__()
        self.bare, self.merges = bare, []

    def combined_status(self, *a, **k):
        return "success"

    supports_land_job_off = False

    def ci_paths(self):
        return ()

    def pull_files(self, *a, **k):
        return []

    def branch_head(self, *a, **k):
        return None

    def merge_pull(self, base_url, repo, token, index, head_sha):
        self.merges.append(head_sha)
        tree = git(self.bare, "merge-tree", "--write-tree", "main", head_sha)
        merge = git(self.bare, "commit-tree", tree, "-p", "main", "-p", head_sha, "-m", "land")
        git(self.bare, "update-ref", "refs/heads/main", merge)

    def update_branch(self, *a, **k):
        raise forge_errors.PullRequestUpToDateError("up to date")


def extra_commit(root) -> str:
    """One more commit on fubala/s1 after the approval, pushed."""
    git(root, "checkout", "-q", "fubala/s1")
    extra = commit_file(root, "late.txt")
    git(root, "push", "-q", "origin", "fubala/s1")
    git(root, "checkout", "-q", "main")
    return extra


def land_directly(db, story, forge, head: str, path: str) -> None:
    """Reach one of the two places that call merge_pull."""
    if path == "outcome":
        project = db.get(Project, story.project_id)
        runner._land_merge_outcome(db, story, project, "t", head, forge.pull, {}, True)
        db.commit()
        db.refresh(story)
        return
    # green, unmerged past the dwell, and nothing to update
    story.pushed_sha = head
    story.land_state = f"{runner._LAND_GREEN_UNMERGED}:0:2000-01-01T00:00:00Z"
    db.add(story)
    db.commit()
    poll(db, story)


@pytest.mark.parametrize("path", ["outcome", "up_to_date"])
def test_no_merge_call_for_commits_after_the_approval(quiet, pr, world, monkeypatch, path):
    db, story, _ = pr
    root, bare = world
    forge = MergingForge(bare)
    monkeypatch.setattr("app.forge.forge_for", lambda project: forge)
    extra = extra_commit(root)
    main = git(bare, "rev-parse", "main")
    land_directly(db, story, forge, extra, path)
    assert forge.merges == []
    assert git(bare, "rev-parse", "main") == main
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == finish.extra_commits_error([extra])


@pytest.mark.parametrize("path", ["outcome", "up_to_date"])
def test_no_merge_call_while_the_commit_check_is_unknown(quiet, pr, world, monkeypatch, path):
    db, story, _ = pr
    root, bare = world
    forge = MergingForge(bare)
    monkeypatch.setattr("app.forge.forge_for", lambda project: forge)
    extra = extra_commit(root)
    main = git(bare, "rev-parse", "main")
    git(root, "remote", "set-url", "origin", str(bare.with_name("away.git")))
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    land_directly(db, story, forge, extra, path)
    assert forge.merges == []
    assert git(bare, "rev-parse", "main") == main
    assert story.status == StoryStatus.LANDING
    assert finish._waits[story.id][1] == 1  # the check was reached


def train_member(client, root, *, extra: bool):
    """A landing story in a forming batch: (project_id, story_id, batch_id)."""
    with session_scope(client.app.state.engine) as db:
        project = Project(name="p", root=str(root), delivery=ProjectDelivery.PUSH,
                          pr_base_branch="main")
        db.add(project)
        db.flush()
        story = Story(title="s", status=StoryStatus.LANDING, project_id=project.id)
        db.add(story)
        db.flush()
        branch = f"fubala/{story.id}"
        story.approved_sha = story.pushed_sha = branch_with(root, branch)
        if extra:
            git(root, "checkout", "-q", branch)
            commit_file(root, "late.txt")
            git(root, "checkout", "-q", "main")
        git(root, "push", "-q", "origin", branch)
        batch = TrainBatch(project_id=project.id, state=TrainBatchState.FORMING,
                           story_ids=json.dumps([story.id]))
        db.add(batch)
        db.flush()
        story.train_batch_id = batch.id
        return project.id, story.id, batch.id


def test_train_flush_bounces_commits_after_the_approval(quiet, client, world):
    root, bare = world
    pid, sid, bid = train_member(client, root, extra=True)
    with session_scope(client.app.state.engine) as db:
        train._flush(db, db.get(Project, pid), db.get(TrainBatch, bid))
        story = db.get(Story, sid)
        assert story.status == StoryStatus.HUMAN_REVIEW
        assert "approve again" in story.error
    assert git(bare, "branch", "--list", "train/*") == ""


# ---- confirm-landed ----------------------------------------------------------


def squash(root, ref: str) -> str:
    git(root, "merge", "-q", "--squash", ref)
    git(root, "commit", "-qm", "squash")
    publish(root)
    return git(root, "rev-parse", "main")


def test_confirm_refuses_an_unrelated_commit_after_the_work_landed(pr, world):
    db, story, _ = pr
    root, _ = world
    land(root, "fubala/s1")
    unrelated = commit_file(root, "other.txt")
    publish(root)
    assert finish.prove_confirm(db, story, unrelated).ok is False


@pytest.mark.parametrize("how", [land, squash])
def test_confirm_refuses_later_commits(pr, world, how):
    db, story, _ = pr
    root, _ = world
    extra_commit(root)
    proof = finish.prove_confirm(db, story, how(root, "fubala/s1"))
    assert proof.ok is False and "approve again" in proof.error, proof


def test_confirm_accepts_an_exact_squash(pr, world):
    db, story, _ = pr
    root, _ = world
    merge = squash(root, "fubala/s1")
    proof = finish.prove_confirm(db, story, merge)
    assert (proof.ok, proof.sha) == (True, merge), proof


def test_confirm_refusal_names_the_cause(client, pr, world):
    db, story, _ = pr
    root, _ = world
    extra_commit(root)
    merge = land(root, "fubala/s1")
    story.status, story.error = StoryStatus.HUMAN_REVIEW, "land failed: x"
    db.add(story)
    runner.record_event(db, story.id, "note", {"approved_files": ["fubala/s1.txt", "s1.txt"]})
    db.commit()
    response = client.post(
        f"/api/v1/stories/{story.id}/confirm-landed",
        json={"merge_sha": merge, "by": "t"},
    )
    assert response.status_code == 409 and "approve again" in response.text, response.text


# ---- a lasting unknown check, and a deleted target ---------------------------


def test_the_third_unknown_check_writes_one_note_and_shows(quiet, pr, world):
    db, story, forge = pr
    root, bare = world
    forge.pull["head_sha"] = extra_commit(root)
    git(root, "fetch", "-q", "origin")
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    away = bare.with_name("away.git")

    def waiting() -> list:
        return notes(db, story, "commit_check_unknown")

    bare.rename(away)
    poll(db, story)
    poll(db, story)
    assert waiting() == [] and finish.land_wait(story) is None
    away.rename(bare)
    forge.pull["head_sha"] = story.approved_sha  # a known answer resets
    poll(db, story)
    forge.pull["head_sha"] = git(bare, "rev-parse", "fubala/s1")
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    bare.rename(away)
    poll(db, story)
    poll(db, story)
    assert waiting() == []
    for _ in range(3):
        poll(db, story)
    assert waiting() == ["the remote cannot be read"]
    assert "the remote cannot be read" in runner.story_payload(story)["land_wait"]
    finish._waits.clear()  # a restart adds no second note
    for _ in range(3):
        poll(db, story)
    assert len(waiting()) == 1
    finish.note_commit_check(db, story, True, [])
    assert finish.land_wait(story) is None


def test_train_counts_a_dead_remote(quiet, client, world):
    root, bare = world
    pid, sid, bid = train_member(client, root, extra=False)
    bare.rename(bare.with_name("away.git"))
    with session_scope(client.app.state.engine) as db:
        for _ in range(4):
            train._flush(db, db.get(Project, pid), db.get(TrainBatch, bid))
        story = db.get(Story, sid)
        assert len(notes(db, story, "commit_check_unknown")) == 1
        assert finish.land_wait(story)
    assert get(client, sid)["status"] == "landing"


def test_a_deleted_target_branch_is_named(quiet, client, pr, world, monkeypatch):
    db, story, _ = pr
    root, bare = world
    git(root, "branch", "proto/x")
    git(root, "push", "-q", "origin", "proto/x")
    project = db.get(Project, story.project_id)
    project.pr_base_branch = "proto/x"
    batch = TrainBatch(project_id=project.id, state=TrainBatchState.OPEN,
                       story_ids=json.dumps([story.id]))
    db.add(batch)
    db.flush()
    story.train_batch_id = batch.id
    db.add(story)
    db.commit()
    git(bare, "update-ref", "-d", "refs/heads/proto/x")
    assert finish.unlanded_work(db, story) == (
        "the target branch origin/proto/x does not exist"
    )
    monkeypatch.setattr(train, "LAND_MISSING_MIN_DWELL", 0.0)
    for _ in range(2):
        train._land_batch(db, project, batch)
    db.refresh(story)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == "land failed: target branch proto/x does not exist on the remote"


# ---- git errors in ancestry checks are unknown ------------------------------


def break_ancestry(monkeypatch, old: str, new: str) -> list:
    """The git call that asks whether `new` holds `old` fails; returns the hits."""
    real, hits = workspaces._git, []
    calls = (
        ("merge-base", "--is-ancestor", old, new),
        ("rev-list", "--count", old, "--not", new),
    )

    def fake(root, *args, **kwargs):
        if args in calls:
            hits.append(args)
            raise workspaces.WorkspaceError("git failed: timed out")
        return real(root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", fake)
    return hits


def test_is_ancestor_is_none_on_a_git_error(world, monkeypatch):
    root, _ = world
    old = git(root, "rev-parse", "main")
    new = commit_file(root, "next.txt")
    assert workspaces.is_ancestor(str(root), old, new) is True
    assert workspaces.is_ancestor(str(root), new, old) is False
    hits = break_ancestry(monkeypatch, old, new)
    assert workspaces.is_ancestor(str(root), old, new) is None
    assert hits


@pytest.mark.parametrize("broken", ["approved", "side"])
def test_only_target_merges_is_unknown_on_a_git_error(world, monkeypatch, broken):
    root, _ = world
    approved = branch_with(root, "story")
    target = commit_file(root, "main2.txt")
    git(root, "checkout", "-q", "story")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in main")
    merged = git(root, "rev-parse", "HEAD")
    pair = (approved, merged) if broken == "approved" else (target, target)
    hits = break_ancestry(monkeypatch, *pair)
    assert workspaces.only_target_merges(str(root), approved, merged, ["main"]) == (None, [])
    assert hits
    if broken == "side":
        extra = commit_file(root, "late.txt")
        hits.clear()
        assert workspaces.only_target_merges(str(root), approved, extra, ["main"]) == (
            False, [extra],
        )
        assert hits


@pytest.mark.parametrize("how", [land, squash])
def test_prove_pr_is_unknown_on_a_git_error(quiet, pr, world, monkeypatch, how):
    db, story, forge = pr
    root, _ = world
    head = story.approved_sha
    merge = how(root, "fubala/s1")
    # land: (approved, second parent); squash: (approved, head)
    hits = break_ancestry(monkeypatch, head, head)
    proof = finish.prove_pr(db, story, merge, head)
    assert proof.ok is None, proof
    assert hits
    if how is land:
        hits.clear()
        forge.pull = {"merged": True, "merge_commit_sha": merge, "head_sha": head}
        poll(db, story)
        assert hits
        assert (story.status, story.merged) == (StoryStatus.LANDING, None)


def train_landing(root) -> tuple[str, str]:
    """fubala/s1 landed through a batch branch: (batch head, merge commit)."""
    git(root, "checkout", "-q", "-b", "train/b", "main")
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "train b: story s1")
    head = git(root, "rev-parse", "HEAD")
    return head, land(root, "train/b")


@pytest.mark.parametrize("check", ["merge_on_target", "pushed_in_landed", "pushed_in_base"])
def test_prove_member_is_unknown_on_a_git_error(pr, world, monkeypatch, check):
    db, story, _ = pr
    root, _ = world
    head, merge = train_landing(root)
    pair = {
        "merge_on_target": (merge, workspaces.tracking("main")),
        "pushed_in_landed": (story.pushed_sha, head),
        "pushed_in_base": (story.pushed_sha, story.base_ref),
    }[check]
    hits = break_ancestry(monkeypatch, *pair)
    proof = finish.prove_member(db, story, story.base_ref, merge, head)
    assert proof.ok is None, proof
    assert hits


def test_land_batch_keeps_a_member_landing_on_a_git_error(quiet, pr, world, monkeypatch):
    db, story, _ = pr
    root, _ = world
    head, merge = train_landing(root)
    project = db.get(Project, story.project_id)
    batch = TrainBatch(project_id=project.id, state=TrainBatchState.OPEN,
                       story_ids=json.dumps([story.id]))
    db.add(batch)
    db.flush()
    story.train_batch_id = batch.id
    db.add(story)
    db.commit()
    monkeypatch.setattr(train, "LAND_MISSING_MIN_DWELL", 0.0)
    hits = break_ancestry(monkeypatch, merge, workspaces.tracking("main"))
    for _ in range(2):
        train._land_batch(db, project, batch, merge, head)
    db.refresh(story)
    assert len(hits) == 2
    assert (story.status, story.merged) == (StoryStatus.LANDING, None)


def test_an_unknown_old_target_tip_is_not_extra(pr, world, monkeypatch):
    db, story, _ = pr
    root, _ = world
    tip = commit_file(root, "main2.txt")
    publish(root)
    finish.record_approval(db, story, story.approved_sha, "t")  # notes the tip
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in main")
    head = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "fubala/s1", "fubala/s1:main")
    hits = break_ancestry(monkeypatch, story.approved_sha, tip)
    proof = finish.prove_pr(db, story, head, head)
    assert proof.ok is None, proof
    assert hits


@pytest.mark.parametrize("landed", [False, True])
def test_check_approval_cannot_check_on_a_git_error(pr, world, monkeypatch, landed):
    db, story, _ = pr
    root, _ = world
    head = story.approved_sha
    if landed:
        land(root, "fubala/s1")
        hits = break_ancestry(monkeypatch, head, head)  # is_ancestor
    else:
        story.approved_sha = None
        hits = break_ancestry(monkeypatch, head, workspaces.tracking("main"))  # own_work
    with pytest.raises(workspaces.RemoteError) as refused:
        finish.check_approval(db, story, head)
    assert type(refused.value) is workspaces.RemoteError
    assert hits
