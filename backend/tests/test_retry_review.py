"""Retry to ai_review from the code gate: run an INCOMPLETE review again."""

from __future__ import annotations

import json
import sys
import time

import pytest
from conftest import MINIMAL_SPEC
from sqlmodel import select
from test_review_session import ReviewGW, _git

from app import settings_store, workspaces
from app.db import session_scope
from app.models import Project, Story, StoryEvent, StoryGate, StoryStatus


def _seed(client, tmp_path, *, verify=True, **fields):
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    engine = client.app.state.engine
    settings_store.save_settings(engine, {"project_root": str(repo), "write_tools_enabled": True})
    wt, base, _ = workspaces.create(str(repo), "s1")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    # the project's test command: fails when the production line is changed
    (wt / "check.py").write_text(
        "import sys\nsys.exit(0 if 'return a + b' in open('calc.py').read() else 1)\n"
    )
    result = {"command": "true", "passed": True, "attempts": 1,
              "tree": workspaces.worktree_tree(wt)}
    values = dict(
        status=StoryStatus.HUMAN_REVIEW, spec=MINIMAL_SPEC, base_ref=base,
        ai_verdict="incomplete", gate_code=StoryGate.HUMAN, model="fake/model",
        verify_result=json.dumps(result) if verify else None,
    )
    with session_scope(engine) as db:
        db.add(Project(id="p1", name="demo", root=str(repo),
                       test_command=f"{sys.executable} check.py"))
        db.add(Story(id="s1", title="add calc", project_id="p1", **(values | fields)))
    return wt


def _retry(client, reason="test path was wrong"):
    return client.post(
        "/api/v1/stories/s1/retry",
        json={"stage": "ai_review", "by": "t", "reason": reason},
    )


@pytest.mark.parametrize("verify", [True, False], ids=["same-tree", "no-verify"])
def test_an_incomplete_review_runs_again(client, tmp_path, verify):
    gw = ReviewGW()
    client.app.state.story_runner.gateway = gw
    _seed(client, tmp_path, verify=verify)
    r = _retry(client)
    assert r.status_code == 200, r.text
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        story = client.get("/api/v1/stories/s1").json()
        if story["status"] == "human_review" and story["ai_review"]:
            break
        time.sleep(0.05)
    assert story["status"] == "human_review" and "## Review evidence" in story["ai_review"]
    assert "Mutation 1: **killed**" in story["ai_review"]
    assert any(c["last"].startswith("=== REVIEW EVIDENCE") for c in gw.calls)
    assert not any("=== CODE REQUEST" in c["last"] for c in gw.calls)
    with session_scope(client.app.state.engine) as db:
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id == "s1")).all()
        kinds = [e.kind for e in events]
        notes = [json.loads(e.data).get("reason") for e in events if e.kind == "note"]
    assert "verify" not in kinds
    assert "operator retry from stage ai_review: test path was wrong" in notes


@pytest.mark.parametrize(
    ("fields", "detail"),
    [
        ({"ai_verdict": "approved"}, "verdict is approved"),
        ({"ai_verdict": "rejected"}, "verdict is rejected"),
        ({"land_state": "approving:2099-01-01T00:00:00Z:1:t"}, "approve is in flight"),
        ({"execution": "external"}, "externally executed"),
        ({"base_ref": None}, "no code to review"),
    ],
    ids=["approved", "changes-requested", "approving", "external", "no-code"],
)
def test_run_again_is_refused(client, tmp_path, fields, detail):
    _seed(client, tmp_path, **fields)
    r = _retry(client)
    assert r.status_code == 409 and detail in r.json()["detail"], r.text


@pytest.mark.parametrize("change", ["commit", "merge", "no-worktree"])
def test_a_changed_tree_is_refused(client, tmp_path, change):
    wt = _seed(client, tmp_path)
    commit = ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "more")
    if change == "commit":
        _git(wt, "add", "-A")
        _git(wt, *commit)
    elif change == "merge":
        _git(wt, "branch", "side")
        _git(wt, "checkout", "-q", "side")
        _git(wt, "add", "-A")
        _git(wt, *commit)
        _git(wt, "checkout", "-q", "-")
        _git(wt, "-c", "user.name=t", "-c", "user.email=t@t",
             "merge", "--no-ff", "--no-commit", "side")
    else:
        workspaces.worktree_path(str(tmp_path / "project"), "s1").rename(tmp_path / "gone")
    r = _retry(client)
    assert r.status_code == 409 and "reject the story instead" in r.json()["detail"], r.text


def test_a_missing_worktree_without_a_verify_result_is_refused(client, tmp_path):
    _seed(client, tmp_path, verify=False)
    workspaces.worktree_path(str(tmp_path / "project"), "s1").rename(tmp_path / "gone")
    r = _retry(client)
    assert r.status_code == 409 and "reject the story instead" in r.json()["detail"], r.text
    assert client.get("/api/v1/stories/s1").json()["status"] == "human_review"


def test_run_again_needs_a_reason(client, tmp_path):
    _seed(client, tmp_path)
    r = _retry(client, reason="  ")
    assert r.status_code == 400, r.text
    assert client.get("/api/v1/stories/s1").json()["status"] == "human_review"
