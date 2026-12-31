"""Merged or discarded is visible (merged_state, filter, discard_reason), and
`python -m app.merged_audit` stores only what git proves."""

import asyncio
import json
from datetime import timedelta

import pytest
from finish_guard_helpers import call, commit_file, get, git, story_with_code, update
from sqlalchemy import create_engine, text
from sqlmodel import Session, SQLModel

from app import finish, mcp_tools, merged_audit
from app.db import session_scope
from app.events import bus
from app.main import _add_missing_columns
from app.models import (
    DiscardRecord,
    Project,
    ProjectDelivery,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
    utcnow,
)

pytestmark = pytest.mark.usefixtures("idle_scheduler")


@pytest.mark.parametrize(
    "fields, state",
    [
        ({"no_code_reason": "r", "discard_reason": "d", "merged": False}, "no_code"),
        ({"merged": True, "discard_reason": "d"}, "yes"),
        ({"discard_reason": "d"}, "discarded"),
        ({"discard_reason": "d", "merged": False, "base_ref": "a",
          "status": StoryStatus.SUPERSEDED}, "discarded"),
        ({"discard_reason": "d", "base_ref": "a", "status": StoryStatus.EXECUTING}, "not_checked"),
        ({"merged": False}, "no"),
        ({}, "no"),
        ({"status": StoryStatus.DONE}, "not_checked"),
        ({"kind": StoryKind.INFO, "discard_reason": "d"}, None),
    ],
)  # fmt: skip
def test_merged_state(fields, state):
    assert finish.merged_state(Story(title="s", **fields)) == state


@pytest.mark.parametrize(
    "action, state",
    [
        ("discard", "discarded"),
        ("supersede", "discarded"),
        ("re-spec", "discarded"),
        ("retry_fresh_branch", "not_checked"),
    ],
)
def test_state_and_payload_after_a_throw_away(
    guard_client, guard_world, monkeypatch, action, state
):
    sid = story_with_code(guard_client, guard_world, StoryStatus.HUMAN_REVIEW
                          if action == "discard" else StoryStatus.FAILED)  # fmt: skip
    sent = []
    publish = bus.publish

    def capture(event, data):
        if event == "story" and data["story"]["id"] == sid:
            sent.append(data["story"])
        publish(event, data)

    monkeypatch.setattr(bus, "publish", capture)
    res = call(guard_client, action, sid, reason="not wanted")
    assert res.status_code == 200, res.text
    assert sent[-1]["merged_state"] == state
    assert sent[-1]["discard_reason"] == "not wanted"
    for view in ("full", "compact"):
        detail = guard_client.get(f"/api/v1/stories/{sid}", params={"view": view}).json()
        assert (detail["merged_state"], detail["discard_reason"]) == (state, "not wanted")
    text_view = asyncio.run(mcp_tools.get_story(sid))
    assert "discard_reason: not wanted" in text_view


def test_migration_fills_the_newest_reason_once(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        for sid in ("a", "b"):
            db.add(Story(id=sid, title=sid))
        for reason, age in (("newest", 0), ("older", 1)):
            db.add(DiscardRecord(story_id="a", action="discard", reason=reason, branch="x",
                                 commit="c",
                                 created_at=utcnow() - timedelta(days=age)))  # fmt: skip
        db.commit()
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN discard_reason"))

    def reasons():
        with engine.connect() as conn:
            query = "SELECT id, discard_reason FROM stories ORDER BY id"
            return [tuple(r) for r in conn.execute(text(query))]

    _add_missing_columns(engine)
    assert reasons() == [("a", "newest"), ("b", None)]
    with engine.begin() as conn:
        conn.execute(text("UPDATE stories SET discard_reason = 'kept' WHERE id = 'a'"))
    _add_missing_columns(engine)
    assert reasons() == [("a", "kept"), ("b", None)]


def test_rest_and_mcp_filter(guard_client):
    rows = {
        "yes": {"merged": True},
        "no": {"merged": False},
        "discarded": {"discard_reason": "d"},
        "no_code": {"no_code_reason": "r"},
        "not_checked": {"status": StoryStatus.DONE},
    }
    with session_scope(guard_client.app.state.engine) as db:
        for title, fields in rows.items():
            db.add(Story(title=title, **fields))
        for kind in (StoryKind.INFO, StoryKind.PREP, StoryKind.TASK):
            db.add(Story(title=kind, kind=kind, status=StoryStatus.DONE))
    cases = {state: {state} for state in rows}
    cases["unmerged"] = {"no", "discarded", "not_checked"}
    for value, titles in cases.items():
        res = guard_client.get("/api/v1/stories", params={"merged": value})
        assert {s["title"] for s in res.json()} == titles, value
        via_tool = asyncio.run(mcp_tools.list_stories(merged=value, raw=True))
        assert {s["title"] for s in json.loads(via_tool)} == titles, value
    assert guard_client.get("/api/v1/stories", params={"merged": "maybe"}).status_code == 400
    with pytest.raises(Exception, match="unknown merged"):
        asyncio.run(mcp_tools.list_stories(merged="maybe"))


# ---- the audit ---------------------------------------------------------------


def side_commit(root, name: str) -> str:
    """A commit on its own branch off main; main stays checked out."""
    git(root, "checkout", "-q", "-b", name)
    sha = commit_file(root, f"{name}.txt")
    git(root, "checkout", "-q", "main")
    return sha


def land(root, name: str) -> str:
    sha = side_commit(root, name)
    git(root, "merge", "-q", "--no-ff", name, "-m", f"merge {name}")
    return sha


def add_project(client, root, name="p", **fields) -> str:
    with session_scope(client.app.state.engine) as db:
        project = Project(name=name, root=str(root), delivery=ProjectDelivery.PUSH,
                          **{"pr_base_branch": "main", **fields})  # fmt: skip
        db.add(project)
        db.flush()
        return project.id


def add_done(client, pid, title, **fields) -> str:
    with session_scope(client.app.state.engine) as db:
        story = Story(title=title, project_id=pid, status=StoryStatus.DONE, **fields)
        db.add(story)
        db.flush()
        return story.id


def add_note(client, sid, **data) -> None:
    with session_scope(client.app.state.engine) as db:
        db.add(StoryEvent(story_id=sid, kind="note", data=json.dumps(data)))


def snapshot(client) -> dict:
    with client.app.state.engine.connect() as conn:
        return {
            t.name: sorted(map(repr, conn.execute(t.select()).all()))
            for t in SQLModel.metadata.sorted_tables
        }


def merged_of(client, *sids) -> list:
    return [get(client, sid)["merged"] for sid in sids]


def audit(client, capsys, *, apply=False) -> str:
    merged_audit.audit(client.app.state.engine, apply=apply)
    return capsys.readouterr().out


def test_dry_run_and_apply(guard_client, guard_world, capsys):
    root, _ = guard_world
    base = git(root, "rev-parse", "HEAD")
    # fast-forwards: without an approval note they are on main's first parent line
    git(root, "merge", "-q", "--ff-only", side_commit(root, "ff"))
    ff = git(root, "rev-parse", "HEAD")
    approved, pushed = land(root, "approved"), land(root, "pushed")
    noted, off = land(root, "noted"), side_commit(root, "off")
    pid = add_project(guard_client, root)
    proven = [
        add_done(guard_client, pid, "approved", base_ref=base, approved_sha=approved),
        add_done(guard_client, pid, "pushed", base_ref=base, pushed_sha=pushed),
        add_done(guard_client, pid, "confirmed", base_ref=base, approved_sha=ff),
    ]
    add_note(guard_client, proven[2], approval=True, approved_sha=ff)
    subject = add_done(guard_client, pid, "subject", base_ref=base)
    commit_file(root, "subject.txt")
    git(root, "commit", "-q", "--amend", "-m", f"story {subject[:8]}: by hand")
    by_hand = git(root, "rev-parse", "HEAD")
    git(root, "push", "-q", "origin", "main")
    unproven = [
        subject,
        add_done(guard_client, pid, "note only", base_ref=base,
                 coder_note=f"SECRETWORDS landed as {noted[:10]} in PR #42"),
        add_done(guard_client, pid, "off target", base_ref=base, approved_sha=off,
                 pushed_sha=pushed),
        add_done(guard_client, pid, "fast forward", base_ref=base, approved_sha=ff),
    ]  # fmt: skip
    add_done(guard_client, pid, "closed", no_code_reason="nothing to do", merged=False)
    add_done(guard_client, pid, "already", merged=True)
    add_done(guard_client, pid, "refused", merged=False)
    add_done(guard_client, None, "loose")

    before = snapshot(guard_client)
    out = audit(guard_client, capsys)
    assert snapshot(guard_client) == before
    assert "p: merged (stored) 1, proven now 3, no code 1, not merged 1, not checked 4" in out
    assert "(no project): merged (stored) 0, proven now 0" in out
    for sid in proven:
        assert f"proven {sid}" in out
    for sid in unproven:
        assert f"not checked {sid}" in out
    assert f"target commits naming the id: {by_hand[:12]}" in out
    assert f"commits in notes: {noted[:12]} (on target)" in out
    assert "PRs in notes: #42" in out
    assert "SECRETWORDS" not in out

    audit(guard_client, capsys, apply=True)
    assert merged_of(guard_client, *proven) == [True, True, True]
    assert merged_of(guard_client, *unproven) == [None] * 4
    first = get(guard_client, proven[0])
    assert (first["merged_sha"], first["merged_branch"]) == (approved, "main")
    stored = snapshot(guard_client)
    assert "proven now 0" in audit(guard_client, capsys, apply=True)
    assert snapshot(guard_client) == stored


@pytest.mark.parametrize(
    "break_it, cause",
    [
        ("remote", "the remote cannot be read"),
        ("target", "target branch nope does not exist"),
        ("token", "not checked"),
    ],
)
def test_git_or_token_error_is_not_checked(
    guard_client, guard_world, capsys, tmp_path, break_it, cause
):
    root, bare = guard_world
    base = git(root, "rev-parse", "HEAD")
    sha = land(root, "work")
    git(root, "push", "-q", "origin", "main")
    fields = {
        "remote": {},
        "target": {"pr_base_branch": "nope"},
        "token": {"pr_token_file": str(tmp_path / "missing")},
    }[break_it]
    pid = add_project(guard_client, root, **fields)
    sid = add_done(guard_client, pid, "s", base_ref=base, approved_sha=sha)
    if break_it == "remote":
        bare.rename(bare.with_name("away.git"))
    out = audit(guard_client, capsys, apply=True)
    assert f"not checked {sid}" in out and cause in out
    assert merged_of(guard_client, sid) == [None]


def test_one_failing_project_does_not_stop_the_others(
    guard_client, guard_world, capsys, monkeypatch
):
    root, _ = guard_world
    base = git(root, "rev-parse", "HEAD")
    sha = land(root, "work")
    git(root, "push", "-q", "origin", "main")
    add_project(guard_client, root, "a-broken")
    pid = add_project(guard_client, root, "b-fine")
    sid = add_done(guard_client, pid, "s", base_ref=base, approved_sha=sha)
    real = merged_audit._audit_project

    def flaky(engine, name, *args):
        if name == "a-broken":
            raise RuntimeError("boom")
        real(engine, name, *args)

    monkeypatch.setattr(merged_audit, "_audit_project", flaky)
    out = audit(guard_client, capsys, apply=True)
    assert "a-broken: audit failed: boom" in out
    assert merged_of(guard_client, sid) == [True]


def test_store_leaves_a_story_that_changed_meanwhile(guard_client):
    sid = add_done(guard_client, None, "s")
    update(guard_client, sid, status=StoryStatus.BACKLOG)
    with Session(guard_client.app.state.engine) as db:
        proof = finish.Proof(True, sha="abc", branch="main")
        assert finish.store_audit_proof(db, sid, proof) is False
