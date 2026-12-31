"""Regression: a story sitting at the human gate WITH an open pull request
approves back into `landing` (idempotent re-land) instead of 409ing.

Why that could break: entering `landing` discards the worktree (the branch
lives on the remote), so the naive approve path would re-run `workspaces.push`,
die on "branch does not exist" and surface a 409 — leaving the operator no way
to re-arm the watch. Kept here, in its own file, so the behaviour stays pinned.
"""

import contextlib

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_status,
)

from app import forge_errors
from app import runner as runner_module
from app.forge import GiteaForge
from app.main import create_app
from tests.test_delivery_push import (
    ScriptedGW,
    _fake_gitea,
    _git_out,
    _push_project,
    init_remote,
    init_repo,
    run_to_human_review,
)
from tests.test_failed_lane import _force_story_row
from tests.test_land_order import _hand_driven


@pytest.mark.usefixtures("stub_proof")
def test_approve_at_gate_with_open_pr_relands_without_pushing(tmp_path, monkeypatch):
    """A gate story whose PR is already open re-enters landing on approve —
    no second push, no second pull request."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    # mergeable False: the poller will bounce the story back to this gate
    # with a merge conflict, which is exactly the state under test
    server = _fake_gitea(pulls={7: {"merged": False, "mergeable": False, "state": "open"}})
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "reland.db"))
    monkeypatch.setattr("app.runner.MAX_CONFLICT_ROUNDS", 0)  # pin the gate bounce
    # sweep Gitea every tick; the conflict DWELL still applies (2s), so the
    # bounce-back is the real, patient verdict rather than a fast-poll fluke
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)
    try:
        use_script_fake(tmp_path, monkeypatch, ScriptedGW())
        with TestClient(create_app(gateway=ScriptedGW())) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "default_model": "echo/dev",
                    "project_root": repo,
                    "write_tools_enabled": True,
                },
            )
            project = client.post(
                "/api/v1/projects",
                json={
                    "name": "p",
                    "root": repo,
                    "delivery": "push",
                    "pr_api_base": f"http://127.0.0.1:{server.server_address[1]}",
                    "pr_repo": "acme/app",
                    "pr_base_branch": "main",
                    "pr_token_file": str(token_file),
                },
            ).json()
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": project["id"]},
            ).json()
            sid = story["id"]
            client.post(f"/api/v1/stories/{sid}/queue")

            # spec gate -> executing -> code gate
            wait_for_status(client, sid, ("human_review", "failed"))
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            gate = wait_for_status(client, sid, ("human_review", "failed"))
            assert gate["status"] == "human_review", gate.get("error")

            # first land: push + PR, then the poller bounces it back
            landed = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            )
            assert landed.status_code == 200, landed.text
            assert landed.json()["status"] == "landing", landed.json()

            bounced = wait_for_status(client, sid, ("human_review",))
            assert bounced["error"] == "land failed: merge conflict"

            # THE regression: approving again must not 409 — it re-lands
            again = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert again.status_code == 200, again.text
            body = again.json()
            assert body["status"] == "landing", body
            assert body["error"] is None
            assert body["pr_index"] == 7

            # and it re-armed the existing PR rather than opening a new one:
            # exactly one create POST, and no branch-update POST
            creates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].endswith("/pulls")
            ]
            assert len(creates) == 1, server.requests
            updates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].split("?")[0].endswith("/update")
            ]
            assert updates == []

            # the watch still works: once the PR merges the story is done
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_retry_stage_landing_resumes_a_failed_story_with_a_pr(tmp_path, monkeypatch):
    """POST /retry {"stage": "landing"} on a failed push+PR story re-arms the
    landing watch directly; without a pull request the same call is a 409."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(pulls={7: {"merged": False, "mergeable": True, "state": "open"}})
    db_path = tmp_path / "reland-retry.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    try:
        use_script_fake(tmp_path, monkeypatch, ScriptedGW())
        with TestClient(create_app(gateway=ScriptedGW())) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "default_model": "echo/dev",
                    "project_root": repo,
                    "write_tools_enabled": True,
                },
            )
            project = client.post(
                "/api/v1/projects",
                json={
                    "name": "p",
                    "root": repo,
                    "delivery": "push",
                    "pr_api_base": f"http://127.0.0.1:{server.server_address[1]}",
                    "pr_repo": "acme/app",
                    "pr_base_branch": "main",
                    "pr_token_file": str(token_file),
                },
            ).json()
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": project["id"]},
            ).json()
            sid = story["id"]

            # a failed story that carries a live PR (as a land failure would):
            # forced via the row so the failure shape is exact
            _force_story_row(
                db_path,
                story_id=sid,
                status="failed",
                error="land failed: merge conflict",
                pr_index=7,
                pr_url="http://gitea.local/acme/app/pulls/7",
                approved_sha="a" * 40,
            )

            # without a pull request the same call must refuse first
            bare = tmp_path / "bare.db"
            monkeypatch.setenv("FUBALA_DATABASE_PATH", str(bare))
            use_script_fake(tmp_path, monkeypatch, ScriptedGW())
            with TestClient(create_app(gateway=ScriptedGW())) as client2:
                client2.patch(
                    "/api/v1/settings",
                    json={
                        "story_poll_interval": 0.05,
                        "default_model": "echo/dev",
                        "project_root": repo,
                        "write_tools_enabled": True,
                    },
                )
                project2 = client2.post(
                    "/api/v1/projects",
                    json={
                        "name": "p2",
                        "root": repo,
                        "delivery": "push",
                        "pr_api_base": f"http://127.0.0.1:{server.server_address[1]}",
                        "pr_repo": "acme/app",
                        "pr_base_branch": "main",
                        "pr_token_file": str(token_file),
                    },
                ).json()
                story2 = client2.post(
                    "/api/v1/stories",
                    json={
                        "title": "feature",
                        "execution": "headless",
                        "project_id": project2["id"],
                    },
                ).json()
                sid2 = story2["id"]
                _force_story_row(bare, story_id=sid2, status="failed")
                denied = client2.post(
                    f"/api/v1/stories/{sid2}/retry", json={"stage": "landing", "by": "t"}
                )
                assert denied.status_code == 409, denied.text
                assert "no pull request" in denied.json()["detail"]

            # back to the first app: retry lands the story on its PR
            monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
            retried = client.post(
                f"/api/v1/stories/{sid}/retry", json={"stage": "landing", "by": "t"}
            )
            assert retried.status_code == 200, retried.text
            body = retried.json()
            assert body["status"] == "landing", body
            assert body["error"] is None
            assert body["pr_index"] == 7

            # the re-armed watch carries the story to done on merge
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_approve_of_a_main_moved_gate_story_updates_the_branch_and_lands(
    tmp_path, monkeypatch
):
    """A gate story whose error says main moved is approved: the branch is
    updated first, the moved head goes green and merged, the story is done."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "moved.db"))
    try:
        use_script_fake(tmp_path, monkeypatch, ScriptedGW())
        with TestClient(create_app(gateway=ScriptedGW())) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "default_model": "echo/dev",
                    "project_root": repo,
                    "write_tools_enabled": True,
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()["id"]
            _force_story_row(
                str(tmp_path / "moved.db"),
                story_id=sid,
                status="human_review",
                spec="spec",
                base_ref="main",
                error="land failed: main moved during land (3 re-land attempts used)",
                pr_index=7,
                pr_url="http://gitea.local/acme/app/pulls/7",
            )
            resp = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "landing"
            assert resp.json()["error"] is None
            updates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].split("?")[0].endswith("/update")
            ]
            assert len(updates) == 1, server.requests
            assert server.pull_heads[7] == "aaa-updated"
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


def _status(state: str, ident: int, description: str) -> dict:
    return {
        "id": ident,
        "updated_at": f"2026-01-01T00:00:{ident:02d}Z",
        "context": "ci / test",
        "status": state,
        "description": description,
    }


def _red(description: str = "old red") -> dict:
    return {"status": "failure", "statuses": [_status("failure", 1, description)]}


@contextlib.contextmanager
def _app(tmp_path, monkeypatch, **fake):
    """A push project on a fake Gitea whose PR 7 is open."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(pulls={7: {"merged": False, "mergeable": True, "state": "open"}}, **fake)
    db_path = str(tmp_path / "red.db")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", db_path)
    try:
        use_script_fake(tmp_path, monkeypatch, ScriptedGW())
        with TestClient(create_app(gateway=ScriptedGW())) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "default_model": "echo/dev",
                    "project_root": repo,
                    "write_tools_enabled": True,
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()["id"]
            yield client, server, sid, repo, db_path
    finally:
        server.shutdown()
        server.server_close()


def _gate_after_red(client, db_path, sid):
    """Stop the scheduler and put the story at the gate after a red landing."""
    runner = _hand_driven(client)
    _force_story_row(
        db_path,
        story_id=sid,
        status="human_review",
        spec="spec",
        base_ref="main",
        error="land failed: old red",
        pr_index=7,
        pr_url="http://gitea.local/acme/app/pulls/7",
        pushed_sha="aaa",
    )
    return runner


def _posts(server, suffix: str) -> int:
    return len(
        [
            r
            for r in server.requests
            if r["method"] == "POST" and r["path"].split("?")[0].endswith(suffix)
        ]
    )


def _story(client, sid) -> dict:
    return client.get(f"/api/v1/stories/{sid}").json()


def _approve(client, sid):
    return client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})


def _polls(client, runner, sid, count: int = 3) -> dict:
    for _ in range(count):
        runner._poll_landing_sync()
    return _story(client, sid)


@pytest.mark.usefixtures("stub_proof")
@pytest.mark.parametrize("action", ["approve", "retry-land"])
def test_red_head_up_to_date_reruns_and_ignores_the_old_red(tmp_path, monkeypatch, action):
    with _app(
        tmp_path,
        monkeypatch,
        pull_heads={7: "aaa"},
        statuses={"aaa": _red()},
        runs={"aaa": [5]},
        update_up_to_date=1,
    ) as (client, server, sid, _repo, db_path):
        runner = _gate_after_red(client, db_path, sid)
        resp = client.post(f"/api/v1/stories/{sid}/{action}", json={"by": "t"})
        assert resp.status_code == 200, resp.text
        assert server.reruns == [5]
        story = _polls(client, runner, sid)
        assert story["status"] == "landing", story
        assert story["error"] is None
        if action == "approve":
            assert any(
                '"re_land": true' in e["data"] and '"approved_by": "t"' in e["data"]
                for e in story["events"]
                if e["kind"] == "status"
            ), story["events"]

        server.statuses["aaa"]["statuses"].append(_status("failure", 2, "new red"))
        story = _polls(client, runner, sid, 1)
        assert story["status"] == "human_review", story
        assert story["error"] == "land failed: new red"


@pytest.mark.usefixtures("stub_proof")
def test_approve_of_a_red_head_behind_its_base_updates_once(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch, pull_heads={7: "aaa"}, statuses={"aaa": _red()}) as (
        client,
        server,
        sid,
        _repo,
        db_path,
    ):
        runner = _gate_after_red(client, db_path, sid)
        assert _approve(client, sid).status_code == 200
        assert _posts(server, "/update") == 1
        story = _polls(client, runner, sid)
        assert story["status"] == "landing", story
        assert story["error"] is None


@pytest.mark.usefixtures("stub_proof")
def test_rearmed_landing_waits_for_pending_and_gates_without_a_result(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
    with _app(
        tmp_path,
        monkeypatch,
        pull_heads={7: "aaa"},
        statuses={"aaa": _red()},
        runs={"aaa": [5]},
        update_up_to_date=1,
    ) as (client, server, sid, _repo, db_path):
        runner = _gate_after_red(client, db_path, sid)
        assert _approve(client, sid).status_code == 200
        old = server.statuses["aaa"]["statuses"][0]
        server.statuses["aaa"]["statuses"] = [old, _status("pending", 2, "running")]
        story = _polls(client, runner, sid)
        assert story["status"] == "landing", story

        server.statuses["aaa"]["statuses"] = [old]
        story = _polls(client, runner, sid, 1)
        assert story["status"] == "human_review", story
        assert story["error"] == "land failed: no new CI result on aaa since the approve"


@pytest.mark.usefixtures("stub_proof")
@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("refused", "merge conflict: cannot update branch"),
        ("no_run", "no workflow run found for aaa"),
        ("unreadable", "status unreadable"),
    ],
)
def test_approve_of_a_red_head_that_cannot_run_stays_at_the_gate(
    tmp_path, monkeypatch, case, reason
):
    fake = {"refused": {"update_refusals": 1}, "no_run": {"update_up_to_date": 1}}
    with _app(
        tmp_path,
        monkeypatch,
        pull_heads={7: "aaa"},
        statuses={"aaa": _red()},
        **fake.get(case, {}),
    ) as (client, server, sid, _repo, db_path):
        _gate_after_red(client, db_path, sid)
        if case == "unreadable":

            def unreadable(*args, **kwargs):
                raise forge_errors.PullRequestError("status unreadable")

            monkeypatch.setattr(GiteaForge, "combined_status", unreadable)
        resp = _approve(client, sid)
        assert resp.status_code == 409, resp.text
        story = _story(client, sid)
        assert story["status"] == "human_review", story
        assert reason in story["error"]
        assert server.reruns == []


@pytest.mark.usefixtures("stub_proof")
@pytest.mark.parametrize("red", [True, False])
def test_approve_with_a_worktree_starts_a_run_only_on_a_red_head(tmp_path, monkeypatch, red):
    """`red`: the head to deliver already carries a red status (no new commit);
    otherwise it is a new commit without any status."""
    with _app(tmp_path, monkeypatch, update_up_to_date=1) as (
        client,
        server,
        sid,
        repo,
        db_path,
    ):
        run_to_human_review(client, sid)
        runner = _hand_driven(client)
        head = _git_out(f"{repo}/.fubala-worktrees/{sid}", "rev-parse", "HEAD")
        server.pull_heads[7] = head
        if red:
            server.statuses[head] = _red()
            server.runs[head] = [5]
        _force_story_row(
            db_path, story_id=sid, pr_index=7, pr_url="http://gitea.local/acme/app/pulls/7"
        )
        resp = _approve(client, sid)
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "landing", resp.json()
        assert server.reruns == ([5] if red else [])
        assert _posts(server, "/update") == (1 if red else 0)
        assert _posts(server, "/pulls") == 0
        assert _polls(client, runner, sid)["status"] == "landing"
