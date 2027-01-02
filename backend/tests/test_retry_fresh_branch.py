"""retry with fresh_branch: rebuild a story from the current tip of its target.

Found 4 Dec on ems story 4a9f1e33: two retries at queued kept the discarded
attempt on fubala/<id>, and the worktree had no origin/<target> to diff against.

The pod fix (the target ref in the bundle, `$4` of SYNC_SCRIPT) is checked at
the bundle and argv level only; a real pod run is still needed to call the
live defect fixed.

Mutation table (mutated line -> test that turns red):

- retry_story: drop `story.base_ref = fresh["new_base_ref"]`
  -> test_fresh_retry_push_rebuilds_from_origin_tip
- workspaces.reset_story_branch: drop the `discard(...)` call
  -> test_fresh_retry_push_rebuilds_from_origin_tip
- workspaces.reset_story_branch: drop the `push origin --delete`
  -> test_fresh_retry_push_rebuilds_from_origin_tip
- workspaces.reset_story_branch: drop the `update-ref -d` of the tracking
  -> test_fresh_retry_push_rebuilds_from_origin_tip
- workspaces.resolve_target_tip: skip the fetch (stale origin/<t>)
  -> test_fresh_retry_push_rebuilds_from_origin_tip
- retry_story: drop `story.pr_index = None` (or pr_url / pushed_sha)
  -> test_fresh_retry_push_rebuilds_from_origin_tip
- retry_story: drop the `branch_reset` record_event
  -> test_branch_reset_event_records_old_new_and_by
- retry_story: stage guard `("queued", "executing")` widened
  -> test_fresh_branch_needs_queued_or_executing
- retry_story: drop the external-execution 409
  -> test_fresh_branch_refuses_external_execution
- retry_story: fresh path leaves base_ref empty / not applied
  -> test_fresh_retry_queued_is_picked_up_as_executing
- workspaces.ensure_target_remote_ref: drop the fetch
  -> test_origin_target_resolves_in_new_worktree
- workspaces.ensure_target_remote_ref: write origin/* without an origin
  -> test_merge_delivery_without_origin_has_no_fake_ref
- workspaces.snapshot_bundle: drop `args.append(target_ref)`
  -> test_bundle_and_sync_argv_carry_the_target_ref
- pods.sync_workspace: drop `argv.append(target_ref)` / the "" for `$3`
  -> test_bundle_and_sync_argv_carry_the_target_ref
- mcp_tools.retry_story: drop `body["fresh_branch"] = True`
  -> test_mcp_retry_story_documents_and_forwards
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from db_rows import force_row
from headless_helpers import wait_for_condition
from test_land_conflict_round import break_get_url
from test_pod_executor import SETTINGS, FakeKube

from app import mcp_tools, pods, workspaces
from app.models import ProjectDelivery
from app.routers.stories import PROPOSAL_DETAIL

SPEC = "## Goal\nx\n\n## Implementation steps\n1. y\n\n## Acceptance checks\n- [ ] z\n"


def git(cwd, *args: str, check: bool = True) -> str:
    res = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, capture_output=True, text=True, check=check,
    )  # fmt: skip
    return res.stdout.strip()


def _commit(repo, name: str) -> str:
    Path(repo, name).write_text(name)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD")


def make_push(tmp_path):
    """(origin bare, root clone, second clone to move origin/main with)."""
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    root = tmp_path / "root"
    git(tmp_path, "clone", "-q", str(origin), str(root))
    git(root, "checkout", "-q", "-b", "main")
    _commit(root, "base.txt")
    git(root, "push", "-q", "origin", "main")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(origin), str(other))
    return origin, root, other


def make_merge(tmp_path):
    root = tmp_path / "mroot"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    _commit(root, "base.txt")
    return root


def _story_with_old_attempt(root, sid: str, *, push: bool) -> str:
    wt, _base, _new = workspaces.create(str(root), sid, None)
    old = _commit(wt, "old.txt")
    if push:
        git(wt, "push", "-q", "origin", f"fubala/{sid}")
        git(root, "fetch", "-q", "origin")
    return old


def _fail_story(client, tmp_path, root, sid, **extra):
    force_row(
        tmp_path / "test.db", "stories", sid,
        status="failed", spec=SPEC, base_ref=git(root, "rev-parse", "HEAD"), **extra,
    )  # fmt: skip


def _new_story(client, root, delivery: str = "merge") -> str:
    project = client.post(
        "/api/v1/projects", json={"name": "p", "root": str(root), "delivery": delivery}
    ).json()
    return client.post(
        "/api/v1/stories", json={"title": "fresh", "project_id": project["id"]}
    ).json()["id"]


def _events(client, sid: str, kind: str) -> list[dict]:
    detail = client.get(f"/api/v1/stories/{sid}").json()
    return [json.loads(e.get("data") or "{}") for e in detail["events"] if e["kind"] == kind]


def test_fresh_retry_push_rebuilds_from_origin_tip(client, tmp_path):
    origin, root, other = make_push(tmp_path)
    sid = _new_story(client, root, "push")
    old = _story_with_old_attempt(root, sid, push=True)
    assert git(origin, "rev-parse", f"fubala/{sid}") == old
    _fail_story(client, tmp_path, root, sid, pr_index=7, pr_url="http://x/7", pushed_sha=old)
    # the target moves on after the failed attempt
    git(other, "pull", "-q", "origin", "main")
    tip = _commit(other, "later.txt")
    git(other, "push", "-q", "origin", "main")

    r = client.post(
        f"/api/v1/stories/{sid}/retry",
        json={"stage": "queued", "fresh_branch": True, "reason": "r", "by": "t"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["base_ref"] == tip
    assert body["pr_index"] is None and body["pr_url"] is None and body["pushed_sha"] is None
    assert body["spec"] == SPEC

    # no fubala/<id> ref anywhere still reaches the old commit
    local = (f"refs/heads/fubala/{sid}", f"refs/remotes/origin/fubala/{sid}")
    assert git(root, "for-each-ref", *local) == ""
    assert git(origin, "for-each-ref", f"refs/heads/fubala/{sid}") == ""
    # the coder setup forks from the tip: worktree HEAD equals it, old commit absent
    wt, base, created = workspaces.create(str(root), sid, "refs/remotes/origin/main")
    assert created and base == tip
    assert git(wt, "rev-parse", "HEAD") == tip
    assert subprocess.run(
        ["git", "-C", str(wt), "merge-base", "--is-ancestor", old, "HEAD"]
    ).returncode != 0


def test_fresh_retry_is_refused_when_origin_cannot_be_read(client, tmp_path, monkeypatch):
    origin, root, _other = make_push(tmp_path)
    sid = _new_story(client, root, "push")
    old = _story_with_old_attempt(root, sid, push=True)
    _fail_story(client, tmp_path, root, sid)
    hits = break_get_url(monkeypatch)

    r = client.post(
        f"/api/v1/stories/{sid}/retry", json={"stage": "queued", "fresh_branch": True}
    )

    assert hits
    assert r.status_code == 502, r.text
    assert "cannot tell whether origin exists: git failed: timed out" in r.text
    assert "without an origin remote" not in r.text
    assert git(root, "rev-parse", f"fubala/{sid}") == old
    assert git(origin, "rev-parse", f"fubala/{sid}") == old


def test_branch_reset_event_records_old_new_and_by(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _new_story(client, root)
    _story_with_old_attempt(root, sid, push=False)
    _fail_story(client, tmp_path, root, sid)
    old_base = client.get(f"/api/v1/stories/{sid}").json()["base_ref"]
    tip = git(root, "rev-parse", "HEAD")
    r = client.post(
        f"/api/v1/stories/{sid}/retry",
        json={"stage": "executing", "fresh_branch": True, "reason": "r", "by": "lead"},
    )
    assert r.status_code == 200, r.text
    (event,) = _events(client, sid, "branch_reset")
    assert event == {"old_base_ref": old_base, "new_base_ref": tip, "by": "lead"}
    assert git(root, "branch", "--list", f"fubala/{sid}") == ""


def test_fresh_branch_needs_queued_or_executing(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _new_story(client, root)
    _fail_story(client, tmp_path, root, sid)
    r = client.post(
        f"/api/v1/stories/{sid}/retry", json={"stage": "ai_review", "fresh_branch": True}
    )
    assert r.status_code == 400, r.text
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "failed"


def test_fresh_branch_refuses_external_execution(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _new_story(client, root)
    _fail_story(client, tmp_path, root, sid, execution="external")
    r = client.post(
        f"/api/v1/stories/{sid}/retry", json={"stage": "queued", "fresh_branch": True}
    )
    assert r.status_code == 409, r.text
    assert _events(client, sid, "branch_reset") == []


def _empty_spec_story(client, tmp_path, root, **extra):
    sid = _new_story(client, root)
    _story_with_old_attempt(root, sid, push=False)
    force_row(
        tmp_path / "test.db", "stories", sid,
        status="failed", spec="", base_ref=git(root, "rev-parse", "HEAD"), **extra,
    )  # fmt: skip
    return sid


def _snapshot(client, root, sid) -> dict:
    wt = workspaces.worktree_path(str(root), sid)
    story = client.get(f"/api/v1/stories/{sid}").json()
    return {
        "branch": git(root, "rev-parse", f"fubala/{sid}"),
        "worktree": wt.exists(),
        "worktree_head": git(wt, "rev-parse", "HEAD") if wt.exists() else None,
        "row": {
            k: story[k] for k in ("status", "base_ref", "error", "pr_index", "pr_url")
        },
        "events": story["events"],
    }


def test_refused_empty_spec_fresh_retry_has_no_side_effects(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _empty_spec_story(client, tmp_path, root, pr_index=7, pr_url="http://x/7", error="boom")
    before = _snapshot(client, root, sid)
    assert before["worktree"] and before["row"]["status"] == "failed"
    r = client.post(
        f"/api/v1/stories/{sid}/retry",
        json={"stage": "executing", "fresh_branch": True, "by": "t"},
    )
    assert r.status_code == 409, r.text
    assert "respec_story" in r.json()["detail"]
    assert _snapshot(client, root, sid) == before


_PROPOSED_FRESH = (
    "only failed, backlog or queued stories can be retried (story is proposed)"
)


def test_fresh_retry_proposed_empty_spec_gets_the_status_detail(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _empty_spec_story(client, tmp_path, root)
    force_row(tmp_path / "test.db", "stories", sid, status="proposed")
    before = _snapshot(client, root, sid)
    r = client.post(
        f"/api/v1/stories/{sid}/retry", json={"stage": "executing", "fresh_branch": True}
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == _PROPOSED_FRESH
    assert _snapshot(client, root, sid) == before


def test_fresh_retry_external_empty_spec_gets_the_external_detail(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _empty_spec_story(client, tmp_path, root, execution="external")
    r = client.post(
        f"/api/v1/stories/{sid}/retry", json={"stage": "executing", "fresh_branch": True}
    )
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "fresh_branch is not available for externally executed stories"


def test_plain_retry_proposed_empty_spec_gets_the_proposal_detail(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _empty_spec_story(client, tmp_path, root)
    force_row(tmp_path / "test.db", "stories", sid, status="proposed")
    r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "executing"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == PROPOSAL_DETAIL


def test_plain_retry_external_empty_spec_gets_the_no_spec_detail(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _empty_spec_story(client, tmp_path, root, execution="external")
    r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "executing"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "story has no spec: use respec_story (or retry with stage queued)"
    )


def _status_after_retry(client, sid) -> list[str]:
    events = _events(client, sid, "status")
    start = None
    for i, e in enumerate(events):
        if e.get("retry"):
            start = i
    if start is None:
        return []
    return [e.get("to") for e in events[start:]]


def test_fresh_retry_queued_is_picked_up_as_executing(client, tmp_path):
    root = make_merge(tmp_path)
    sid = _new_story(client, root)
    _story_with_old_attempt(root, sid, push=False)
    _fail_story(client, tmp_path, root, sid)
    r = client.post(
        f"/api/v1/stories/{sid}/retry",
        json={"stage": "queued", "fresh_branch": True, "reason": "r"},
    )
    assert r.status_code == 200, r.text
    # the former loop broke on any "executing", even a pre-retry one, and raced the pipeline
    wait_for_condition(
        lambda: "executing" in _status_after_retry(client, sid), "executing after the retry"
    )
    after = _status_after_retry(client, sid)
    assert "executing" in after, after
    assert "in_progress" not in after, after
    got = client.get(f"/api/v1/stories/{sid}").json()
    assert got["spec"] == SPEC and got["base_ref"]


def test_origin_target_resolves_in_new_worktree(tmp_path):
    origin, root, other = make_push(tmp_path)
    git(other, "pull", "-q", "origin", "main")
    tip = _commit(other, "later.txt")
    git(other, "push", "-q", "origin", "main")
    for delivery in (ProjectDelivery.PUSH, ProjectDelivery.MERGE):
        git(root, "update-ref", "-d", "refs/remotes/origin/main")
        wt, _b, _n = workspaces.create(str(root), f"s-{delivery}", None)
        msg = workspaces.ensure_target_remote_ref(str(root), "main")
        assert msg == ""
        assert git(wt, "rev-parse", "origin/main") == tip


def test_merge_delivery_without_origin_has_no_fake_ref(tmp_path):
    root = make_merge(tmp_path)
    wt, _b, _n = workspaces.create(str(root), "s1", "refs/heads/main")
    msg = workspaces.ensure_target_remote_ref(str(root), "main")
    assert msg == ""
    assert git(wt, "rev-parse", "main") == git(root, "rev-parse", "HEAD")
    assert git(root, "for-each-ref", "refs/remotes/") == ""


def test_failed_fetch_is_a_message_not_an_error(tmp_path):
    origin, root, _other = make_push(tmp_path)
    msg = workspaces.ensure_target_remote_ref(
        str(root), "no-such-branch"
    )
    assert msg.startswith("fetch of origin/no-such-branch failed")


def test_bundle_and_sync_argv_carry_the_target_ref(tmp_path, monkeypatch):
    origin, root, other = make_push(tmp_path)
    for var, val in (("POD_NAME", "fubala-0"), ("POD_UID", "uid-1"), ("NODE_NAME", "n1")):
        monkeypatch.setenv(var, val)
    ref = "refs/remotes/origin/main"
    wt, _b, _n = workspaces.create(str(root), "pod1", ref)
    bundle, _sha = workspaces.snapshot_bundle(wt, "pod1", target_ref=ref)
    f = tmp_path / "t.bundle"
    f.write_bytes(bundle)
    assert ref in git(tmp_path, "bundle", "list-heads", str(f))
    plain, _ = workspaces.snapshot_bundle(wt, "pod1")
    f.write_bytes(plain)
    assert ref not in git(tmp_path, "bundle", "list-heads", str(f))

    kube = FakeKube()
    ex = pods.PodExecutor(
        "pod1", {**SETTINGS, "run_executor": "pod"}, kube_factory=lambda: kube, mode="pod"
    )
    ex.sync_workspace(wt)
    argv = next(a for a, _ in kube.execs if a[:3] == ["sh", "-c", pods.SYNC_SCRIPT])
    assert argv[-2:] == ["", ref]  # $3 empty (no reset_to), $4 the target ref
    ex.sync_workspace(wt)  # incremental: no target ref
    argv2 = [a for a, _ in kube.execs if a[:3] == ["sh", "-c", pods.SYNC_SCRIPT]][-1]
    assert ref not in argv2


def test_mcp_retry_story_documents_and_forwards(monkeypatch):
    assert "fresh_branch" in (mcp_tools.retry_story.__doc__ or "")
    posted = {}

    async def fake_post(path, body=None):
        posted[path] = body
        return {"id": "x", "title": "t", "status": "queued"}

    monkeypatch.setattr(mcp_tools, "_post", fake_post)
    asyncio.run(mcp_tools.retry_story("s1", "queued", fresh_branch=True, raw=True))
    assert posted["/stories/s1/retry"] == {"stage": "queued", "fresh_branch": True}
    posted.clear()
    asyncio.run(mcp_tools.retry_story("s1", "queued", raw=True))
    assert "fresh_branch" not in posted["/stories/s1/retry"]
