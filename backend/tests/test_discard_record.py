"""Throwing unmerged code away is a recorded choice with a reason."""

import asyncio
import json
import os

import pytest
from finish_guard_helpers import (
    PATHS,
    call,
    commit_file,
    get,
    git,
    seed,
    story_with_code,
    update,
    wt_of,
)
from sqlalchemy import event
from sqlmodel import Session, select

from app import auth, discards, mcp_tools, retention, workspaces
from app.db import session_scope
from app.models import (
    DiscardRecord,
    Epic,
    Project,
    ProjectDelivery,
    ReviewCycle,
    Story,
    StoryStatus,
)
from app.settings_store import load_settings

pytestmark = pytest.mark.usefixtures("idle_scheduler")

# supersede and decline refuse a blank reason themselves, before any code check
OWN_REASON = {"supersede", "decline"}


def records(client, sid) -> list[DiscardRecord]:
    with Session(client.app.state.engine) as db:
        return list(db.exec(select(DiscardRecord).where(DiscardRecord.story_id == sid)))


def branches(world) -> str:
    return git(world[0], "branch", "--list", "fubala*", "--format=%(refname:short)")


def assert_intact(client, world, sid, status):
    assert f"fubala/{sid}" in branches(world)
    assert (wt_of(world, sid) / "loose.bin").exists()
    assert records(client, sid) == []
    assert get(client, sid)["status"] == status


def assert_diff_applies(client, world, tmp_path, sid, record_id):
    res = client.get(f"/api/v1/stories/{sid}/discards/{record_id}/diff")
    assert res.status_code == 200, res.text
    patch = tmp_path / "discard.patch"
    patch.write_bytes(res.content)
    check = tmp_path / "apply"
    git(tmp_path, "clone", "-q", str(world[0]), str(check))
    git(check, "apply", str(patch))
    assert (check / "feature.txt").read_text() == "one\ntwo\n"
    assert (check / "loose.bin").read_bytes() == b"caf\xe9\n"


@pytest.mark.parametrize("action", PATHS)
def test_needs_a_reason_and_records_the_code(guard_client, guard_world, tmp_path, action):
    status = PATHS[action][0]
    sid = story_with_code(guard_client, guard_world, status)
    head = workspaces.worktree_head(wt_of(guard_world, sid))
    if action == "discard":
        for reason in (None, "  "):
            res = call(guard_client, action, sid, reason=reason)
            assert res.status_code == 422, res.text
            assert head[:12] in res.text and f"fubala/{sid}" in res.text
    else:
        extra = {"reason": "  "} if action not in OWN_REASON else {"reason": ""}
        assert call(guard_client, action, sid, **extra).status_code in (400, 422)
    assert_intact(guard_client, guard_world, sid, status)

    extra = {"reason": "no longer wanted"}
    if action == "supersede":
        extra["superseded_by"] = "other-story"
    elif action != "decline":
        extra["replaced_by"] = "other-story"
    res = call(guard_client, action, sid, **extra)
    assert res.status_code < 300, res.text

    [rec] = records(guard_client, sid)
    assert (rec.action, rec.reason, rec.by) == (action, "no longer wanted", "boss")
    assert rec.story_title == "s" and rec.project_id and rec.actor_role and rec.created_at
    assert (rec.branch, rec.commit) == (f"fubala/{sid}", head)
    assert (rec.commit_count, rec.file_count) == (1, 2)
    assert (rec.lines_added, rec.lines_removed) == (3, 0)
    assert rec.replaced_by == (None if action == "decline" else "other-story")
    assert rec.tree_hash
    assert f"fubala/{sid}" not in branches(guard_world)
    assert not wt_of(guard_world, sid).exists()
    # the branch is gone (and after delete the story too): the diff still opens
    assert_diff_applies(guard_client, guard_world, tmp_path, sid, rec.id)
    listed = guard_client.get(f"/api/v1/stories/{sid}/discards").json()
    assert [r["id"] for r in listed] == [rec.id] and "diff" not in listed[0]
    if action == "delete":
        assert guard_client.get(f"/api/v1/stories/{sid}").status_code == 404
    else:
        for view in ("full", "compact"):
            detail = guard_client.get(f"/api/v1/stories/{sid}", params={"view": view}).json()
            assert detail["discards"] == listed


@pytest.mark.parametrize("action", ["cancel", "unland"])
def test_cancel_and_unland_keep_the_code(guard_client, guard_world, monkeypatch, action):
    status = StoryStatus.EXECUTING if action == "cancel" else StoryStatus.LANDING
    sid = story_with_code(guard_client, guard_world, status)
    if action == "unland":
        from app.routers import stories

        class Forge:
            def get_pull(self, *a, **k):
                return {"merged": False, "state": "open"}

        monkeypatch.setattr("app.forge.forge_for", lambda project: Forge())
        monkeypatch.setattr(stories.forge_errors, "read_token", lambda path: "t")
        update(guard_client, sid, pr_index=7)
        with session_scope(guard_client.app.state.engine) as db:
            project = db.get(Project, db.get(Story, sid).project_id)
            project.pr_api_base, project.pr_repo = "https://forge.example", "o/r"
            project.pr_token_file = "token"
    head = workspaces.worktree_head(wt_of(guard_world, sid))
    res = guard_client.post(f"/api/v1/stories/{sid}/{action}", json={"by": "human"})
    assert res.status_code == 200, res.text
    assert f"fubala/{sid}" in branches(guard_world)
    assert (wt_of(guard_world, sid) / "loose.bin").exists()
    assert git(guard_world[0], "merge-base", "--is-ancestor", head, f"fubala/{sid}") == ""
    if action == "cancel":
        kept = workspaces.git_bytes(guard_world[0], "show", f"fubala/{sid}:loose.bin")
        assert kept == b"caf\xe9\n"
    assert records(guard_client, sid) == []


def test_latin1_file_does_not_break_the_story_views(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world, StoryStatus.HUMAN_REVIEW)
    view = guard_client.get(f"/api/v1/stories/{sid}")
    assert view.status_code == 200, view.text
    diff = guard_client.get(f"/api/v1/stories/{sid}/diff")
    assert diff.status_code == 200, diff.text
    for text in (view.json()["code_diff"], diff.text):
        assert "loose.bin" in text and "\ufffd" in text


def test_undecodable_file_name_is_a_workspace_error(guard_client, guard_world):
    wt = wt_of(guard_world, seed(guard_client, guard_world[0], work=False))
    (wt / os.fsdecode(b"caf\xe9.txt")).write_text("x\n")
    git(wt, "add", "-A")
    with pytest.raises(workspaces.WorkspaceError):
        workspaces._git(wt, "ls-files", "-z")


@pytest.mark.parametrize(
    "role, by, status",
    [("agent", "someone", 403), ("agent", "boss", 200), ("human", "someone", 200)],
)
def test_only_a_human_or_the_coordinator(guard_client, guard_world, monkeypatch, role, by, status):
    sid = story_with_code(guard_client, guard_world)
    with session_scope(guard_client.app.state.engine) as db:
        db.get(Project, db.get(Story, sid).project_id).coordinator = "boss"
    monkeypatch.setattr(auth, "caller_role", lambda request: role)
    res = call(guard_client, "discard", sid, by=by, reason="r")
    assert res.status_code == status, res.text
    assert bool(records(guard_client, sid)) == (status == 200)
    assert (f"fubala/{sid}" in branches(guard_world)) == (status == 403)


def test_failed_diff_changes_nothing(guard_client, guard_world, monkeypatch):
    sid = story_with_code(guard_client, guard_world)

    def boom(*args):
        raise workspaces.WorkspaceError("boom")

    monkeypatch.setattr(workspaces, "git_bytes", boom)
    res = call(guard_client, "discard", sid, reason="r")
    assert res.status_code == 409, res.text
    assert_intact(guard_client, guard_world, sid, StoryStatus.FAILED)


def test_repeat_after_a_crash_adds_no_record(guard_client, guard_world, monkeypatch):
    sid = story_with_code(guard_client, guard_world)
    with monkeypatch.context() as m:
        m.setattr(workspaces, "discard", lambda *a: None)  # died before removal
        assert call(guard_client, "discard", sid, reason="r").status_code == 200
    update(
        guard_client,
        sid,
        status=StoryStatus.FAILED,
        base_ref=git(guard_world[0], "rev-parse", "main"),
    )
    assert call(guard_client, "discard", sid).status_code == 200
    assert len(records(guard_client, sid)) == 1
    assert f"fubala/{sid}" not in branches(guard_world)


@pytest.mark.parametrize("kind", ["committed", "uncommitted", "orphan"])
def test_retention_keeps_unrecorded_code(guard_client, guard_world, kind):
    sid = story_with_code(
        guard_client, guard_world, StoryStatus.SUPERSEDED,
        commit=kind != "uncommitted", dirty=kind != "committed",
    )  # fmt: skip
    if kind == "orphan":
        with session_scope(guard_client.app.state.engine) as db:
            db.delete(db.get(Story, sid))
    engine = guard_client.app.state.engine
    settings = {**load_settings(engine), "retention_worktree_days": 0}

    assert [c for c in retention.plan(engine, settings, set()).candidates
            if c["story_id"] == sid] == []  # fmt: skip
    retention.sweep(engine, settings, set())
    assert wt_of(guard_world, sid).exists() and f"fubala/{sid}" in branches(guard_world)


@pytest.mark.parametrize("kind", ["merged", "recorded"])
def test_retention_removes_merged_or_recorded_code(guard_client, guard_world, monkeypatch, kind):
    recorded = kind == "recorded"
    sid = story_with_code(
        guard_client, guard_world, StoryStatus.FAILED, commit=recorded, dirty=recorded
    )
    if recorded:
        with monkeypatch.context() as m:
            m.setattr(workspaces, "discard", lambda *a: None)
            assert call(guard_client, "discard", sid, reason="r").status_code == 200
    update(guard_client, sid, status=StoryStatus.SUPERSEDED)
    engine = guard_client.app.state.engine
    settings = {**load_settings(engine), "retention_worktree_days": 0}
    retention.sweep(engine, settings, set())
    assert not wt_of(guard_world, sid).exists() and f"fubala/{sid}" not in branches(guard_world)


def test_squash_merged_done_story_counts_as_merged(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world, StoryStatus.DONE, dirty=False)
    head = workspaces.worktree_head(wt_of(guard_world, sid))
    update(guard_client, sid, merged=True, approved_sha=head)
    with Session(guard_client.app.state.engine) as db:
        assert not discards.pending(discards.load(db, sid))
    update(guard_client, sid, merged=False)
    with Session(guard_client.app.state.engine) as db:
        assert discards.pending(discards.load(db, sid))


def test_epic_abandon_keeps_unmerged_commits(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world, StoryStatus.HUMAN_REVIEW, dirty=False)
    with session_scope(guard_client.app.state.engine) as db:
        epic = Epic(title="e", target_branch="proto/e")
        db.add(epic)
        db.flush()
        db.get(Story, sid).epic_id = epic.id
        epic_id = epic.id
    git(guard_world[0], "branch", "proto/e", "main")
    res = guard_client.post(f"/api/v1/epics/{epic_id}/abandon")
    assert res.status_code == 200, res.text
    assert get(guard_client, sid)["status"] == "superseded"
    assert f"fubala/{sid}" in branches(guard_world) and wt_of(guard_world, sid).exists()


def test_review_cycle_abandon_keeps_unmerged_commits(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world, StoryStatus.HUMAN_REVIEW, dirty=False)
    with session_scope(guard_client.app.state.engine) as db:
        project_id = db.get(Story, sid).project_id
        cycle = ReviewCycle(
            project_id=project_id, review_story_id=sid, from_sha="abc", to_sha="def"
        )
        db.add(cycle)
        db.flush()
        cycle_id = cycle.id
    res = guard_client.post(
        f"/api/v1/projects/{project_id}/review-cycles/{cycle_id}/abandon",
        json={"reason": "r", "by": "human"},
    )
    assert res.status_code == 200, res.text
    assert get(guard_client, sid)["status"] == "superseded"
    assert f"fubala/{sid}" in branches(guard_world) and wt_of(guard_world, sid).exists()


def test_create_saves_a_surviving_branch(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world, dirty=False)
    head = workspaces.worktree_head(wt_of(guard_world, sid))
    git(guard_world[0], "worktree", "remove", "--force", str(wt_of(guard_world, sid)))
    workspaces.create(str(guard_world[0]), sid)
    wip = f"fubala-wip/{sid}-{head[:12]}"
    assert git(guard_world[0], "rev-parse", wip) == head


def test_create_saves_unsaved_files_of_a_legacy_worktree(guard_client, guard_world):
    sid = "legacy1"
    legacy = guard_world[0].parent / workspaces.WORKTREE_DIR / sid
    git(guard_world[0], "worktree", "add", "-q", "-b", f"fubala/{sid}", str(legacy))
    (legacy / "loose.txt").write_text("x\n")
    workspaces.create(str(guard_world[0]), sid)
    [wip] = [b for b in branches(guard_world).split() if b.startswith("fubala-wip/")]
    assert git(guard_world[0], "show", f"{wip}:loose.txt") == "x"


def test_discard_events_keep_working_without_code(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world, commit=False, dirty=False)
    res = call(guard_client, "discard", sid)
    assert res.status_code == 200, res.text
    assert records(guard_client, sid) == []
    assert json.loads(res.text)["status"] == "backlog"


def fail_lookup(monkeypatch, sid):
    """git fails (a timeout on a busy node) on every lookup of the local branch."""
    real = workspaces._git

    def flaky(project_root, *args, **kwargs):
        ref = f"refs/heads/fubala/{sid}"
        if args[0] in ("rev-parse", "for-each-ref") and args[-1].startswith(ref):
            raise workspaces.WorkspaceError("git failed: timed out")
        return real(project_root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", flaky)


def branch_only(client, world, status):
    """A story whose code sits on its branch alone."""
    sid = story_with_code(client, world, status, dirty=False)
    git(world[0], "worktree", "remove", "--force", str(wt_of(world, sid)))
    return sid


@pytest.mark.parametrize("action", PATHS)
def test_git_cannot_tell_keeps_the_branch(guard_client, guard_world, monkeypatch, action):
    status = PATHS[action][0]
    sid = branch_only(guard_client, guard_world, status)
    fail_lookup(monkeypatch, sid)
    res = call(guard_client, action, sid, reason="r")
    assert res.status_code == 409, res.text
    assert f"fubala/{sid}" in branches(guard_world) and records(guard_client, sid) == []
    with Session(guard_client.app.state.engine) as db:
        assert db.get(Story, sid).status == status


def sweep_now(client):
    engine = client.app.state.engine
    settings = {**load_settings(engine), "retention_worktree_days": 0}
    return retention.sweep(engine, settings, set())


def test_sweep_keeps_the_branch_when_git_cannot_tell(guard_client, guard_world, monkeypatch):
    sid = branch_only(guard_client, guard_world, StoryStatus.SUPERSEDED)
    fail_lookup(monkeypatch, sid)
    sweep_now(guard_client)
    assert f"fubala/{sid}" in branches(guard_world)


def test_one_unreadable_story_does_not_stop_the_sweep(guard_client, guard_world, monkeypatch):
    broken = story_with_code(guard_client, guard_world, StoryStatus.SUPERSEDED)
    merged = story_with_code(
        guard_client, guard_world, StoryStatus.SUPERSEDED, commit=False, dirty=False
    )
    real = workspaces.unsaved_paths

    def unreadable(wt):
        if broken in str(wt):
            raise UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "bad byte")
        return real(wt)

    monkeypatch.setattr(workspaces, "unsaved_paths", unreadable)
    sweep_now(guard_client)
    assert wt_of(guard_world, broken).exists() and f"fubala/{broken}" in branches(guard_world)
    assert f"fubala/{merged}" not in branches(guard_world)


@pytest.mark.parametrize("path", ["create", "restore"])
def test_a_failed_lookup_stops_the_branch_reset(guard_client, guard_world, monkeypatch, path):
    sid = branch_only(guard_client, guard_world, StoryStatus.FAILED)
    head = git(guard_world[0], "rev-parse", f"fubala/{sid}")
    # the remote copy lacks the local commit: restore would reset it away
    git(guard_world[0], "push", "-q", "origin", f"main:refs/heads/fubala/{sid}")
    fail_lookup(monkeypatch, sid)
    with pytest.raises(workspaces.WorkspaceError):
        if path == "create":
            workspaces.create(str(guard_world[0]), sid)
        else:
            workspaces.restore_worktree(str(guard_world[0]), sid)
    assert git(guard_world[0], "rev-parse", f"fubala/{sid}") == head


@pytest.mark.parametrize("lookup", ["works", "fails"])
def test_resume_saves_local_commits_before_it_resets(
    guard_client, guard_world, monkeypatch, lookup
):
    sid = branch_only(guard_client, guard_world, StoryStatus.FAILED)
    head = git(guard_world[0], "rev-parse", f"fubala/{sid}")
    # no story branch on the remote: resume falls back to the pushed commit
    pushed = git(guard_world[0], "rev-parse", "main")
    args = (str(guard_world[0]), sid, pushed, None)
    if lookup == "fails":
        fail_lookup(monkeypatch, sid)
        with pytest.raises(workspaces.WorkspaceError, match="timed out"):
            workspaces.resume_pushed_worktree(*args)
        assert git(guard_world[0], "rev-parse", f"fubala/{sid}") == head
    else:
        workspaces.resume_pushed_worktree(*args)
        wip = f"fubala-wip/{sid}-{head[:12]}"
        assert git(guard_world[0], "rev-parse", wip) == head


@pytest.mark.parametrize("when", ["after_plan", "before_rmtree"])
def test_sweep_rechecks_before_it_deletes(guard_client, guard_world, monkeypatch, when):
    sid = story_with_code(
        guard_client, guard_world, StoryStatus.SUPERSEDED, commit=False, dirty=False
    )
    wt = wt_of(guard_world, sid)
    planned = []

    if when == "after_plan":
        real_plan = retention.plan

        def plan_then_commit(*args):
            selected = real_plan(*args)
            planned.extend(c["story_id"] for c in selected.candidates)
            commit_file(wt, "late.txt")
            return selected

        monkeypatch.setattr(retention, "plan", plan_then_commit)
    else:
        real_remove = discards.remove

        def remove_then_write(*args, **kwargs):
            removed = real_remove(*args, **kwargs)
            planned.append(sid)
            wt.mkdir()
            (wt / "late.txt").write_text("x\n")
            return removed

        monkeypatch.setattr(discards, "remove", remove_then_write)
    sweep_now(guard_client)
    assert planned == [sid]
    assert (wt / "late.txt").exists()


def test_push_retry_needs_the_remote_and_records_its_commits(
    guard_client, guard_world, tmp_path, monkeypatch
):
    sid = seed(guard_client, guard_world[0], ProjectDelivery.PUSH, work=False)
    commit_file(wt_of(guard_world, sid), "feature.txt")
    git(wt_of(guard_world, sid), "push", "-q", "origin", f"fubala/{sid}")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", "-b", f"fubala/{sid}", str(guard_world[1]), str(other))
    remote_head = commit_file(other, "remote.txt", "only on the remote\n")
    git(other, "push", "-q", "origin", f"fubala/{sid}")
    update(guard_client, sid, status=StoryStatus.FAILED)

    with monkeypatch.context() as m:
        real = workspaces._git_remote

        def unreadable(repo, root, *args, **kwargs):
            if f"fubala/{sid}" in args[-1]:
                raise workspaces.WorkspaceError("remote down")
            return real(repo, root, *args, **kwargs)

        m.setattr(workspaces, "_git_remote", unreadable)
        res = call(guard_client, "retry_fresh_branch", sid, reason="r")
    assert res.status_code == 502 and "on the remote" in res.text, res.text
    assert f"fubala/{sid}" in branches(guard_world) and wt_of(guard_world, sid).exists()
    assert git(guard_world[1], "rev-parse", f"fubala/{sid}") == remote_head
    assert records(guard_client, sid) == []

    res = call(guard_client, "retry_fresh_branch", sid, reason="r")
    assert res.status_code == 200, res.text
    [rec] = records(guard_client, sid)
    assert rec.commit == remote_head and b"only on the remote" in rec.diff


def test_only_the_diff_route_reads_the_diffs(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world)
    assert call(guard_client, "discard", sid, reason="r").status_code == 200
    statements: list[str] = []

    def capture(conn, cursor, statement, *args):
        if "FROM discard_records" in statement:
            statements.append(statement)

    event.listen(guard_client.app.state.engine, "before_cursor_execute", capture)
    for path in ("", "?view=compact", "/discards"):
        assert guard_client.get(f"/api/v1/stories/{sid}{path}").status_code == 200
    with Session(guard_client.app.state.engine) as db:
        discards.load(db, sid)
    assert len(statements) == 4
    assert not [s for s in statements if "discard_records.diff" in s]


@pytest.mark.parametrize("tool", ["supersede", "discard", "delete", "retry", "re-spec"])
def test_mcp_forwards_the_reason(monkeypatch, tool):
    sent = []

    async def fake(path, body=None):
        sent.append((path, body))
        return {"id": "s1", "title": "t", "status": "queued"}

    monkeypatch.setattr(mcp_tools, "_post", fake)
    monkeypatch.setattr(mcp_tools, "_delete", fake)
    calls = {
        "supersede": lambda: mcp_tools.supersede_story("s1", "why", by="boss", raw=True),
        "discard": lambda: mcp_tools.discard_story("s1", "boss", reason="why", raw=True),
        "delete": lambda: mcp_tools.delete_story("s1", "boss", reason="why", raw=True),
        "retry": lambda: mcp_tools.retry_story("s1", "queued", reason="why", raw=True),
        "re-spec": lambda: mcp_tools.respec_story("s1", reason="why", raw=True),
    }
    asyncio.run(calls[tool]())
    [(path, body)] = sent
    if tool == "delete":
        assert "reason=why" in path
    else:
        assert body["reason"] == "why"


def test_mcp_reads_the_records(guard_client, guard_world):
    sid = story_with_code(guard_client, guard_world)
    assert call(guard_client, "discard", sid, reason="no longer wanted").status_code == 200
    [rec] = records(guard_client, sid)
    listed = asyncio.run(mcp_tools.list_discards(sid))
    assert f"#{rec.id} " in listed and "no longer wanted" in listed
    diff = asyncio.run(mcp_tools.get_discard_diff(sid, rec.id))
    assert "feature.txt" in diff and diff.startswith("diff --git")
