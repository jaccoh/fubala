"""The newest post-merge run and story counts on the project out."""

from __future__ import annotations

import json
from datetime import timedelta

from test_mcp_http import app_client, call, call_raw  # noqa: F401

from app.db import session_scope
from app.models import PostMergeRun, Story, StoryStatus, utcnow


def _project(c, name, tmp_path) -> str:
    root = tmp_path / name
    root.mkdir()
    return c.post("/api/v1/projects", json={"name": name, "root": str(root)}).json()["id"]


def _run(c, pid, status, sha="abc1234def", age=10, **kw):
    with session_scope(c.app.state.engine) as db:
        db.add(
            PostMergeRun(
                project_id=pid,
                head_sha=sha,
                status=status,
                started_at=utcnow() - timedelta(seconds=age),
                **kw,
            )
        )


def _story(c, pid, state):
    with session_scope(c.app.state.engine) as db:
        db.add(Story(title="s", project_id=pid, status=StoryStatus.DONE, post_merge_state=state))


def _pm(c, pid):
    return next(p for p in c.get("/api/v1/projects").json() if p["id"] == pid)["post_merge"]


def test_no_run_is_null(app_client, tmp_path):  # noqa: F811
    pid = _project(app_client, "a", tmp_path)
    _story(app_client, pid, "pending")
    assert _pm(app_client, pid) is None


def test_red_then_green(app_client, tmp_path):  # noqa: F811
    pid = _project(app_client, "a", tmp_path)
    now = utcnow()
    _run(app_client, pid, "red", exit_code=1, finished_at=now, output_tail="boom", age=60)
    pm = _pm(app_client, pid)
    assert pm["status"] == "red" and pm["exit_code"] == 1
    assert pm["head_sha"] == "abc1234def" and pm["output_tail"] == "boom"
    assert pm["finished_at"]
    text = call(app_client, "get_project", {"project": pid})
    assert "red" in text and "abc1234def" in text
    _run(app_client, pid, "green", sha="fff9999aaa", exit_code=0, finished_at=now, age=5)
    assert _pm(app_client, pid)["status"] == "green"


def test_running_has_no_finished_at(app_client, tmp_path):  # noqa: F811
    pid = _project(app_client, "a", tmp_path)
    _run(app_client, pid, "running")
    pm = _pm(app_client, pid)
    assert pm["status"] == "running" and pm["finished_at"] is None


def test_story_counts(app_client, tmp_path):  # noqa: F811
    pid = _project(app_client, "a", tmp_path)
    other = _project(app_client, "b", tmp_path)
    _run(app_client, pid, "green")
    for state in ("pending", "pending", "red", None):
        _story(app_client, pid, state)
    _story(app_client, other, "red")
    pm = _pm(app_client, pid)
    assert (pm["pending_stories"], pm["red_stories"]) == (2, 1)


def test_list_has_key_on_every_project(app_client, tmp_path):  # noqa: F811
    pid = _project(app_client, "a", tmp_path)
    _project(app_client, "b", tmp_path)
    _run(app_client, pid, "green")
    projects = app_client.get("/api/v1/projects").json()
    assert len(projects) == 2 and all("post_merge" in p for p in projects)


def test_unredacted_row_comes_back_redacted(app_client, tmp_path):  # noqa: F811
    pid = _project(app_client, "a", tmp_path)
    token = "ghp_" + "A" * 36
    _run(
        app_client, pid, "red", exit_code=1, finished_at=utcnow(), output_tail=f"out {token}"
    )
    tail = _pm(app_client, pid)["output_tail"]
    assert token not in tail and "[REDACTED" in tail
    text = json.dumps(call_raw(app_client, "get_project", {"project": pid}))
    assert token not in text and "[REDACTED" in text
