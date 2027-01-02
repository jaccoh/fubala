"""Unmerged code never ends in failed, and every round's head is on the remote."""

import asyncio
import json
import os
import subprocess
from datetime import UTC, datetime

import pytest
from finish_guard_helpers import approve, commit_file, get, git, seed, wt_of
from headless_helpers import install_fake_claude, wait_for_park
from sqlmodel import Session, select

from app import finish, headless, my_work, workspaces
from app.db import session_scope
from app.failfast import DeliberateFail
from app.models import Project, Repo, Story, StoryEvent, StoryKind, StoryNote, StoryStatus
from app.runner import record_event

pytestmark = pytest.mark.usefixtures("idle_scheduler")


def runner_of(client):
    return client.app.state.story_runner


def running(client, world, status=StoryStatus.EXECUTING, *, commit=True, **fields) -> str:
    """A code story in flight with a worktree; `commit` adds an own commit."""
    sid = seed(client, world[0], work=False)
    if commit:
        commit_file(wt_of(world, sid), "feature.txt")
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.status = status
        for key, value in fields.items():
            setattr(story, key, value)
    return sid


def events(client, sid, kind) -> list[dict]:
    with Session(client.app.state.engine) as db:
        rows = db.exec(
            select(StoryEvent.data)
            .where(StoryEvent.story_id == sid, StoryEvent.kind == kind)
            .order_by(StoryEvent.id)
        ).all()
    return [json.loads(row) for row in rows]


def assert_parked(client, sid, error: str) -> None:
    story = get(client, sid)
    assert story["status"] == "human_review", story["error"]
    assert story["error"].startswith(finish.UNMERGED_FAILED)
    assert error in story["error"]
    assert all(e.get("to") != "failed" for e in events(client, sid, "status"))


def remote_ref(world, ref: str) -> str:
    out = git(world[1], "for-each-ref", "--format=%(objectname)", f"refs/heads/{ref}")
    return out.strip()


FAILURES = {
    "coder exception": lambda r, sid: r._fail(sid, "RuntimeError: boom"),
    "workspace error": lambda r, sid: r._fail(sid, "git failed: boom"),
    "headless crash": lambda r, sid: r._fail(sid, "crash", fail_kind="headless_crash"),
    "infrastructure": lambda r, sid: r._fail_infrastructure(sid, "auth rejected"),
    "provider retries used up": lambda r, sid: r._fail(sid, "429 again", facts={"k": 1}),
    "red turn-cap verify": lambda r, sid: r._fail(sid, "turn cap"),
    "no live run": lambda r, sid: r._fail(sid, "resume found no live run: x"),
    "no review model": lambda r, sid: r._fail(sid, "review_model: no model"),
}


@pytest.mark.parametrize("name", FAILURES)
def test_failure_with_a_commit_parks(guard_client, guard_world, name):
    sid = running(guard_client, guard_world)
    FAILURES[name](runner_of(guard_client), sid)
    assert_parked(guard_client, sid, "")


def test_deliberate_fail_parks_with_note_and_event(guard_client, guard_world):
    sid = running(guard_client, guard_world)
    fail = DeliberateFail(reason="unclear", missing="a", unblock="b")
    runner_of(guard_client)._fail_deliberate(sid, "coder", "headless", fail, 1)
    assert_parked(guard_client, sid, "unclear")
    assert any(e.get("deliberate_fail") for e in events(guard_client, sid, "note"))
    with Session(guard_client.app.state.engine) as db:
        assert db.exec(select(StoryNote).where(StoryNote.story_id == sid)).first()


@pytest.mark.parametrize("commit", [True, False])
def test_cancel_parks_committed_and_uncommitted_work(guard_client, guard_world, commit):
    sid = running(guard_client, guard_world, commit=commit)
    if not commit:
        (wt_of(guard_world, sid) / "loose.txt").write_text("x\n")
    response = guard_client.post(f"/api/v1/stories/{sid}/cancel", json={"by": "t"})
    assert response.status_code == 200, response.text
    assert_parked(guard_client, sid, "cancelled by t")
    assert remote_ref(guard_world, f"fubala/{sid}") == workspaces.worktree_head(
        wt_of(guard_world, sid)
    )


def test_local_push_refusal_on_approve_parks(guard_client, guard_world, monkeypatch):
    sid = running(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    with session_scope(guard_client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).delivery = "push"

    def refuse(*args, **kwargs):
        raise workspaces.WorkspaceError("local refusal")

    monkeypatch.setattr(workspaces, "push", refuse)
    assert approve(guard_client, sid).status_code == 409
    assert_parked(guard_client, sid, "local refusal")


@pytest.mark.parametrize("unmerged", [True, None])
def test_set_final_refuses_failed(guard_client, unmerged):
    with Session(guard_client.app.state.engine) as db:
        story = Story(title="s", status=StoryStatus.EXECUTING, base_ref="abc")
        assert not finish.set_final(db, story, StoryStatus.FAILED, unmerged=unmerged)
        assert story.status == StoryStatus.EXECUTING
        assert finish.set_final(db, story, StoryStatus.FAILED, unmerged=False)


def test_merged_own_commits_still_fail(guard_client, guard_world):
    sid = running(guard_client, guard_world)
    git(guard_world[0], "merge", "-q", "--no-ff", "-m", "land", f"fubala/{sid}")
    git(guard_world[0], "push", "-q", "origin", "main")
    runner_of(guard_client)._fail(sid, "boom")
    story = get(guard_client, sid)
    assert (story["status"], story["error"]) == ("failed", "boom")


def test_git_that_cannot_tell_parks(guard_client, guard_world):
    sid = running(guard_client, guard_world, commit=False, base_ref="0" * 40)
    runner_of(guard_client)._fail(sid, "boom")
    assert_parked(guard_client, sid, "boom")


@pytest.mark.parametrize("path", ["coder", "no changes"])
def test_without_own_commits_still_fails_and_blocks(guard_client, guard_world, path):
    status = StoryStatus.AI_REVIEW if path == "no changes" else StoryStatus.EXECUTING
    sid = running(guard_client, guard_world, status, commit=False)
    with session_scope(guard_client.app.state.engine) as db:
        child = Story(title="c", status=StoryStatus.QUEUED, depends_on=json.dumps([sid]))
        db.add(child)
        db.flush()
        cid = child.id
    if path == "coder":
        runner_of(guard_client)._fail(sid, "boom")
    else:
        with session_scope(guard_client.app.state.engine) as db:
            for _ in range(2):
                db.add(StoryEvent(story_id=sid, kind="note", data='{"reason": "no changes"}'))
        asyncio.run(runner_of(guard_client)._run_code_review(sid))
    assert get(guard_client, sid)["status"] == "failed", get(guard_client, sid)["error"]
    assert get(guard_client, cid)["status"] == "blocked"


# ---- pushes ------------------------------------------------------------------


def push_round(client, sid) -> None:
    asyncio.run(runner_of(client)._push_round(sid))


def test_every_round_head_is_on_the_remote(guard_client, guard_world):
    sid = running(guard_client, guard_world)
    for name in ("first", "fix", "failed"):
        commit_file(wt_of(guard_world, sid), name)
        push_round(guard_client, sid)
        head = workspaces.worktree_head(wt_of(guard_world, sid))
        assert remote_ref(guard_world, f"fubala/{sid}") == head
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [True, True, True]
    push_round(guard_client, sid)
    assert len(events(guard_client, sid, "branch_push")) == 3
    assert get(guard_client, sid)["status"] == "executing"


def flaky_push(monkeypatch, failures: int) -> list[int]:
    real, left = workspaces._git_remote, [failures]

    def fake(repo, root, *args, **kwargs):
        if args[0] == "push" and left[0]:
            left[0] -= 1
            raise workspaces.WorkspaceError("could not resolve host: x")
        return real(repo, root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git_remote", fake)
    monkeypatch.setattr(workspaces, "PUSH_BACKOFF_BASE", 0.0)
    return left


def test_transient_push_failure_succeeds_in_the_same_call(guard_client, guard_world, monkeypatch):
    sid = running(guard_client, guard_world)
    flaky_push(monkeypatch, 1)
    push_round(guard_client, sid)
    assert remote_ref(guard_world, f"fubala/{sid}") == workspaces.worktree_head(
        wt_of(guard_world, sid)
    )
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [True]


def test_failed_push_is_shown_and_the_sweep_delivers(guard_client, guard_world, monkeypatch):
    sid = running(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    left = flaky_push(monkeypatch, 100)
    push_round(guard_client, sid)
    push_round(guard_client, sid)
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [False]
    with Session(guard_client.app.state.engine) as db:
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == sid)).all()
    assert len(notes) == 1 and "push of" in notes[0].body
    left[0] = 0
    runner_of(guard_client)._retry_round_pushes_sync()
    assert remote_ref(guard_world, f"fubala/{sid}") == workspaces.worktree_head(
        wt_of(guard_world, sid)
    )
    assert events(guard_client, sid, "branch_push")[-1]["ok"]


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


def test_unreadable_origin_is_a_failed_push_and_the_sweep_delivers(
    guard_client, guard_world, monkeypatch
):
    sid = running(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    hits = break_get_url(monkeypatch, 1)
    push_round(guard_client, sid)
    assert hits
    pushes = events(guard_client, sid, "branch_push")
    assert [e["ok"] for e in pushes] == [False]
    assert "git failed: timed out" in pushes[0]["error"]
    assert remote_ref(guard_world, f"fubala/{sid}") == ""
    runner_of(guard_client)._retry_round_pushes_sync()
    assert remote_ref(guard_world, f"fubala/{sid}") == workspaces.worktree_head(
        wt_of(guard_world, sid)
    )


def test_sweep_passes_a_malformed_push_row(guard_client, guard_world, monkeypatch):
    bad = running(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    with session_scope(guard_client.app.state.engine) as db:  # the lowest event id
        db.add(StoryEvent(story_id=bad, kind="branch_push", data="{broken"))
    good = running(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    left = flaky_push(monkeypatch, 100)
    push_round(guard_client, good)
    left[0] = 0
    runner_of(guard_client)._retry_round_pushes_sync()
    for sid in (bad, good):
        assert remote_ref(guard_world, f"fubala/{sid}") == workspaces.worktree_head(
            wt_of(guard_world, sid)
        )
        with Session(guard_client.app.state.engine) as db:
            newest = db.exec(
                select(StoryEvent.data)
                .where(StoryEvent.story_id == sid, StoryEvent.kind == "branch_push")
                .order_by(StoryEvent.id.desc())
            ).first()
        assert json.loads(newest)["ok"]


def test_repeated_failures_leave_one_event_per_head(guard_client, guard_world, monkeypatch):
    sid = running(guard_client, guard_world)
    left = flaky_push(monkeypatch, 100)
    for _ in range(5):
        push_round(guard_client, sid)
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [False]
    commit_file(wt_of(guard_world, sid), "second")
    push_round(guard_client, sid)
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [False, False]
    left[0] = 0
    push_round(guard_client, sid)
    left[0] = 100
    commit_file(wt_of(guard_world, sid), "third")
    push_round(guard_client, sid)
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [
        False, False, True, False,
    ]


def test_failure_after_a_success_is_recorded_again(guard_client, guard_world, monkeypatch):
    sid = running(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    wt = wt_of(guard_world, sid)
    a = workspaces.worktree_head(wt)
    left = flaky_push(monkeypatch, 100)
    push_round(guard_client, sid)
    commit_file(wt, "second")
    left[0] = 0
    push_round(guard_client, sid)
    git(wt, "reset", "-q", "--hard", a)
    left[0] = 100
    push_round(guard_client, sid)
    pushes = events(guard_client, sid, "branch_push")
    assert [e["ok"] for e in pushes] == [False, True, False]
    for key in ("head", "ref", "error"):
        assert pushes[0][key] == pushes[2][key]
    left[0] = 0
    runner_of(guard_client)._retry_round_pushes_sync()
    assert remote_ref(guard_world, f"fubala/{sid}") == a


def test_read_only_repo_is_not_pushed_twice(guard_client, guard_world):
    sid = running(guard_client, guard_world)
    with session_scope(guard_client.app.state.engine) as db:
        repo = Repo(name="ro", clone_url="x", write_allowed=False)
        db.add(repo)
        db.flush()
        db.get(Project, db.get(Story, sid).project_id).primary_repo_id = repo.id
    push_round(guard_client, sid)
    runner_of(guard_client)._retry_round_pushes_sync()
    assert [e["ok"] for e in events(guard_client, sid, "branch_push")] == [False]
    assert remote_ref(guard_world, f"fubala/{sid}") == ""


def test_round_with_a_pr_leaves_the_pr_branch_alone(guard_client, guard_world):
    sid = running(guard_client, guard_world, pr_index=7)
    git(wt_of(guard_world, sid), "push", "-q", "origin", f"HEAD:refs/heads/fubala/{sid}")
    reviewed = remote_ref(guard_world, f"fubala/{sid}")
    head = commit_file(wt_of(guard_world, sid), "unreviewed")
    push_round(guard_client, sid)
    assert remote_ref(guard_world, f"fubala/{sid}") == reviewed
    assert remote_ref(guard_world, f"fubala-wip/{sid}") == head


def test_rewritten_branch_keeps_its_old_tip(guard_client, guard_world):
    sid = running(guard_client, guard_world)
    push_round(guard_client, sid)
    old = remote_ref(guard_world, f"fubala/{sid}")
    git(wt_of(guard_world, sid), "reset", "-q", "--hard", "HEAD~1")
    head = commit_file(wt_of(guard_world, sid), "other")
    push_round(guard_client, sid)
    assert remote_ref(guard_world, f"fubala/{sid}") == head
    assert remote_ref(guard_world, f"fubala-wip/{sid}-{old[:12]}") == old


def test_foreign_tip_is_not_overwritten(guard_client, guard_world, tmp_path):
    sid = running(guard_client, guard_world)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(guard_world[1]), str(other)], check=True)
    foreign = commit_file(other, "theirs")
    git(other, "push", "-q", "origin", f"HEAD:refs/heads/fubala/{sid}")
    push_round(guard_client, sid)
    assert remote_ref(guard_world, f"fubala/{sid}") == foreign
    assert events(guard_client, sid, "branch_push")[-1]["ok"] is False


# ---- operator side -----------------------------------------------------------


def parked(client, world) -> str:
    sid = running(client, world, kind=StoryKind.CODE)
    with session_scope(client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).coordinator = "coord"
    runner_of(client)._fail(sid, "boom")
    return sid


def test_coordinator_sees_the_parked_story(guard_client, guard_world):
    start = guard_client.get("/api/v1/stories/wait-for-events?timeout_s=0").json()["cursor"]
    sid = parked(guard_client, guard_world)
    with Session(guard_client.app.state.engine) as db:
        items = my_work.build_my_work(db, "coord", datetime.now(UTC))["items"]
    item = next(i for i in items if i["story_id"] == sid)
    assert item["kind"] == "gate"
    assert "boom" in item["action"] and "boom" in item["detail"]
    found = guard_client.get(f"/api/v1/stories/wait-for-events?since_cursor={start}&timeout_s=0")
    event = next(e for e in found.json()["events"] if e["story_id"] == sid)
    assert event["kind"] == "gate" and "boom" in event["reason"]


def test_retry_and_approve_on_a_parked_story(guard_client, guard_world):
    sid = parked(guard_client, guard_world)
    refused = approve(guard_client, sid)
    assert refused.status_code == 409 and "retry_story" in refused.text
    url = f"/api/v1/stories/{sid}/retry"
    response = guard_client.post(url, json={"stage": "human_review"})
    assert response.status_code == 200, response.text
    assert get(guard_client, sid)["error"] is None
    assert guard_client.post(url, json={"stage": "human_review"}).status_code == 409


def test_retry_land_on_a_parked_story(guard_client, guard_world):
    sid = parked(guard_client, guard_world)
    with session_scope(guard_client.app.state.engine) as db:
        db.get(Story, sid).pr_index = 7
    before = get(guard_client, sid)
    refused = guard_client.post(f"/api/v1/stories/{sid}/retry-land", json={"by": "t"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == approve(guard_client, sid).json()["detail"]
    after = get(guard_client, sid)
    assert (after["status"], after["error"]) == (before["status"], before["error"])


# ---- pushes on the real runner paths ------------------------------------------


def run_setup(client, tmp_path, monkeypatch, mode: str, env: dict | None = None) -> None:
    """The fake `claude` on PATH; the runs below execute a real coder round."""
    bindir = install_fake_claude(tmp_path, mode, env=env)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    response = client.patch(
        "/api/v1/settings",
        json={"write_tools_enabled": True, "default_model": "echo/dev"},
    )
    assert response.status_code == 200, response.text


def pushed_state(world, sid) -> tuple[str, str]:
    return remote_ref(world, f"fubala/{sid}"), workspaces.worktree_head(wt_of(world, sid))


def assert_pushed(world, seen: list, filename: str) -> None:
    assert seen, "the probe never fired"
    remote, head = seen[0]
    assert remote == head
    assert filename in git(world[1], "ls-tree", "--name-only", remote).split()


def test_coder_round_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "ok")
    sid = running(guard_client, guard_world, commit=False)
    real, seen = workspaces.take_in_main, []

    def probe(*args, **kwargs):
        seen.append(pushed_state(guard_world, sid))
        return real(*args, **kwargs)

    monkeypatch.setattr(workspaces, "take_in_main", probe)
    guard_client.portal.call(runner_of(guard_client)._execute_story, sid)
    assert_pushed(guard_world, seen, "feature.py")


def test_fix_round_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "fix_ok")
    sid = running(guard_client, guard_world, commit=False)
    with session_scope(guard_client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).verify_command = "test -f fixed.txt"
    real, pre_verify, seen = workspaces.commit, [], []

    def probe(root, story_id, message, *args, **kwargs):
        if message.endswith("pre-verify"):
            pre_verify.append(message)
            if len(pre_verify) == 2:
                seen.append(pushed_state(guard_world, sid))
        return real(root, story_id, message, *args, **kwargs)

    monkeypatch.setattr(workspaces, "commit", probe)
    guard_client.portal.call(runner_of(guard_client)._execute_story, sid)
    assert_pushed(guard_world, seen, "fixed.txt")


def test_failed_round_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "noresult")
    sid = running(guard_client, guard_world, commit=False)
    runner, seen = runner_of(guard_client), []
    real = runner._fail

    def probe(*args, **kwargs):
        seen.append(pushed_state(guard_world, sid))
        return real(*args, **kwargs)

    monkeypatch.setattr(runner, "_fail", probe)
    guard_client.portal.call(runner._run_coder, sid)
    assert_pushed(guard_world, seen, "feature.py")
    assert_parked(guard_client, sid, "")


def test_cancelled_round_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    marker = tmp_path / "parked.pid"
    env = {
        "FAKE_CLAUDE_WRITE_PATH": "feature.py",
        "FAKE_CLAUDE_WRITE_CONTENT": "X = 1\n",
        "FAKE_CLAUDE_PARK_ON": "code",
        "FAKE_CLAUDE_PARK_MARKER": str(marker),
    }
    run_setup(guard_client, tmp_path, monkeypatch, "script", env)
    sid = running(guard_client, guard_world, commit=False)
    guard_client.portal.call(runner_of(guard_client)._launch, get(guard_client, sid), True)
    wait_for_park(marker)
    response = guard_client.post(f"/api/v1/stories/{sid}/cancel", json={"by": "t"})
    assert response.status_code == 200, response.text
    assert_pushed(guard_world, [pushed_state(guard_world, sid)], "feature.py")
    assert_parked(guard_client, sid, "cancelled by t")


def on_take_in(monkeypatch, hook) -> None:
    """Call `hook(n)` before the n-th take-in of main (from 1)."""
    real, calls = workspaces.take_in_main, []

    def wrapper(*args, **kwargs):
        calls.append(args)
        hook(len(calls))
        return real(*args, **kwargs)

    monkeypatch.setattr(workspaces, "take_in_main", wrapper)


def probe_review(client, world, monkeypatch, sid) -> list:
    seen: list = []

    async def review(story_id):
        seen.append(pushed_state(world, sid))

    monkeypatch.setattr(runner_of(client), "_run_code_review", review)
    return seen


def set_verify_command(client, sid) -> None:
    with session_scope(client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).verify_command = "true"


def assert_take_in_merge(client, world, sid, seen: list, *, conflict: bool) -> None:
    head = seen[0][0]
    assert len(git(world[1], "rev-list", "--parents", "-n", "1", head).split()) == 3
    assert any("conflicts" in e for e in events(client, sid, "note")) is conflict


def test_work_before_the_pre_round_take_in_is_pushed(
    guard_client, guard_world, tmp_path, monkeypatch
):
    run_setup(guard_client, tmp_path, monkeypatch, "ok")
    sid = running(guard_client, guard_world, commit=False)
    (wt_of(guard_world, sid) / "loose.txt").write_text("x\n")
    commit_file(guard_world[0], "unrelated.txt")
    seen: list = []
    on_take_in(monkeypatch, lambda n: seen.append(pushed_state(guard_world, sid)))
    guard_client.portal.call(runner_of(guard_client)._execute_story, sid)
    assert_pushed(guard_world, seen, "loose.txt")


def test_pre_round_take_in_merge_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "conflict_resolve")
    sid = running(guard_client, guard_world, commit=False)
    commit_file(wt_of(guard_world, sid), "feature.py", "VALUE = 'story'\n")
    commit_file(guard_world[0], "feature.py", "VALUE = 'main'\n")
    real, seen = headless.run_code_stage, []

    def probe(*args, **kwargs):
        if "=== CODE REQUEST ===" in kwargs["prompt"]:
            seen.append(pushed_state(guard_world, sid))
        return real(*args, **kwargs)

    monkeypatch.setattr(headless, "run_code_stage", probe)
    guard_client.portal.call(runner_of(guard_client)._execute_story, sid)
    assert_pushed(guard_world, seen, "feature.py")
    assert_take_in_merge(guard_client, guard_world, sid, seen, conflict=True)


def test_post_round_take_in_merge_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "conflict_resolve")
    sid = running(guard_client, guard_world, commit=False)
    on_take_in(
        monkeypatch,
        lambda n: commit_file(guard_world[0], "feature.py", "VALUE = 'main'\n"),
    )
    seen = probe_review(guard_client, guard_world, monkeypatch, sid)
    guard_client.portal.call(runner_of(guard_client)._run_coder, sid)
    assert_pushed(guard_world, seen, "feature.py")
    assert_take_in_merge(guard_client, guard_world, sid, seen, conflict=True)


def reject_retry_story(client, world, tmp_path, monkeypatch) -> str:
    """A code reject whose code round writes what is already committed."""
    env = {
        "FAKE_CLAUDE_WRITE_PATH": "feature.py",
        "FAKE_CLAUDE_WRITE_CONTENT": "X = 1\n",
        "FAKE_CLAUDE_RETRY_CONTENT": "X = 2\n",
    }
    run_setup(client, tmp_path, monkeypatch, "script", env)
    sid = running(client, world, commit=False)
    head = commit_file(wt_of(world, sid), "feature.py", "X = 1\n")
    with session_scope(client.app.state.engine) as db:
        db.get(Story, sid).code_reject_head = head
    return sid


def test_reject_retry_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    sid = reject_retry_story(guard_client, guard_world, tmp_path, monkeypatch)
    seen: list = []

    def probe(n):
        if n == 2:
            seen.append(pushed_state(guard_world, sid))

    on_take_in(monkeypatch, probe)
    guard_client.portal.call(runner_of(guard_client)._execute_story, sid)
    assert_pushed(guard_world, seen, "feature.py")
    assert git(guard_world[1], "show", f"{seen[0][0]}:feature.py") == "X = 2"


def test_retry_take_in_merge_is_pushed(guard_client, guard_world, tmp_path, monkeypatch):
    sid = reject_retry_story(guard_client, guard_world, tmp_path, monkeypatch)

    def move_main(n):
        if n == 2:
            commit_file(guard_world[0], "feature.py", "X = 'main'\n")

    on_take_in(monkeypatch, move_main)
    real = headless.run_code_stage

    def resolving(*args, **kwargs):
        # the script fake writes nothing on a conflict round
        if "=== MERGE CONFLICT RESOLUTION REQUEST ===" in kwargs["prompt"]:
            (kwargs["worktree"] / "feature.py").write_text("X = 'resolved'\n")
            git(kwargs["worktree"], "add", "feature.py")
        return real(*args, **kwargs)

    monkeypatch.setattr(headless, "run_code_stage", resolving)
    seen = probe_review(guard_client, guard_world, monkeypatch, sid)
    guard_client.portal.call(runner_of(guard_client)._run_coder, sid)
    assert_pushed(guard_world, seen, "feature.py")
    assert_take_in_merge(guard_client, guard_world, sid, seen, conflict=True)


@pytest.mark.parametrize("kind", ["coder_turn_cap", "coder_round_done"])
def test_commit_is_pushed_before_the_verify(guard_client, guard_world, tmp_path, monkeypatch, kind):
    """coder_turn_cap: the turn-cap verify after a restart; coder_round_done:
    the pre-verify commit after a restart."""
    run_setup(guard_client, tmp_path, monkeypatch, "ok")
    sid = running(guard_client, guard_world, commit=False)
    set_verify_command(guard_client, sid)
    runner_of(guard_client)._resumed.add(sid)
    with session_scope(guard_client.app.state.engine) as db:
        record_event(db, sid, "note", {"kind": kind, "reason": "x"})
    (wt_of(guard_world, sid) / "loose.txt").write_text("x\n")
    seen: list = []

    def probe(*args, **kwargs):
        seen.append(pushed_state(guard_world, sid))
        return 0, ""

    monkeypatch.setattr("app.runner._run_verify_command", probe)
    guard_client.portal.call(runner_of(guard_client)._execute_story, sid)
    assert_pushed(guard_world, seen, "loose.txt")


def test_clean_merge_is_pushed_before_the_review(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "ok")
    sid = running(guard_client, guard_world, commit=False)
    on_take_in(monkeypatch, lambda n: commit_file(guard_world[0], "unrelated.txt"))
    seen = probe_review(guard_client, guard_world, monkeypatch, sid)
    guard_client.portal.call(runner_of(guard_client)._run_coder, sid)
    assert_pushed(guard_world, seen, "unrelated.txt")
    assert_take_in_merge(guard_client, guard_world, sid, seen, conflict=False)


def test_clean_merge_is_pushed_after_a_crash(guard_client, guard_world, tmp_path, monkeypatch):
    run_setup(guard_client, tmp_path, monkeypatch, "ok")
    sid = running(guard_client, guard_world, commit=False)
    set_verify_command(guard_client, sid)
    on_take_in(monkeypatch, lambda n: commit_file(guard_world[0], "unrelated.txt"))

    def crash(*args, **kwargs):
        raise RuntimeError("verify blew up")

    monkeypatch.setattr("app.runner._run_verify_command", crash)
    guard_client.portal.call(runner_of(guard_client)._run_coder, sid)
    seen = [pushed_state(guard_world, sid)]
    assert_pushed(guard_world, seen, "unrelated.txt")
    assert_take_in_merge(guard_client, guard_world, sid, seen, conflict=False)
    assert_parked(guard_client, sid, "verify blew up")
