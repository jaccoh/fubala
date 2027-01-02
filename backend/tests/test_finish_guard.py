"""A code story is done only when git proves the merge (finish.py)."""

import ast
import json
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException
from finish_guard_helpers import approve, commit_file, get, git, seed
from sqlalchemy import create_engine, event, text
from sqlmodel import Session, SQLModel, select

from app import (
    finish,
    forge_errors,
    gate_decisions,
    runner,
    secretbox,
    train,
    workspaces,
)
from app.db import session_scope
from app.main import _add_missing_columns
from app.models import (
    Epic,
    EpicEvent,
    Project,
    ProjectDelivery,
    Repo,
    RepoCredKind,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
)
from app.routers import stories

APP = Path(__file__).resolve().parent.parent / "app"


# ---- the guard ---------------------------------------------------------------


@pytest.mark.parametrize("proof", [None, finish.Proof(None), finish.Proof(False)])
def test_unproven_code_story_is_never_done(guard_client, proof):
    with Session(guard_client.app.state.engine) as db:
        story = Story(title="s", status=StoryStatus.LANDING)
        assert finish.set_final(db, story, StoryStatus.DONE, proof=proof) is False
        assert story.status == StoryStatus.LANDING
        assert story.merged is (False if proof and proof.ok is False else None)


def test_proven_code_story_and_other_kinds(guard_client):
    with Session(guard_client.app.state.engine) as db:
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


def test_merge_fields_cannot_be_set_by_a_client(guard_client):
    body = {"title": "s", "merged": True, "approved_sha": "a", "no_code_reason": "r"}
    assert guard_client.post("/api/v1/stories", json=body).status_code == 422
    sid = guard_client.post("/api/v1/stories", json={"title": "s"}).json()["id"]
    guard_client.patch(f"/api/v1/stories/{sid}", json=body)
    story = get(guard_client, sid)
    assert (story["merged"], story["approved_sha"], story["no_code_reason"]) == (
        None, None, None,
    )


# ---- approve -----------------------------------------------------------------


@pytest.mark.parametrize("delivery", [ProjectDelivery.MERGE, ProjectDelivery.PUSH])
def test_empty_branch_is_refused_twice(guard_client, guard_world, delivery):
    root, bare = guard_world
    sid = seed(guard_client, root, delivery, work=False)
    for _ in range(2):
        response = approve(guard_client, sid)
        assert response.status_code == 409, response.text
        story = get(guard_client, sid)
        assert story["status"] == "human_review"
        assert story["error"] == finish.NO_CHANGES
        assert story["approved_sha"] is None and story["merged"] is not True
    assert git(bare, "branch", "--list", "fubala/*") == ""


@pytest.mark.parametrize("delivery", [ProjectDelivery.MERGE, ProjectDelivery.PUSH])
def test_branch_with_only_a_target_merge_is_refused(guard_client, guard_world, delivery):
    root, _ = guard_world
    sid = seed(guard_client, root, delivery, work=False)
    commit_file(root, "other.txt")
    git(root, "push", "-q", "origin", "main")
    git(workspaces.worktree_path(str(root), sid), "merge", "-q", "--no-ff", "main",
        "-m", "merge main")
    assert approve(guard_client, sid).status_code == 409
    assert get(guard_client, sid)["error"] == finish.NO_CHANGES


def test_merge_delivery_parks_until_the_target_is_pushed(guard_client, guard_world):
    root, _ = guard_world
    sid = seed(guard_client, root)
    assert approve(guard_client, sid).status_code == 200
    story = get(guard_client, sid)
    assert story["status"] == "human_review"
    assert "push main, then approve again" in story["error"]
    assert story["merged_state"] == "no" and story["approved_sha"]
    git(root, "push", "-q", "origin", "main")
    assert approve(guard_client, sid).status_code == 200
    story = get(guard_client, sid)
    assert (story["status"], story["merged"], story["merged_branch"]) == (
        "done", True, "main",
    )
    assert story["merged_sha"] == story["approved_sha"]


def test_merge_delivery_landed_sha_ignores_unpushed_commits(guard_client, guard_world):
    root, bare = guard_world
    sid = seed(guard_client, root)
    assert approve(guard_client, sid).status_code == 200
    git(root, "push", "-q", "origin", "main")
    extra = commit_file(root, "unpushed.txt")
    assert approve(guard_client, sid).status_code == 200
    with session_scope(guard_client.app.state.engine) as db:
        story = db.get(Story, sid)
        assert story.status == StoryStatus.DONE
        assert story.landed_sha == story.merged_sha
        assert story.landed_sha != extra
        git(bare, "merge-base", "--is-ancestor", story.landed_sha, "main")


def test_push_only_parks_until_merged(guard_client, guard_world):
    root, bare = guard_world
    sid = seed(guard_client, root, ProjectDelivery.PUSH)
    assert approve(guard_client, sid).status_code == 200
    story = get(guard_client, sid)
    assert story["status"] == "human_review" and "not merged into main" in story["error"]
    git(bare, "update-ref", "refs/heads/main", story["pushed_sha"])
    assert approve(guard_client, sid).status_code == 200
    assert get(guard_client, sid)["status"] == "done"


@pytest.mark.parametrize("delivery", [ProjectDelivery.MERGE, ProjectDelivery.PUSH])
def test_remote_down_parks_and_a_retry_succeeds(guard_client, guard_world, delivery, monkeypatch):
    monkeypatch.setattr(workspaces, "PUSH_BACKOFF_BASE", 0.0)
    root, bare = guard_world
    sid = seed(guard_client, root, delivery)
    head = git(root, "rev-parse", "HEAD")
    away = bare.with_name("away.git")
    bare.rename(away)
    response = approve(guard_client, sid)
    assert response.status_code == 409 and "push failed" in response.text
    story = get(guard_client, sid)
    assert story["status"] == "human_review"
    assert story["error"].startswith("land failed: push failed:")
    assert story["approved_sha"] is None
    assert git(root, "rev-parse", "HEAD") == head
    assert workspaces.worktree_exists(str(root), sid)
    away.rename(bare)
    assert approve(guard_client, sid).status_code == 200


def test_merge_delivery_without_origin_leaves_root_alone(guard_client, guard_world):
    root, _ = guard_world
    git(root, "remote", "remove", "origin")
    sid = seed(guard_client, root)
    head = git(root, "rev-parse", "HEAD")
    assert approve(guard_client, sid).status_code == 409
    assert git(root, "rev-parse", "HEAD") == head


# ---- no code -----------------------------------------------------------------


def close(client, sid, **body):
    return client.post(
        f"/api/v1/stories/{sid}/close-no-code", json={"by": "t", **body}
    )


def test_close_no_code(guard_client, guard_world):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    assert close(guard_client, sid, reason="  ").status_code == 422
    assert close(guard_client, sid, reason="already on main").status_code == 200
    story = get(guard_client, sid)
    assert (story["status"], story["merged"], story["merged_state"]) == (
        "done", False, "no_code",
    )
    assert story["no_code_reason"] == "already on main"


def test_close_no_code_refused_with_unmerged_work(guard_client, guard_world):
    root, _ = guard_world
    sid = seed(guard_client, root)
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 409 and "uncommitted" in response.text
    git(workspaces.worktree_path(str(root), sid), "add", "-A")
    git(workspaces.worktree_path(str(root), sid), "commit", "-qm", "work")
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 409 and "not on origin/main" in response.text


def test_close_no_code_only_by_the_coordinator_among_agents(guard_client, guard_world, monkeypatch):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    with session_scope(guard_client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).coordinator = "lead"
    monkeypatch.setattr("app.auth.caller_role", lambda request: "agent")
    assert close(guard_client, sid, reason="r").status_code == 403
    assert get(guard_client, sid)["status"] == "human_review"
    response = guard_client.post(
        f"/api/v1/stories/{sid}/close-no-code", json={"by": "lead", "reason": "r"}
    )
    assert response.status_code == 200 and response.json()["merged"] is False


def test_a_refused_approve_keeps_the_earlier_approval(guard_client, guard_world):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    earlier = "d" * 40
    with session_scope(guard_client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.approved_sha, story.merged = earlier, False
        story.merged_sha, story.merged_branch = "e" * 40, "main"
    assert approve(guard_client, sid).status_code == 409
    story = get(guard_client, sid)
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


def test_only_target_merges_and_own_work(guard_world):
    root, _ = guard_world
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
def test_squash_merge_is_proven_only_when_the_tree_matches(guard_client, guard_world, changed):
    root, _ = guard_world
    head = branch_with(root, "story")
    git(root, "merge", "-q", "--squash", "story")
    if changed:
        (root / "story.txt").write_text("edited by hand\n")
        git(root, "add", "-A")
    git(root, "commit", "-qm", "squash")
    publish(root)
    squash = git(root, "rev-parse", "main")
    with Session(guard_client.app.state.engine) as db:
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
def pr(guard_client, guard_world, tmp_path, monkeypatch):
    """A landing story with an open PR on a pushed branch: (db, story, forge)."""
    root, _ = guard_world
    forge = Forge()
    monkeypatch.setattr("app.forge.forge_for", lambda project: forge)
    token = tmp_path / "token"
    token.write_text("t\n")
    base = git(root, "rev-parse", "main")
    head = branch_with(root, "fubala/s1")
    git(root, "push", "-q", "origin", "fubala/s1")
    with Session(guard_client.app.state.engine) as db:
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


def test_merged_pr_is_done_after_an_unreachable_poll(pr, guard_world):
    db, story, forge = pr
    root, bare = guard_world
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
    assert story.landed_sha == merge


def test_pr_merged_at_an_older_head_parks_with_both_shas(pr, guard_world):
    db, story, forge = pr
    root, _ = guard_world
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


def test_merge_commit_not_on_target_dwells_then_parks(pr, guard_world, monkeypatch):
    db, story, forge = pr
    forge.pull = {"merged": True, "merge_commit_sha": "f" * 40}
    poll(db, story)
    assert story.status == StoryStatus.LANDING
    monkeypatch.setattr(train, "LAND_MISSING_MIN_DWELL", 0.0)
    poll(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == f"land failed: merge commit {'f' * 40} not found on main"


def test_commits_after_the_approval_return_to_the_gate(pr, guard_world):
    db, story, forge = pr
    root, _ = guard_world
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


def test_migrated_rows_without_an_approval_note(pr, guard_world):
    """No M: the fallback needs own work after landing for an unconfirmed sha."""
    db, story, _ = pr
    root, _ = guard_world
    # a fast-forwarded branch sits on the target's first-parent line
    git(root, "push", "-q", "origin", f"{story.approved_sha}:refs/heads/main")
    proof = finish.prove_pr(db, story, None, None)
    assert (proof.ok, proof.why) == (False, "no_changes")


@pytest.mark.parametrize("with_merge_sha", [True, False])
def test_migrated_row_with_own_work_is_proven(pr, guard_world, with_merge_sha):
    db, story, _ = pr
    root, _ = guard_world
    merge = land(root, "fubala/s1")
    proof = finish.prove_pr(
        db, story, merge if with_merge_sha else None, story.approved_sha
    )
    assert proof.ok is True, proof


def test_train_member_proofs(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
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


def test_train_member_through_a_squash(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    head = story.pushed_sha
    git(root, "merge", "-q", "--squash", "fubala/s1")
    git(root, "commit", "-qm", "squash")
    publish(root)
    squash = git(root, "rev-parse", "main")
    proof = finish.prove_member(db, story, story.base_ref, squash, head)
    assert (proof.ok, proof.sha) == (True, squash), proof


def prove_named(db, story, sha: str) -> finish.Proof:
    return finish.confirm_proof(finish.confirm_context(db, story), sha)


def test_confirm_needs_a_remote_commit_with_the_approved_work(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    local_only = commit_file(root, "local.txt")
    assert prove_named(db, story, local_only).ok is False
    git(root, "reset", "-q", "--hard", "HEAD~1")
    unrelated = commit_file(root, "other.txt")
    publish(root)
    assert prove_named(db, story, unrelated).ok is False
    merge = land(root, "fubala/s1")
    assert prove_named(db, story, merge[:10]).sha == merge


def notes(db, story, key: str) -> list:
    return [n.get("cause", n[key]) for n in finish.note_events(db, story.id) if key in n]


def test_note_events_skips_unreadable_rows(guard_client):
    deep = '{"a":' * 100_000 + "1" + "}" * 100_000
    with Session(guard_client.app.state.engine) as db:
        db.add(Story(id="s1", title="s"))
        db.commit()
        for data in ('{"n": 1}', "{broken", "[]", deep, "{}", '{"n": 2}'):
            db.add(StoryEvent(story_id="s1", kind="note", data=data))
        db.commit()
        assert finish.note_events(db, "s1") == [{"n": 1}, {}, {"n": 2}]


# ---- work that came in after the approval ------------------------------------


def merge_unapproved_side_branch(root) -> None:
    """fubala/s1 takes in a branch nobody approved; ends checked out on it."""
    branch_with(root, "side")
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "side", "-m", "take in side")


def test_a_side_branch_merged_after_approval_is_unproven_once_landed(pr, guard_world):
    db, story, forge = pr
    root, _ = guard_world
    merge_unapproved_side_branch(root)
    head = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "fubala/s1")
    merge = land(root, "fubala/s1")
    forge.pull = {"merged": True, "merge_commit_sha": merge, "head_sha": head}
    poll(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW and story.merged is False
    assert story.error == finish.extra_commits_error([head])


@pytest.mark.parametrize("side", [False, True])
def test_fast_forward_landing(pr, guard_world, side):
    db, story, _ = pr
    root, _ = guard_world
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


def test_train_member_with_a_side_branch_after_approval(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    merge_unapproved_side_branch(root)
    story.pushed_sha = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "-q", "-b", "train/b", "main")
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "train b: story s1")
    head = git(root, "rev-parse", "HEAD")
    merge = land(root, "train/b")
    proof = finish.prove_member(db, story, story.base_ref, merge, head)
    assert (proof.ok, proof.why) == (False, "extra"), proof


def test_merge_tree_error_is_unknown_and_a_conflict_is_false(guard_world):
    root, _ = guard_world
    ours = branch_with(root, "a")
    git(root, "checkout", "-q", "-b", "b", "main")
    theirs = commit_file(root, "a.txt", "other\n")
    assert workspaces.merged_tree_matches(str(root), ours, theirs, ours) is False
    git(root, "checkout", "-q", "--orphan", "c")
    unrelated = commit_file(root, "c.txt")
    assert workspaces.merged_tree_matches(str(root), ours, unrelated, ours) is None


def test_first_approve_on_a_target_branch_that_origin_lacks(guard_client, guard_world):
    root, bare = guard_world
    git(root, "branch", "proto/x")
    sid = seed(guard_client, root)
    with session_scope(guard_client.app.state.engine) as db:
        epic = Epic(title="e", target_branch="proto/x")
        db.add(epic)
        db.flush()
        db.get(Story, sid).epic_id = epic.id
    assert approve(guard_client, sid).status_code == 200
    story = get(guard_client, sid)
    assert story["approved_sha"] and "push proto/x" in story["error"], story
    git(root, "push", "-q", "origin", "proto/x")
    assert approve(guard_client, sid).status_code == 200
    story = get(guard_client, sid)
    assert (story["status"], story["merged_branch"]) == ("done", "proto/x")
    with session_scope(guard_client.app.state.engine) as db:
        assert db.get(Story, sid).landed_sha is None
    assert git(bare, "rev-parse", "proto/x") != git(bare, "rev-parse", "main")


def test_close_no_code_without_an_origin(guard_client, guard_world):
    root, _ = guard_world
    git(root, "remote", "remove", "origin")
    sid = seed(guard_client, root)
    wt = workspaces.worktree_path(str(root), sid)
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "work")
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 409 and "not on main" in response.text
    git(root, "merge", "-q", "--no-ff", f"fubala/{sid}", "-m", "by hand")
    assert close(guard_client, sid, reason="r").status_code == 200


def test_close_no_code_runs_git_without_a_session(quiet, guard_client, guard_world, monkeypatch):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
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
    engine = guard_client.app.state.engine
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    try:
        response = close(guard_client, sid, reason="r")
    finally:
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "checkin", checkin)
    assert response.status_code == 200, response.text
    assert {name for name, _ in calls} == {"fetch_branch", "current_branch"}
    assert not any(holding for _, holding in calls), calls


def test_close_promote_story_runs_git_without_a_session(
    quiet, guard_client, guard_world, monkeypatch
):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    git(root, "branch", "proto/x")
    engine = guard_client.app.state.engine
    with session_scope(engine) as db:
        epic = Epic(title="e", target_branch="proto/x")
        db.add(epic)
        db.flush()
        db.get(Story, sid).promote_of_epic = epic_id = epic.id
    opened: dict[Session, int] = {}  # open session -> the thread that made it
    calls: list[bool] = []

    class Tracked(Session):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            opened[self] = threading.get_ident()

        def close(self):
            super().close()
            opened.pop(self, None)

    real = workspaces._git

    def spy(*args, **kwargs):
        calls.append(threading.get_ident() in list(opened.values()))
        return real(*args, **kwargs)

    monkeypatch.setattr("app.db.Session", Tracked)
    monkeypatch.setattr(workspaces, "_git", spy)
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 200, response.text
    assert calls and not any(calls)
    assert git(root, "for-each-ref", "refs/heads/proto/x") == ""
    with Session(engine) as db:
        assert db.get(Epic, epic_id).status == "done"
        events = db.exec(select(EpicEvent).where(EpicEvent.epic_id == epic_id)).all()
    assert [e.kind for e in events].count("promote_branch_deleted") == 1


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("status", StoryStatus.SUPERSEDED, "only stories in human review"),
        ("base_ref", "f" * 40, "the story changed during the check"),
    ],
)
def test_close_no_code_refuses_a_story_changed_during_the_check(
    quiet, guard_client, guard_world, monkeypatch, field, value, detail
):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    real = workspaces.fetch_branch

    def fetch(*args, **kwargs):
        with session_scope(guard_client.app.state.engine) as db:
            setattr(db.get(Story, sid), field, value)
        return real(*args, **kwargs)

    monkeypatch.setattr(workspaces, "fetch_branch", fetch)
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 409 and detail in response.text, response.text
    story = get(guard_client, sid)
    assert story["status"] == (value if field == "status" else "human_review")
    assert not story["no_code_reason"]


def test_close_no_code_with_repo_credentials(quiet, guard_client, guard_world, monkeypatch):
    root, bare = guard_world
    sid = seed(guard_client, root, work=False)
    with session_scope(guard_client.app.state.engine) as db:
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
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 200, response.text
    assert askpass and all(askpass)


@pytest.mark.parametrize("lost", [False, True])
def test_close_no_code_with_an_unreadable_token(guard_client, guard_world, tmp_path, lost):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    with session_scope(guard_client.app.state.engine) as db:
        project = db.get(Project, db.get(Story, sid).project_id)
        project.pr_token_file = str(tmp_path / "missing")
    if lost:
        patches = runner.data_dir_for_artifacts() / "headless" / sid
        patches.mkdir(parents=True)
        (patches / "1-lost-work.patch").write_text("x\n")
    response = close(guard_client, sid, reason="r")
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


def test_retry_landing_keeps_the_approval(pr, guard_client):
    db, story, _ = pr
    approved = story.approved_sha
    story.status = StoryStatus.FAILED
    db.add(story)
    db.commit()
    response = guard_client.post(
        f"/api/v1/stories/{story.id}/retry", json={"stage": "landing", "by": "t"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["approved_sha"] == approved


def test_landed_diff_note_is_written_once_and_only_after_the_proof(pr, guard_world):
    db, story, forge = pr
    root, _ = guard_world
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
def test_remote_default_branch_names_the_branch(guard_world, seeded_head):
    root, _ = guard_world
    git(root, "fetch", "-q", "origin")
    if seeded_head:
        git(root, "remote", "set-head", "origin", "main")
    assert workspaces.remote_default_branch(str(root)) == "main"


def test_train_flush_waits_on_an_unknown_commit_check(guard_client, guard_world, monkeypatch):
    root, bare = guard_world
    with session_scope(guard_client.app.state.engine) as db:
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
def test_no_merge_call_for_commits_after_the_approval(quiet, pr, guard_world, monkeypatch, path):
    db, story, _ = pr
    root, bare = guard_world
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
def test_no_merge_call_while_the_commit_check_is_unknown(quiet, pr, guard_world, monkeypatch, path):
    db, story, _ = pr
    root, bare = guard_world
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


def test_train_flush_bounces_commits_after_the_approval(quiet, guard_client, guard_world):
    root, bare = guard_world
    pid, sid, bid = train_member(guard_client, root, extra=True)
    with session_scope(guard_client.app.state.engine) as db:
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


def test_confirm_refuses_an_unrelated_commit_after_the_work_landed(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    land(root, "fubala/s1")
    unrelated = commit_file(root, "other.txt")
    publish(root)
    assert prove_named(db, story, unrelated).ok is False


@pytest.mark.parametrize("how", [land, squash])
def test_confirm_refuses_later_commits(pr, guard_world, how):
    db, story, _ = pr
    root, _ = guard_world
    extra_commit(root)
    proof = prove_named(db, story, how(root, "fubala/s1"))
    assert proof.ok is False and "approve again" in proof.error, proof


def test_confirm_accepts_an_exact_squash(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    merge = squash(root, "fubala/s1")
    proof = prove_named(db, story, merge)
    assert (proof.ok, proof.sha) == (True, merge), proof


def test_confirm_refusal_names_the_cause(guard_client, pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    extra_commit(root)
    merge = land(root, "fubala/s1")
    story.status, story.error = StoryStatus.HUMAN_REVIEW, "land failed: x"
    db.add(story)
    runner.record_event(db, story.id, "note", {"approved_files": ["fubala/s1.txt", "s1.txt"]})
    db.commit()
    response = guard_client.post(
        f"/api/v1/stories/{story.id}/confirm-landed",
        json={"merge_sha": merge, "by": "t"},
    )
    assert response.status_code == 409 and "approve again" in response.text, response.text


def failed_landing(db, story) -> None:
    """Park the story of `pr` as a failed land that may be confirmed."""
    story.status, story.error = StoryStatus.HUMAN_REVIEW, "land failed: x"
    db.add(story)
    runner.record_event(db, story.id, "note", {"approved_files": ["fubala/s1.txt", "s1.txt"]})
    db.commit()


def confirm(client, sid: str, sha: str):
    return client.post(f"/api/v1/stories/{sid}/confirm-landed", json={"merge_sha": sha, "by": "t"})


@pytest.mark.parametrize("fallback", [False, True])
def test_confirm_runs_git_without_a_session(
    quiet, guard_client, pr, guard_world, monkeypatch, fallback
):
    db, story, _ = pr
    root, _ = guard_world
    if fallback:  # a squash with a later commit reaches the branch-tip fallback
        extra_commit(root)
        merge = squash(root, "fubala/s1")
    else:
        merge = land(root, "fubala/s1")
    failed_landing(db, story)
    sid = story.id
    db.commit()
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

    watch("verify_landed")
    watch("fetch_branch")
    engine = guard_client.app.state.engine
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    try:
        response = confirm(guard_client, sid, merge)
    finally:
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "checkin", checkin)
    if fallback:
        assert response.status_code == 409 and "approve again" in response.text, response.text
    else:
        assert response.status_code == 200, response.text
    assert {name for name, _ in calls} == {"verify_landed", "fetch_branch"}
    assert not any(holding for _, holding in calls), calls


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("approved_sha", "f" * 40, "the approval changed during the check; try again"),
        ("status", StoryStatus.SUPERSEDED, "only a human_review story"),
        ("error", "other", "only a human_review story"),
    ],
)
def test_confirm_refuses_a_story_changed_during_the_check(
    quiet, guard_client, pr, guard_world, monkeypatch, field, value, detail
):
    db, story, _ = pr
    root, _ = guard_world
    merge = land(root, "fubala/s1")
    failed_landing(db, story)
    sid = story.id
    before = {name: getattr(story, name) for name in ("status", "error", "approved_sha")}
    db.commit()
    real = workspaces.fetch_branch

    def fetch(*args, **kwargs):
        with session_scope(guard_client.app.state.engine) as other:
            setattr(other.get(Story, sid), field, value)
        return real(*args, **kwargs)

    monkeypatch.setattr(workspaces, "fetch_branch", fetch)
    response = confirm(guard_client, sid, merge)
    assert response.status_code == 409 and detail in response.text, response.text
    db.refresh(story)
    assert {name: getattr(story, name) for name in before} == {**before, field: value}
    assert story.merged is not True
    assert notes(db, story, "confirm_landed") == []


def test_confirm_with_an_unreadable_token(quiet, guard_client, pr, guard_world, tmp_path):
    db, story, _ = pr
    root, _ = guard_world
    merge = land(root, "fubala/s1")
    failed_landing(db, story)
    db.get(Project, story.project_id).pr_token_file = str(tmp_path / "missing")
    db.commit()
    response = confirm(guard_client, story.id, merge)
    assert response.status_code == 409, response.text
    assert response.json()["detail"].startswith(
        f"{merge} does not prove the approved commit {story.approved_sha} is on main: "
        "cannot read token file"
    )


def test_confirm_with_repo_credentials(quiet, guard_client, pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, bare = guard_world
    merge = land(root, "fubala/s1")
    failed_landing(db, story)
    repo = Repo(name="r", clone_url=str(bare), cred_kind=RepoCredKind.TOKEN,
                cred_blob=secretbox.encrypt("tok"))
    db.add(repo)
    db.flush()
    db.get(Project, story.project_id).primary_repo_id = repo.id
    db.commit()
    real, askpass = workspaces._git, []

    def spy(path, *args, **kwargs):
        # the proof's fetches name a refspec; verify_landed's does not
        if args[0] == "fetch" and args[-1].startswith("+"):
            askpass.append("GIT_ASKPASS" in (kwargs.get("env") or {}))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", spy)
    response = confirm(guard_client, story.id, merge)
    assert response.status_code == 200, response.text
    assert askpass and all(askpass)


# ---- a lasting unknown check, and a deleted target ---------------------------


def test_the_third_unknown_check_writes_one_note_and_shows(quiet, pr, guard_world):
    db, story, forge = pr
    root, bare = guard_world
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


def test_one_unknown_note_per_approval(quiet, pr):
    db, story, _ = pr
    finish.note_unknown(db, story, finish.Proof(None, why="x"))
    finish.note_unknown(db, story, finish.Proof(None, why="y"))
    assert notes(db, story, "proof_unknown") == ["x"]
    story.approved_sha = "f" * 40
    db.add(story)
    db.commit()
    finish.note_unknown(db, story, finish.Proof(None, why="z"))
    assert notes(db, story, "proof_unknown") == ["x", "z"]
    for _ in range(3):
        finish.note_commit_check(db, story, None, ["w"])
    assert notes(db, story, "commit_check_unknown") == ["w"]


def test_train_counts_a_dead_remote(quiet, guard_client, guard_world):
    root, bare = guard_world
    pid, sid, bid = train_member(guard_client, root, extra=False)
    bare.rename(bare.with_name("away.git"))
    with session_scope(guard_client.app.state.engine) as db:
        for _ in range(4):
            train._flush(db, db.get(Project, pid), db.get(TrainBatch, bid))
        story = db.get(Story, sid)
        assert len(notes(db, story, "commit_check_unknown")) == 1
        assert finish.land_wait(story)
    assert get(guard_client, sid)["status"] == "landing"


def test_a_deleted_target_branch_is_named(quiet, guard_client, pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, bare = guard_world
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
    assert finish.unlanded(story.id, finish.no_code_context(db, story)) == (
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


def break_read(monkeypatch, ref: str) -> list:
    """Reading `ref` fails, in both call forms; returns the hits."""
    real, hits = workspaces._git, []

    def fake(root, *args, **kwargs):
        if args[0] in ("rev-parse", "for-each-ref") and args[-1] in (ref, f"{ref}^{{commit}}"):
            hits.append(args)
            raise workspaces.WorkspaceError("git failed: timed out")
        return real(root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", fake)
    return hits


def test_is_ancestor_is_none_on_a_git_error(guard_world, monkeypatch):
    root, _ = guard_world
    old = git(root, "rev-parse", "main")
    new = commit_file(root, "next.txt")
    assert workspaces.is_ancestor(str(root), old, new) is True
    assert workspaces.is_ancestor(str(root), new, old) is False
    hits = break_ancestry(monkeypatch, old, new)
    assert workspaces.is_ancestor(str(root), old, new) is None
    assert hits


@pytest.mark.parametrize("broken", ["approved", "side"])
def test_only_target_merges_is_unknown_on_a_git_error(guard_world, monkeypatch, broken):
    root, _ = guard_world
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
def test_prove_pr_is_unknown_on_a_git_error(quiet, pr, guard_world, monkeypatch, how):
    db, story, forge = pr
    root, _ = guard_world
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
def test_prove_member_is_unknown_on_a_git_error(pr, guard_world, monkeypatch, check):
    db, story, _ = pr
    root, _ = guard_world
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


def test_land_batch_keeps_a_member_landing_on_a_git_error(quiet, pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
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


def test_an_unknown_old_target_tip_is_not_extra(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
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
def test_check_approval_cannot_check_on_a_git_error(pr, guard_world, monkeypatch, landed):
    db, story, _ = pr
    root, _ = guard_world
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


@pytest.mark.parametrize("call", ["sha", "pr"])
def test_on_target_is_unknown_on_a_failed_read(pr, guard_world, monkeypatch, call):
    db, story, _ = pr
    root, _ = guard_world
    land(root, "fubala/s1")
    hits = break_read(monkeypatch, story.approved_sha)
    if call == "sha":
        proof = finish.prove_sha(db, story)
    else:
        proof = finish.prove_pr(db, story, None, None)
    assert proof.ok is None, proof
    assert hits


def test_old_tips_are_unknown_on_a_failed_read(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
    commit_file(root, "a2.txt")
    publish(root)
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in A")
    git(root, "checkout", "-q", "main")
    tip = commit_file(root, "b2.txt")
    publish(root)
    finish.record_approval(db, story, story.approved_sha, "t")  # notes the tip
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in B")
    head = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "fubala/s1", "fubala/s1:main")
    hits = break_read(monkeypatch, tip)
    proof = finish.prove_pr(db, story, head, head)
    assert proof.ok is None, proof
    assert hits


def test_landed_head_is_unknown_on_a_failed_read(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
    extra = extra_commit(root)
    merge = squash(root, "fubala/s1")
    hits = break_read(monkeypatch, extra)
    proof = finish.prove_pr(db, story, merge, extra)
    assert proof.ok is None, proof
    assert hits


def test_pr_merge_commit_is_unknown_on_a_failed_read(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
    merge = land(root, "fubala/s1")
    real, broken = finish._fetch, []

    def fetch(ctx, branch=None):
        result = real(ctx, branch)
        if branch == "fubala/s1":  # `_on_target` has read the merge sha by now
            broken.append(break_read(monkeypatch, merge))
        return result

    monkeypatch.setattr(finish, "_fetch", fetch)
    proof = finish.prove_pr(db, story, merge, None)
    assert proof.ok is None, proof
    assert broken and broken[0]


def test_prove_member_is_unknown_on_a_failed_merge_read(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
    head, merge = train_landing(root)
    hits = break_read(monkeypatch, merge)
    proof = finish.prove_member(db, story, story.base_ref, merge, head)
    assert proof.ok is None, proof
    assert hits


def test_prove_member_is_unknown_on_a_failed_batch_head_read(
    pr, guard_world, monkeypatch
):
    db, story, _ = pr
    root, _ = guard_world
    merge = squash(root, "fubala/s1")
    hits = break_read(monkeypatch, story.pushed_sha)
    proof = finish.prove_member(db, story, story.base_ref, merge, story.pushed_sha)
    assert proof.ok is None, proof
    assert hits


def test_confirm_is_unknown_on_a_failed_tip_read(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
    extra_commit(root)
    merge = squash(root, "fubala/s1")
    hits = break_read(monkeypatch, TRACKING_HEAD)
    proof = prove_named(db, story, merge)
    assert proof.ok is None, proof
    assert hits


def test_check_approval_cannot_check_on_a_failed_local_read(pr, monkeypatch):
    db, story, _ = pr
    hits = break_read(monkeypatch, "refs/heads/main")
    with pytest.raises(workspaces.RemoteError) as refused:
        finish.check_approval(db, story, story.approved_sha)
    assert type(refused.value) is workspaces.RemoteError
    assert hits


def test_fetched_head_cannot_tell_on_a_failed_read(pr, monkeypatch):
    db, story, _ = pr
    hits = break_read(monkeypatch, TRACKING_HEAD)
    with pytest.raises(workspaces.RemoteError) as refused:
        finish.fetched_head(db, story)
    assert type(refused.value) is workspaces.RemoteError
    assert hits


def test_check_commits_is_unknown_on_a_failed_approved_read(
    pr, guard_world, monkeypatch
):
    db, story, _ = pr
    root, _ = guard_world
    extra = extra_commit(root)
    hits = break_read(monkeypatch, story.approved_sha)
    ok, cause = finish.check_commits(db, story, extra)
    assert ok is None, cause
    assert "git failed: timed out" in cause[0]
    assert hits


# ---- an absent commit keeps its verdict -------------------------------------
# a PR's absent merge commit: test_merge_commit_not_on_target_dwells_then_parks

ABSENT = "f" * 40


def test_an_absent_approved_commit_is_not_on_the_target(pr):
    db, story, _ = pr
    story.approved_sha = ABSENT
    proof = finish.prove_sha(db, story)
    assert (proof.ok, proof.why) == (False, "unmerged"), proof
    proof = finish.prove_pr(db, story, None, None)
    assert (proof.ok, proof.why) == (False, "missing"), proof


def test_an_absent_old_tip_is_skipped(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    commit_file(root, "main2.txt")
    publish(root)
    finish.record_approval(db, story, story.approved_sha, "t")  # notes the tip
    story.land_base_sha = ABSENT
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "merge", "-q", "--no-ff", "main", "-m", "take in main")
    head = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "fubala/s1", "fubala/s1:main")
    proof = finish.prove_pr(db, story, head, head)
    assert proof.ok is True, proof


def test_an_absent_pr_head_on_a_squash_is_a_mismatch(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    merge = squash(root, "fubala/s1")
    proof = finish.prove_pr(db, story, merge, ABSENT)
    assert (proof.ok, proof.why) == (False, "mismatch"), proof


@pytest.mark.parametrize("gone", ["merge", "batch_head"])
def test_an_absent_commit_leaves_a_member_absent(pr, guard_world, gone):
    db, story, _ = pr
    root, _ = guard_world
    merge = squash(root, "fubala/s1")
    head = story.pushed_sha
    if gone == "merge":
        merge = ABSENT
    else:
        head = ABSENT
    proof = finish.prove_member(db, story, story.base_ref, merge, head)
    assert (proof.ok, proof.why) == (False, "absent"), proof


def test_confirm_with_a_deleted_story_branch_is_a_mismatch(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    extra_commit(root)
    merge = squash(root, "fubala/s1")
    git(root, "push", "-q", "origin", "--delete", "fubala/s1")
    proof = prove_named(db, story, merge)
    assert (proof.ok, proof.why) == (False, "mismatch"), proof


def test_check_approval_without_a_local_target_branch(pr, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    git(root, "checkout", "-q", "fubala/s1")
    git(root, "branch", "-q", "-D", "main")
    finish.check_approval(db, story, story.approved_sha)


def test_check_commits_with_an_absent_approved_commit(pr):
    db, story, _ = pr
    head, story.approved_sha = story.approved_sha, ABSENT
    assert finish.check_commits(db, story, head) == (False, [head])


def test_fetched_head_without_a_tracking_ref_is_empty(pr, guard_world, monkeypatch):
    db, story, _ = pr
    root, _ = guard_world
    monkeypatch.setattr(workspaces, "fetch_target_strict", lambda *a, **k: None)
    git(root, "update-ref", "-d", TRACKING_HEAD)
    assert finish.fetched_head(db, story) == ""


# ---- a failed git read is never "nothing unmerged" --------------------------


LOCAL_HEAD = "refs/heads/fubala/s1"
TRACKING_HEAD = "refs/remotes/origin/fubala/s1"


def unlanded_s1(db, story) -> str | None:
    return finish.unlanded(story.id, finish.no_code_context(db, story))


@pytest.mark.parametrize("ref", [LOCAL_HEAD, TRACKING_HEAD])
def test_unmerged_work_is_unknown_on_a_failed_head_read(
    quiet, pr, guard_world, monkeypatch, ref
):
    root, _ = guard_world
    db, story, _ = pr
    story.pushed_sha = None
    other = TRACKING_HEAD if ref == LOCAL_HEAD else LOCAL_HEAD
    git(root, "update-ref", other, story.base_ref)
    assert finish.unmerged_work(db, story) is True
    hits = break_read(monkeypatch, ref)
    assert finish.unmerged_work(db, story) is None
    assert hits


def test_unmerged_work_is_unknown_on_a_failed_target_read(
    quiet, pr, guard_world, monkeypatch
):
    root, _ = guard_world
    db, story, _ = pr
    story.pushed_sha = None
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "local only")
    assert finish.unmerged_work(db, story) is True
    hits = break_read(monkeypatch, "refs/remotes/origin/main")
    assert finish.unmerged_work(db, story) is None
    assert hits


@pytest.mark.parametrize("ref", [LOCAL_HEAD, TRACKING_HEAD])
def test_unlanded_gives_a_reason_on_a_failed_head_read(
    quiet, pr, guard_world, monkeypatch, ref
):
    root, _ = guard_world
    db, story, _ = pr
    story.pushed_sha = None
    if ref == LOCAL_HEAD:
        git(root, "push", "-q", "-f", "origin", f"{story.base_ref}:{LOCAL_HEAD}")
    else:
        git(root, "update-ref", LOCAL_HEAD, story.base_ref)
    assert "not on origin/main" in unlanded_s1(db, story)
    hits = break_read(monkeypatch, ref)
    reason = unlanded_s1(db, story) or ""
    assert "git failed: timed out" in reason
    assert ref in reason
    assert hits


def test_close_no_code_names_an_unreadable_ref(quiet, guard_client, guard_world, monkeypatch):
    root, _ = guard_world
    sid = seed(guard_client, root, work=False)
    git(root, "push", "-q", "origin", f"fubala/{sid}")
    ref = f"refs/heads/fubala/{sid}"
    hits = break_read(monkeypatch, ref)
    response = close(guard_client, sid, reason="r")
    assert response.status_code == 409, response.text
    assert ref in response.json()["detail"]
    assert get(guard_client, sid)["status"] == "human_review"
    assert hits


@pytest.mark.parametrize("based", [True, False])
def test_a_really_missing_branch_keeps_its_answer(quiet, pr, guard_world, based):
    root, _ = guard_world
    db, story, _ = pr
    story.pushed_sha = None
    if not based:
        story.base_ref = None
    git(root, "push", "-q", "origin", "--delete", "fubala/s1")
    git(root, "branch", "-q", "-D", "fubala/s1")
    assert git(root, "for-each-ref", LOCAL_HEAD, TRACKING_HEAD) == ""
    assert finish.unmerged_work(db, story) is False
    assert unlanded_s1(db, story) == ("the story branch is missing" if based else None)


def test_an_absent_tracking_target_uses_the_local_one(quiet, pr, guard_world):
    root, _ = guard_world
    db, story, _ = pr
    story.pushed_sha = None
    git(root, "update-ref", "-d", "refs/remotes/origin/main")
    assert finish.unmerged_work(db, story) is True
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "local only")
    assert finish.unmerged_work(db, story) is False


# ---- a failed `remote get-url` is not "no origin" -----------------------------


def break_get_url(monkeypatch, failures: int = 10**6) -> list[int]:
    """The next `failures` `remote get-url origin` calls fail; returns the hits."""
    real, hits = workspaces._git, []

    def fake(root, *args, **kwargs):
        if args == ("remote", "get-url", "origin") and len(hits) < failures:
            hits.append(1)
            raise workspaces.WorkspaceError("git failed: timed out")
        return real(root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", fake)
    return hits


def test_unlanded_gives_a_reason_when_origin_cannot_be_read(
    quiet, pr, guard_world, monkeypatch
):
    root, _ = guard_world
    db, story, _ = pr
    story.pushed_sha = None
    git(root, "merge", "-q", "--no-ff", "fubala/s1", "-m", "local only")
    assert "not on origin/main" in unlanded_s1(db, story)
    hits = break_get_url(monkeypatch)
    assert "git failed: timed out" in (unlanded_s1(db, story) or "")
    assert hits


def test_approve_is_refused_when_origin_cannot_be_read(guard_client, guard_world, monkeypatch):
    root, _ = guard_world
    sid = seed(guard_client, root)
    head = git(root, "rev-parse", "HEAD")
    hits = break_get_url(monkeypatch)
    response = approve(guard_client, sid)
    assert hits
    assert response.status_code == 409, response.text
    assert "merge failed: git failed: timed out" in response.text
    assert "no origin remote" not in response.text
    assert get(guard_client, sid)["status"] == "human_review"
    assert git(root, "rev-parse", "HEAD") == head


def test_fetch_branch_is_unknown_when_origin_cannot_be_read(guard_world, monkeypatch):
    hits = break_get_url(monkeypatch)
    assert workspaces.fetch_branch(str(guard_world[0]), "main") is None
    assert hits


def test_has_origin_answers_only_what_git_said(guard_world, tmp_path):
    root = str(guard_world[0])
    assert workspaces.has_origin(root) is True
    git(root, "remote", "remove", "origin")
    assert workspaces.has_origin(root) is False
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.has_origin(str(plain))


# ---- approve fetches the head without a session ------------------------------

PR_BRANCH = "fubala/s1"


def at_code_gate(db, story, **fields) -> None:
    fields = {"status": StoryStatus.HUMAN_REVIEW, "spec": "## Goal\nx\n", **fields}
    for name, value in fields.items():
        setattr(story, name, value)
    db.add(story)
    db.commit()


def on_head_fetch(monkeypatch, action) -> None:
    """Run `action` inside the strict fetch of the story branch only."""
    real = workspaces.fetch_target_strict

    def fetch(root, branch, *args, **kwargs):
        if branch == PR_BRANCH:
            action()
        return real(root, branch, *args, **kwargs)

    monkeypatch.setattr(workspaces, "fetch_target_strict", fetch)


def assert_not_approved(db, story) -> None:
    db.refresh(story)
    assert story.status != StoryStatus.LANDING
    assert notes(db, story, "approval") == []
    decisions = db.exec(
        select(StoryEvent).where(
            StoryEvent.story_id == story.id, StoryEvent.kind == gate_decisions.KIND
        )
    ).all()
    assert decisions == []


def test_approve_fetches_the_head_without_a_session(quiet, pr, guard_client, monkeypatch):
    db, story, _ = pr
    at_code_gate(db, story)
    held: dict[int, int] = {}  # connection record -> the thread that took it
    entered, release = threading.Event(), threading.Event()
    holding: list[bool] = []
    responses = []

    def checkout(conn, record, proxy):
        held[id(record)] = threading.get_ident()

    def checkin(conn, record):
        held.pop(id(record), None)

    def block():
        holding.append(threading.get_ident() in held.values())
        entered.set()
        release.wait(30)

    on_head_fetch(monkeypatch, block)
    engine = guard_client.app.state.engine
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    thread = threading.Thread(target=lambda: responses.append(approve(guard_client, "s1")))
    try:
        thread.start()
        assert entered.wait(30)
        assert holding == [False]
    finally:
        release.set()
        thread.join(30)
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "checkin", checkin)
    assert responses[0].status_code == 200, responses[0].text


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        ("status", StoryStatus.SUPERSEDED, "only stories in human review"),
        ("base_ref", "f" * 40, "the story changed during the fetch"),
        ("pushed_sha", "f" * 40, "the story changed during the fetch"),
        ("approved_sha", "f" * 40, "the story changed during the fetch"),
        ("worktree", None, "the story changed during the fetch"),
    ],
)
def test_approve_refuses_a_story_changed_during_the_fetch(
    quiet, pr, guard_client, guard_world, monkeypatch, field, value, detail
):
    db, story, _ = pr
    root, _ = guard_world
    at_code_gate(db, story)

    def change():
        if field == "worktree":
            workspaces.worktree_path(str(root), "s1").mkdir(parents=True)
            return
        with session_scope(guard_client.app.state.engine) as other:
            setattr(other.get(Story, "s1"), field, value)

    on_head_fetch(monkeypatch, change)
    response = approve(guard_client, "s1")
    assert response.status_code == 409 and detail in response.text, response.text
    assert_not_approved(db, story)


def test_approve_lands_the_fetched_tip(quiet, pr, guard_client, guard_world):
    db, story, _ = pr
    root, _ = guard_world
    at_code_gate(db, story, approved_sha=None)
    response = approve(guard_client, "s1")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "landing"
    assert response.json()["approved_sha"] == git(root, "rev-parse", PR_BRANCH)


def test_approve_with_the_remote_down_retries(
    quiet, pr, guard_client, guard_world, monkeypatch
):
    monkeypatch.setattr(workspaces, "PUSH_BACKOFF_BASE", 0.0)
    db, story, _ = pr
    _, bare = guard_world
    at_code_gate(db, story)
    away = bare.with_name("away.git")
    bare.rename(away)
    response = approve(guard_client, "s1")
    assert response.status_code == 409 and "push failed: " in response.text, response.text
    current = get(guard_client, "s1")
    assert current["status"] == "human_review"
    assert current["error"].startswith("land failed: push failed:")
    away.rename(bare)
    response = approve(guard_client, "s1")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "landing"


def test_approve_red_verify_answers_before_the_remote(
    quiet, pr, guard_client, guard_world, monkeypatch
):
    monkeypatch.setattr(workspaces, "PUSH_BACKOFF_BASE", 0.0)
    db, story, _ = pr
    _, bare = guard_world
    at_code_gate(db, story, verify_result=json.dumps({"passed": False, "attempts": 1}))
    bare.rename(bare.with_name("away.git"))
    response = approve(guard_client, "s1")
    assert response.status_code == 409, response.text
    assert "verification failed" in response.text
    assert get(guard_client, "s1")["error"] is None


def test_approve_fetch_with_repo_credentials(
    quiet, pr, guard_client, guard_world, monkeypatch
):
    db, story, _ = pr
    _, bare = guard_world
    repo = Repo(name="r", clone_url=str(bare), cred_kind=RepoCredKind.TOKEN,
                cred_blob=secretbox.encrypt("tok"))
    db.add(repo)
    db.flush()
    db.get(Project, story.project_id).primary_repo_id = repo.id
    at_code_gate(db, story)
    real, askpass = workspaces._git, []

    def spy(path, *args, **kwargs):
        if args[0] == "fetch" and PR_BRANCH in args[-1]:
            askpass.append("GIT_ASKPASS" in (kwargs.get("env") or {}))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", spy)
    response = approve(guard_client, "s1")
    assert response.status_code == 200, response.text
    assert askpass and all(askpass)
