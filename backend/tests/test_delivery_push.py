"""Delivery mode "push": approving pushes the story branch to the remote
(and optionally opens a Gitea PR) instead of merging into the root checkout."""

import json
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import legacy_schema
import pytest
from conftest import MINIMAL_SPEC
from fastapi.testclient import TestClient
from headless_helpers import (
    cli_calls,
    use_script_fake,
    wait_for_status,
)
from sqlalchemy import text
from sqlmodel import Session

from app import workspaces
from app.main import create_app
from app.models import Story


def init_repo(tmp_path) -> str:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return str(repo)


def init_remote(tmp_path, repo: str) -> str:
    """A bare repo wired up as `origin` of the working repo."""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "-C", repo, "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(
        ["git", "-C", repo, "push", "-q", "origin", "HEAD:refs/heads/main"], check=True
    )
    return str(bare)


def _git_out(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


class ScriptedGW:
    """App gateway: spec -> ai review approve -> code review approve.

    Answers only the spec, AI review and code review phases. The coder rounds
    (first CODE round and the reject rerun) run through the fake claude CLI in
    `script` mode (`use_script_fake`, env from `script_env`).

    Routed on the runner's prompt phase markers (conftest STORY_PHASE_MARKERS),
    NOT on a call counter: a story that passes the same stage twice (the
    reject -> coder-rerun in the re-approval test) would otherwise exhaust the
    script."""

    def __init__(self, rework_content: str | None = None):
        self.calls = 0
        # what a reject rerun / a second code round writes on top of the
        # first round's feature (None: the same content again, a no-op)
        self.rework_content = rework_content

    @staticmethod
    def _last_user_text(messages) -> str:
        for message in reversed(messages):
            if message.get("role") == "user":
                return str(message.get("content") or "")
        return ""

    def script_env(self) -> dict[str, str]:
        """The fake CLI's `script` env: what every code round writes."""
        content = "VALUE = 'pushed'\n"
        rework = self.rework_content or content
        env = {
            "FAKE_CLAUDE_WRITE_PATH": "feature.py",
            "FAKE_CLAUDE_WRITE_CONTENT": content,
            # the reject rerun must write feature.py again
            "FAKE_CLAUDE_RETRY_CONTENT": rework,
        }
        if self.rework_content:
            env["FAKE_CLAUDE_REWRITE_CONTENT"] = rework
        return env

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        from app.providers import Delta as D
        from app.providers import Usage as U

        self.calls += 1
        prompt = self._last_user_text(messages)
        if "=== SPEC REQUEST ===" in prompt:  # spec
            yield D(text=MINIMAL_SPEC)
        elif "=== AI REVIEW REQUEST ===" in prompt:  # ai review of spec
            yield D(text="fine\n\nVERDICT: APPROVED")
        else:  # code review (verdict-bearing text, no tools)
            yield D(text="diff matches spec\n\nVERDICT: APPROVED")
        yield U(prompt_tokens=1, completion_tokens=1)


def run_to_human_review(client, sid) -> dict:
    client.post(f"/api/v1/stories/{sid}/queue")
    current = wait_for_status(client, sid, ("human_review", "failed"))
    assert current["status"] == "human_review", current.get("error")
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    return wait_for_status(client, sid, ("human_review", "failed", "done"))


def note_events(detail: dict) -> list[dict]:
    return [
        json.loads(e.get("data") or "{}")
        for e in detail.get("events", [])
        if e.get("kind") == "note"
    ]


# ---- workspaces.push -------------------------------------------------------


def test_push_pushes_branch_and_leaves_root_untouched(tmp_path):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'pushed'\n")
    head_before = _git_out(repo, "rev-parse", "HEAD")

    sha = workspaces.push(repo, "story1")

    assert sha == _git_out(repo, "rev-parse", "fubala/story1")
    # the remote now owns the branch with the work on it
    assert _git_out(bare, "rev-parse", "--verify", "refs/heads/fubala/story1") == sha
    assert "VALUE = 'pushed'" in _git_out(bare, "show", "refs/heads/fubala/story1:feature.py")
    # the root checkout is never touched
    assert _git_out(repo, "rev-parse", "HEAD") == head_before
    assert not (Path(repo) / "feature.py").exists()
    assert _git_out(repo, "status", "--porcelain") == ""


def test_push_missing_branch_is_an_error(tmp_path):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.push(repo, "nope")


def test_push_retries_overwrite_the_remote_ref(tmp_path):
    """A re-run story rewrites its branch; the second push must win."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'v1'\n")
    first = workspaces.push(repo, "story1")
    # simulate a retry: rewrite the branch tip (reset to base, new commit)
    base = _git_out(repo, "rev-parse", "main")
    subprocess.run(["git", "-C", str(wt), "reset", "-q", "--hard", base], check=True)
    (wt / "feature.py").write_text("VALUE = 'v2'\n")
    subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(wt),
         "commit", "-qm", "v2"], check=True,
    )
    second = workspaces.push(repo, "story1", expected_remote=first)
    assert second != first
    assert _git_out(bare, "rev-parse", "refs/heads/fubala/story1") == second
    assert "VALUE = 'v2'" in _git_out(bare, "show", "refs/heads/fubala/story1:feature.py")


def test_push_refuses_a_foreign_remote_tip(tmp_path):
    """A remote tip Fubala did not write is never force-overwritten."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'v1'\n")
    first = workspaces.push(repo, "story1")
    # someone else commits on top of the remote branch (a hand-resolved merge)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", bare, str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "checkout", "-q", "fubala/story1"], check=True)
    (other / "foreign.py").write_text("X = 1\n")
    subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(other),
         "commit", "-qm", "foreign"], check=True,
    )
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "HEAD"], check=True)
    foreign = _git_out(bare, "rev-parse", "refs/heads/fubala/story1")
    assert foreign != first
    # the local branch moves on without the foreign commit
    (wt / "feature.py").write_text("VALUE = 'v2'\n")
    with pytest.raises(workspaces.ForeignCommitsError) as exc:
        workspaces.push(repo, "story1")
    assert foreign in str(exc.value)
    assert _git_out(bare, "rev-parse", "refs/heads/fubala/story1") == foreign


def test_push_retries_the_remote_tip_read(tmp_path, monkeypatch):
    """ls-remote and fetch run inside the push retry window: one blip must not
    fail the story, and a read that never works fails closed (no push)."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'v1'\n")
    first = workspaces.push(repo, "story1")
    monkeypatch.setattr(workspaces, "PUSH_BACKOFF_BASE", 0.0)
    real = workspaces._git_remote
    failed: list[str] = []

    def flaky(repo_row, cwd, *args, **kw):
        if args[0] in ("ls-remote", "fetch") and args[0] not in failed:
            failed.append(args[0])
            raise workspaces.WorkspaceError("fatal: Could not resolve host: gitea")
        return real(repo_row, cwd, *args, **kw)

    monkeypatch.setattr(workspaces, "_git_remote", flaky)
    (wt / "feature.py").write_text("VALUE = 'v2'\n")
    # expected_remote differs from the tip so the fetch path runs too
    second = workspaces.push(repo, "story1", expected_remote="0" * 40)
    assert failed == ["ls-remote", "fetch"]
    assert second != first
    assert _git_out(bare, "rev-parse", "refs/heads/fubala/story1") == second

    def dead(repo_row, cwd, *args, **kw):
        if args[0] == "ls-remote":
            raise workspaces.WorkspaceError("fatal: Could not resolve host: gitea")
        return real(repo_row, cwd, *args, **kw)

    monkeypatch.setattr(workspaces, "_git_remote", dead)
    (wt / "feature.py").write_text("VALUE = 'v3'\n")
    with pytest.raises(workspaces.WorkspaceError, match="transient"):
        workspaces.push(repo, "story1")
    assert _git_out(bare, "rev-parse", "refs/heads/fubala/story1") == second


# ---- project API -----------------------------------------------------------


def test_project_delivery_validation_and_fields(tmp_path, client):
    repo = init_repo(tmp_path)
    res = client.post(
        "/api/v1/projects",
        json={"name": "p", "root": repo, "delivery": "bogus"},
    )
    assert res.status_code == 422
    assert "delivery must be one of ['merge', 'push']" in res.text

    created = client.post(
        "/api/v1/projects", json={"name": "p", "root": repo, "delivery": "push"}
    ).json()
    assert created["delivery"] == "push"
    for field in ("pr_api_base", "pr_repo", "pr_base_branch", "pr_token_file"):
        assert field in created

    patched = client.patch(
        f"/api/v1/projects/{created['id']}", json={"delivery": "nope"}
    )
    assert patched.status_code == 400
    assert "delivery must be one of ['merge', 'push']" in patched.json()["detail"]

    ok = client.patch(
        f"/api/v1/projects/{created['id']}",
        json={
            "delivery": "merge",
            "pr_api_base": "https://git.example.com",
            "pr_repo": "acme/app",
            "pr_base_branch": "main",
            "pr_token_file": "/tmp/token.txt",
        },
    ).json()
    assert ok["delivery"] == "merge"
    assert ok["pr_repo"] == "acme/app"
    assert ok["pr_base_branch"] == "main"
    assert ok["pr_token_file"] == "/tmp/token.txt"


def test_default_delivery_is_merge(tmp_path, client):
    repo = init_repo(tmp_path)
    project = client.post("/api/v1/projects", json={"name": "p", "root": repo}).json()
    assert project["delivery"] == "merge"


def test_migration_backfills_delivery_for_legacy_rows(tmp_path, monkeypatch):
    """A legacy row (delivery IS NULL in the DB) is stamped to 'merge' on boot.

    The assertion at the DB level is the mutation-sensitive one: the read
    path in routers/projects.py coerces a NULL delivery to 'merge' via
    `project.delivery or ProjectDelivery.MERGE`, so an API-only check would
    pass even with the startup UPDATE in main._migrate removed."""
    db_path = tmp_path / "legacy.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    # first boot creates the schema; put a real project in it via the API
    with TestClient(create_app(gateway=object())) as client:
        created = client.post(
            "/api/v1/projects", json={"name": "legacy", "root": init_repo(tmp_path)}
        ).json()
        assert created["delivery"] == "merge"  # sanity precondition
        pid = created["id"]
    # then simulate the legacy row: wipe delivery back to NULL in the DB
    eng = legacy_schema.engine()
    try:
        with eng.begin() as conn:
            cur = conn.execute(
                text("UPDATE projects SET delivery=NULL WHERE id=:id"), {"id": pid}
            )
            assert cur.rowcount == 1
    finally:
        eng.dispose()
    legacy_schema.forget_migrations()
    # restart: the startup backfill must stamp the NULL row to 'merge'
    with TestClient(create_app(gateway=object())) as client:
        projects = client.get("/api/v1/projects").json()
        # mutation-sensitive: query the raw column, not the coerced read path
        rows = legacy_schema.execute(
            "SELECT delivery FROM projects WHERE id=:id", {"id": pid}
        )
        assert len(rows) == 1
        assert rows[0][0] == "merge"
    assert len(projects) == 1
    assert projects[0]["id"] == pid
    assert projects[0]["delivery"] == "merge"


# ---- approve: push mode ----------------------------------------------------


@pytest.mark.usefixtures("stub_proof")
def test_approve_in_push_mode_pushes_instead_of_merging(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    head_before = _git_out(repo, "rev-parse", "HEAD")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "push.db"))

    gw = ScriptedGW()

    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "self_update_enabled": True,
            },
        )
        project = client.post(
            "/api/v1/projects", json={"name": "p", "root": repo, "delivery": "push"}
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        current = run_to_human_review(client, sid)
        assert current["status"] == "human_review", current.get("error")

        final = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
        assert final["status"] == "done"

        # the branch (with the work) lives on the remote
        sha = _git_out(bare, "rev-parse", "--verify", f"refs/heads/fubala/{sid}")
        assert "VALUE = 'pushed'" in _git_out(bare, "show", f"refs/heads/fubala/{sid}:feature.py")

        # evidence is a NOTE event, never Story.evidence
        detail = client.get(f"/api/v1/stories/{sid}").json()
        assert detail.get("evidence") is None
        notes = note_events(detail)
        delivery_notes = [n for n in notes if n.get("delivery") == "push"]
        assert delivery_notes, notes
        assert delivery_notes[-1].get("pushed_sha") == sha
        assert delivery_notes[-1].get("pr_url") is None
        # the status event says pushed, not merged
        status_events = [
            json.loads(e.get("data") or "{}")
            for e in detail.get("events", [])
            if e.get("kind") == "status"
        ]
        assert status_events[-1].get("pushed") is True
        assert "merged" not in status_events[-1]
        with Session(client.app.state.engine) as db:
            assert db.get(Story, sid).landed_sha

        # root checkout untouched, worktree cleaned up like merge mode
        assert _git_out(repo, "rev-parse", "HEAD") == head_before
        assert not (Path(repo) / "feature.py").exists()
        assert not (Path(repo) / ".fubala-worktrees" / sid).exists()


def _push_only_project(client, repo: str) -> dict:
    """A push-delivery project with no pr_* wiring (push-only landing)."""
    return client.post(
        "/api/v1/projects", json={"name": "p", "root": repo, "delivery": "push"}
    ).json()


@pytest.mark.usefixtures("stub_proof")
def test_approve_lands_the_off_branch_coder_commit(tmp_path, monkeypatch):
    """The incident: the coder committed on ext/... — the push must carry the
    worktree HEAD (the reviewed work), never the stale fubala/<id> tip that
    still points at the fork point."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "offbranch-push.db"))

    gw = ScriptedGW()

    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = _push_only_project(client, repo)
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        current = run_to_human_review(client, sid)
        assert current["status"] == "human_review", current.get("error")

        # the incident shape, replayed at the code gate: the worktree moves
        # onto its own branch and further story work is committed THERE —
        # fubala/<id> stays behind at the commit the old push would have
        # shipped (not the coder's current HEAD)
        wt = Path(repo) / ".fubala-worktrees" / sid
        stale_tip = _git_out(repo, "rev-parse", f"fubala/{sid}")
        (wt / "feature.py").write_text("VALUE = 'off-branch'\n")
        subprocess.run(
            ["git", "-C", str(wt), "checkout", "-q", "-b", "ext/feature"], check=True
        )
        subprocess.run(["git", "-C", str(wt), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(wt),
             "commit", "-qm", "off-branch work"],
            check=True,
        )
        coder_sha = _git_out(str(wt), "rev-parse", "HEAD")
        assert coder_sha != stale_tip
        assert _git_out(repo, "rev-parse", f"fubala/{sid}") == stale_tip

        res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "done"

        # the remote branch carries the coder's commit — never the fork point
        assert _git_out(bare, "rev-parse", "--verify", f"refs/heads/fubala/{sid}") == (
            coder_sha
        )
        assert "off-branch" in _git_out(
            bare, "show", f"refs/heads/fubala/{sid}:feature.py"
        )
        detail = client.get(f"/api/v1/stories/{sid}").json()
        notes = note_events(detail)
        push_notes = [n for n in notes if n.get("delivery") == "push" and n.get("pushed_sha")]
        assert push_notes, notes
        assert push_notes[-1]["pushed_sha"] == coder_sha
        # the adoption (story branch moved onto the worktree HEAD) is noted
        assert any(n.get("adopted_worktree_head") for n in notes), notes


def test_approve_refuses_an_empty_push(tmp_path, monkeypatch):
    """Branch tip == the pinned fork point, no changes: the approve FAILS the
    story instead of pushing a branch that lands nothing."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "empty-push.db"))

    gw = ScriptedGW()

    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = _push_only_project(client, repo)
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        current = run_to_human_review(client, sid)
        assert current["status"] == "human_review", current.get("error")

        # wipe the coder's work: HEAD and the branch tip are the fork point
        wt = Path(repo) / ".fubala-worktrees" / sid
        base = _git_out(repo, "rev-parse", "HEAD")
        subprocess.run(["git", "-C", str(wt), "reset", "-q", "--hard", base], check=True)
        subprocess.run(["git", "-C", str(wt), "clean", "-qfd"], check=True)

        # the coder round already pushed its head; the approve must not move it
        ref = f"refs/heads/fubala/{sid}"
        pushed_by_round = _git_out(bare, "rev-parse", ref)
        res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        assert res.status_code == 409
        assert "no changes" in res.json()["detail"]
        story = client.get(f"/api/v1/stories/{sid}").json()
        assert story["status"] == "human_review"
        assert story["error"] == "land failed: the story branch has no changes"
        assert story["approved_sha"] is None
        # nothing reached the remote, nothing landed, the worktree is kept
        assert _git_out(bare, "rev-parse", ref) == pushed_by_round
        assert wt.exists()


def _use_off_branch_fake(tmp_path, monkeypatch, gw) -> None:
    """The script fake, wrapped: once the fake finishes writing (and before the
    runner commits) the worktree moves onto a foreign branch. The off-branch
    check runs at code review, after the coder process exits, so this is
    deterministic: no sleep, no change to the shared fake."""
    use_script_fake(tmp_path, monkeypatch, gw)
    bindir = Path(shutil.which("claude")).parent
    (bindir / "claude").rename(bindir / "claude-inner")
    wrapper = bindir / "claude"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        "inner = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'claude-inner')\n"
        "code = subprocess.call([inner, *sys.argv[1:]])\n"
        "subprocess.run(['git', 'checkout', '-q', '-b', 'ext/feature'],\n"
        "               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "sys.exit(code)\n"
    )
    wrapper.chmod(0o755)


def test_code_review_flags_a_worktree_off_the_story_branch(tmp_path, monkeypatch):
    """Worktree HEAD on another branch at code review: a
    branch_off_story_branch note exists (with the ref and HEAD sha) and the
    review moves nothing — the flag is advisory, the branch stays as-is."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "offbranch-gate.db"))

    fork = _git_out(repo, "rev-parse", "HEAD")
    gw = ScriptedGW()
    _use_off_branch_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = _push_only_project(client, repo)
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        current = wait_for_status(client, sid, ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})  # spec gate

        current = wait_for_status(client, sid, ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")
        wt = Path(repo) / ".fubala-worktrees" / sid
        detail = client.get(f"/api/v1/stories/{sid}").json()
        notes = note_events(detail)
        flagged = [n for n in notes if n.get("branch_off_story_branch")]
        assert flagged, notes
        assert flagged[-1]["head_branch"] == "ext/feature"
        assert flagged[-1]["head_sha"]
        assert flagged[-1]["head_sha"] != fork  # the coder's commit is on ext/*
        # advisory only: the review moved neither the checkout nor the branch
        assert _git_out(str(wt), "rev-parse", "--abbrev-ref", "HEAD") == "ext/feature"
        assert _git_out(repo, "rev-parse", f"fubala/{sid}") == fork


def test_bundled_prompts_forbid_branch_instructions():
    """The bundled defaults carry the no-branch rules (per-app overrides come
    from settings; these ship with every install)."""
    from app.settings_store import PROMPTS_DIR

    spec_writer = (PROMPTS_DIR / "spec_writer.md").read_text()
    assert "Never instruct the coder to create, checkout, or switch branches" in (
        spec_writer
    )
    coder = (PROMPTS_DIR / "coder.md").read_text()
    assert "Never create, checkout, or switch branches" in coder


class _PRHandler(BaseHTTPRequestHandler):
    """Fake Gitea: PR create on POST, PR state on GET, update on POST …/update.

    State lives on the server instance so a test can flip it between polls:
    `server.pulls[index] = {"merged": bool, "mergeable": bool|None, "state": str}`
    and `server.statuses[sha] = {"status": str, "statuses": [...]}`.
    """

    def _json(self, code: int, payload) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self, body=None):
        self.server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "accept": self.headers.get("Accept"),
                "body": body,
            }
        )

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        body = json.loads(raw) if raw else None
        self._record(body)
        # strip the query string before routing: the update endpoint is
        # called with ?style=merge (recorded above in full, matched here
        # without it — the bug the real Gitea client and the fake shared)
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/merge") and "/pulls/" in path:
            index = int(path.split("/")[-2])
            if self.server.merge_refusals > 0:
                self.server.merge_refusals -= 1
                code, message = self.server.merge_refusal_answer
                self._json(code, {"message": message})
                return
            info = self.server.pulls.get(index)
            if info is not None:
                info["merged"] = True
            self._json(200, {"message": "merged"})
            return
        if path.endswith("/update"):
            index = int(path.split("/")[-2])
            info = self.server.pulls.get(index)
            if self.server.update_up_to_date > 0:
                # Gitea's misused 500 for "the branch already contains its
                # base" — the exact message text the real Gitea answers and
                # the only string pr.py may match on. Consumes itself so a
                # later 500 of a different shape can be layered on top.
                self.server.update_up_to_date -= 1
                self._json(
                    500,
                    {"message": f"HeadBranch of PR {index} is up to date"},
                )
                return
            if self.server.update_server_errors > 0:
                # a plain 500 that is NOT the up-to-date answer: overload
                # noise — the transient path (retry, then "transient network
                # error") must still apply to it
                self.server.update_server_errors -= 1
                self._json(500, {"message": "internal server error"})
                return
            if info is not None and info.get("merged"):
                # real Gitea refuses to update an already-merged branch:
                # retry-land on a merged PR must see this 422, not a 200
                self._json(422, {"message": "pull request was already merged"})
                return
            if self.server.update_flip_merged > 0:
                # the PR merges between the poller's read and this update
                # POST: answer the 422 AND record the merge, so the re-read
                # the recovery does sees a merged PR. Deterministic — no
                # test-side thread racing the poll.
                self.server.update_flip_merged -= 1
                if info is not None:
                    info["merged"] = True
                self._json(422, {"message": "pull request was already merged"})
                return
            if self.server.update_refusals > 0:
                # a branch update Gitea cannot perform (a conflict the base
                # introduced that cannot be auto-merged): 409, the shape the
                # land-race recovery must park at the gate with
                self.server.update_refusals -= 1
                self._json(
                    409, {"message": "merge conflict: cannot update branch"}
                )
                return
            if index in self.server.pull_heads:
                # a real branch update moves the PR's head commit
                if not self.server.update_keeps_head:
                    self.server.pull_heads[index] = (
                        f"{self.server.pull_heads[index]}-updated"
                    )
            self._json(200, {"message": "branch updated"})
            return
        if "/actions/runs/" in path and path.endswith("/rerun"):
            # rerun_workflow_run: POST …/actions/runs/{id}/rerun — 201, like
            # the real Gitea; recorded for the call-count assertions
            run_id = int(path.split("/")[-2])
            self.server.reruns.append(run_id)
            self._json(201, {"message": "re-runned"})
            return
        # 409 "already exists" simulator: a pull request for this head is
        # already open on the remote (incident 6a438b3d) — create_pull must
        # surface PullRequestConflictError, not fail the story
        if self.server.pr_create_conflicts > 0:
            self.server.pr_create_conflicts -= 1
            self._json(409, {"message": "pull request already exists for this head"})
            return
        # transport blip simulator: fail the PR create with a 5xx N times
        # before letting it through (tests the bounded retry)
        if self.server.pr_create_failures > 0:
            self.server.pr_create_failures -= 1
            self._json(503, {"message": "gitea is warming up"})
            return
        created = {
            "number": self.server.pr_numbers.pop(0) if self.server.pr_numbers else 7,
            "merged": False,
            "mergeable": True,
            "state": "open",
        }
        if self.server.pr_html_url is not None:
            created["html_url"] = self.server.pr_html_url
        self._json(201, created)

    def do_PATCH(self):
        # close_pull: PATCH …/pulls/{index} {"state": "closed"}. A merged
        # PR cannot be closed — Gitea 409s (supersede must catch that).
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        body = json.loads(raw) if raw else None
        self._record(body)
        path = self.path.rstrip("/")
        index = int(path.split("/")[-1])
        info = self.server.pulls.get(index)
        if info is None:
            self._json(404, {"message": "pull request not found"})
            return
        if info.get("merged"):
            self._json(409, {"message": "pull request was already merged"})
            return
        if isinstance(body, dict) and body.get("state") == "closed":
            info["state"] = "closed"
        self._json(200, {"number": index, **info})

    def do_GET(self):
        self._record(None)
        path = self.path.split("?")[0].rstrip("/")
        if "/commits/" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            # the per-context list endpoint (all_statuses): the full list,
            # because the combined view hides a marker only a superseded
            # context carries
            if path.endswith("/statuses"):
                found = self.server.statuses.get(sha)
                self._json(
                    200, list((found or {}).get("statuses") or [])
                )
                return
            found = self.server.statuses.get(sha)
            if found is None:
                self._json(200, {})
                return
            self._json(200, found)
            return
        if "/compare/" in path:
            # {base}...{head} — the reconcile sweep asks "is head contained?"
            # and the land-race recovery asks for the merge base
            ahead = self.server.compare_ahead
            if ahead is None:
                self._json(404, {"message": "compare not found"})
                return
            commits = [{"sha": f"c{i}"} for i in range(ahead)]
            payload = {"total_commits": ahead, "commits": commits}
            if self.server.merge_base is not None:
                payload["merge_base"] = self.server.merge_base
            self._json(200, payload)
            return
        if "/branches/" in path:
            head = self.server.branches.get(path.split("/branches/")[1])
            if head is None:
                self._json(404, {"message": "branch not found"})
                return
            self._json(200, {"name": "b", "commit": {"id": head}})
            return
        if "/actions/runs" in path:
            # find_latest_workflow_run: the repo's Actions runs, Gitea's
            # list shape. Served from `runs[head_sha] = [id, …]` so a test
            # can flip CI between calls without racing a thread.
            listing = []
            for sha, ids in self.server.runs.items():
                for run_id in ids:
                    listing.append({"id": run_id, "head_sha": sha})
            self._json(
                200,
                {"total_count": len(listing), "workflow_runs": listing},
            )
            return
        if path.endswith("/pulls"):
            # find_open_pull: the open PRs as a list, each with its head ref
            # (matched without the ?state=open&limit=… query)
            listing = [
                {
                    "number": idx,
                    "html_url": f"http://gitea.local/acme/app/pulls/{idx}",
                    "head": {"ref": f"fubala/{sid}"},
                }
                for sid, idx in self.server.open_pull_heads.items()
            ]
            self._json(200, listing)
            return
        if path.endswith("/files"):
            # the PR's changed files: the green-unmerged recovery asks
            # "is this a CI PR?" exactly like the land job does
            index = int(path[: -len("/files")].split("/")[-1])
            names = self.server.pull_files.get(index) or []
            self._json(200, [{"filename": n} for n in names])
            return
        index = int(path.split("/")[-1])
        info = self.server.pulls.get(index)
        if info is None:
            self._json(404, {"message": "pull request not found"})
            return
        # head.sha: the PR's current head commit — None unless the test
        # seeded pull_heads[index]. get_pull surfaces it so the poller can
        # judge CI on the CURRENT head, not a stale pushed_sha.
        self._json(
            200,
            {
                "number": index,
                **info,
                "head": {"ref": "b", "sha": self.server.pull_heads.get(index)},
                "base": {"ref": self.server.base_refs.get(index, "main")},
                "merge_base": self.server.pr_merge_base,
            },
        )
    def log_message(self, *args):
        pass  # keep pytest output clean


def _fake_gitea(
    pulls=None,
    statuses=None,
    pr_create_failures=0,
    compare_ahead=None,
    branches=None,
    pr_create_conflicts=0,
    open_pull_heads=None,
    pull_heads=None,
    merge_base=None,
    pr_merge_base=None,
    update_keeps_head=False,
    base_refs=None,
    update_refusals=0,
    update_up_to_date=0,
    update_server_errors=0,
    update_flip_merged=0,
    merge_refusals=0,
    merge_refusal_answer=(409, "merge refused: not mergeable"),
    pr_numbers=None,
    pull_files=None,
    runs=None,
    pr_html_url="http://gitea.local/acme/app/pulls/7",
):
    """Fake Gitea with PR create/read, update, compare and branch endpoints.

    pr_html_url = str|None   # html_url of a created PR; None leaves the
                             # field out of the response
    Knobs a test can flip while the server runs:
      pulls[index] = {"merged": …, "mergeable": …, "state": …,
                      "merge_commit_sha": …}
      statuses[sha] = {"status": …, "statuses": [...]}
      pr_create_failures = N   # first N POSTs of the PR create 503
      pr_create_conflicts = N  # first N POSTs of the PR create 409
                               # ("already exists" — the incident shape)
      compare_ahead = int|None # compare {base}...{head}: commits ahead of
                                # base; None => 404 (deleted/unknown)
      branches[name] = sha     # GET /branches/{name}; missing => 404
      open_pull_heads[story_id] = index
                               # GET /pulls?state=open: an open PR whose head
                               # is fubala/<story_id> with the given number
      pull_heads[index] = sha  # GET /pulls/{index}: the PR's head commit,
                               # served as head: {ref, sha}. A POST …/update
                               # moves it (<sha>-updated), like a real branch
                               # update would. An unseeded index serves
                               # head.sha None — the poller then falls back
                               # to pushed_sha (legacy fakes keep passing).
      merge_base = sha|None    # compare {base}...{head}: the merge_base
                               # field; None => absent from the payload (the
                               # land-race check then reads "not behind")
      pr_merge_base = sha|None # GET /pulls/{index}: the PR payload's
                               # merge_base (what real Gitea serves); None
                               # => null, the compare field is the fallback
      update_keeps_head = bool # a POST …/update leaves the PR head as is
      base_refs[index] = ref   # GET /pulls/{index}: base.ref; an unseeded
                               # index serves "main"
      update_refusals = N      # first N POSTs of …/update 409 "cannot
                               # update branch" (a conflict the base
                               # introduced); 0 lets them through
      merge_refusals = N       # first N POSTs of …/merge answer 409
      merge_refusal_answer = (code, message)
                               # what a refused …/merge answers instead
      pr_numbers = [n, …]      # numbers of the next created PRs, in order;
                               # empty => 7
      update_up_to_date = N    # first N POSTs of …/update answer 500
                               # {"message": "HeadBranch of PR <index> is up
                               # to date"} — Gitea's misused 500 for "the
                               # branch already contains its base"; 0 lets
                               # them through
      update_server_errors = N # first N POSTs of …/update answer a plain
                               # 500 {"message": "internal server error"}
                               # (overload noise; NOT the up-to-date text)
      runs[sha] = [id, …]      # GET /actions/runs: Actions runs as
                               # {"id", "head_sha": sha}; POST …/runs/{id}/
                               # rerun records into server.reruns (201)
      update_flip_merged = N   # first N POSTs of …/update answer 422 AND
                               # flip the PR to merged right then — the PR
                               # merged between the poller's read and the
                               # POST (deterministic; no thread race)
      pull_files[index] = ["path", …]
                               # GET /pulls/{index}/files: the PR's changed
                               # file names; an unseeded index serves []
                               # (not proven to be a CI PR)
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PRHandler)
    server.requests = []
    server.pulls = pulls or {}
    server.statuses = statuses or {}
    server.pr_create_failures = pr_create_failures
    server.pr_create_conflicts = pr_create_conflicts
    server.compare_ahead = compare_ahead
    server.branches = branches or {}
    server.open_pull_heads = dict(open_pull_heads or {})
    server.pull_heads = dict(pull_heads or {})
    server.merge_base = merge_base
    server.pr_merge_base = pr_merge_base
    server.update_keeps_head = update_keeps_head
    server.base_refs = dict(base_refs or {})
    server.update_refusals = update_refusals
    server.update_flip_merged = update_flip_merged
    server.merge_refusals = merge_refusals
    server.merge_refusal_answer = merge_refusal_answer
    server.pr_numbers = list(pr_numbers or [])
    server.update_server_errors = update_server_errors
    server.pull_files = dict(pull_files or {})
    server.update_up_to_date = update_up_to_date
    server.runs = dict(runs or {})
    server.reruns = []
    server.pr_html_url = pr_html_url
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_approve_in_push_mode_opens_pr_and_never_leaks_the_token(
    tmp_path, monkeypatch
):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    secret = "super-secret-token-do-not-log"
    token_file.write_text(secret + "\n")

    server = _fake_gitea()
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pr.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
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
            current = run_to_human_review(client, sid)
            assert current["status"] == "human_review", current.get("error")

            final = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
            # a PR is open: landing, not done — done only follows a merge
            assert final["status"] == "landing", final
            assert final["pr_url"] == "http://gitea.local/acme/app/pulls/7"
            assert final["pr_index"] == 7

            # exactly one PR call, to the Gitea pulls endpoint, token-authed
            posts = [r for r in server.requests if r["method"] == "POST"]
            assert len(posts) == 1, server.requests
            req = posts[0]
            assert req["path"] == "/api/v1/repos/acme/app/pulls"
            assert req["auth"] == f"token {secret}"
            assert req["body"]["head"] == f"fubala/{sid}"
            assert req["body"]["base"] == "main"
            # title is the story title (falling back to the story id)
            assert req["body"]["title"] == "feature"
            assert sid in req["body"]["body"]

            detail = client.get(f"/api/v1/stories/{sid}").json()
            notes = [n for n in note_events(detail) if n.get("delivery") == "push"]
            assert notes[-1].get("pr_url") == "http://gitea.local/acme/app/pulls/7"
            # token hygiene: the secret never reaches the API surface
            assert secret not in json.dumps(detail)
            assert secret not in json.dumps(final)
    finally:
        server.shutdown()
        server.server_close()


def test_approve_in_push_mode_missing_token_file_parks_the_story(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    missing = tmp_path / "nope" / "token.txt"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "fail.db"))

    gw = ScriptedGW()

    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = client.post(
            "/api/v1/projects",
            json={
                "name": "p",
                "root": repo,
                "delivery": "push",
                "pr_api_base": "http://127.0.0.1:1",
                "pr_repo": "acme/app",
                "pr_base_branch": "main",
                "pr_token_file": str(missing),
            },
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        current = run_to_human_review(client, sid)
        assert current["status"] == "human_review", current.get("error")

        res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        assert res.status_code == 409
        detail = res.json()["detail"]
        assert detail.startswith("push failed:")
        # path-level error only: the missing path is named, nothing else leaks
        assert str(missing) in detail

        after = client.get(f"/api/v1/stories/{sid}").json()
        assert after["status"] == "human_review"
        assert str(missing) in (after["error"] or "")
        # the worktree survives: it is the only copy of the work
        assert (Path(repo) / ".fubala-worktrees" / sid).exists()
        notes = [n for n in note_events(after) if n.get("delivery") == "push"]
        assert notes and notes[-1].get("error")
        # the token is read before the push, so nothing has pushed yet
        assert not notes[-1].get("pushed_sha")


def test_approve_in_push_mode_broken_remote_parks_the_story(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    # remote points nowhere: the push itself fails
    subprocess.run(
        ["git", "-C", repo, "remote", "add", "origin", str(tmp_path / "missing.git")],
        check=True,
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gitfail.db"))

    gw = ScriptedGW()

    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = client.post(
            "/api/v1/projects", json={"name": "p", "root": repo, "delivery": "push"}
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        current = run_to_human_review(client, sid)
        assert current["status"] == "human_review", current.get("error")

        res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        assert res.status_code == 409
        assert "push failed:" in res.json()["detail"]
        after = client.get(f"/api/v1/stories/{sid}").json()
        assert after["status"] == "human_review"
        assert after["error"]
        assert (Path(repo) / ".fubala-worktrees" / sid).exists()


# ---- landing poller --------------------------------------------------------


def _push_project(client, repo: str, server, token_file) -> str:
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
    return project["id"]


@pytest.fixture(autouse=True)
def _fast_land_poll(monkeypatch):
    """The poller's Gitea spacing would starve these tests: sweep freely."""
    from app import runner as runner_module

    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)


@pytest.mark.usefixtures("stub_proof")
def test_landed_pr_reaches_done_via_the_poller(tmp_path, monkeypatch):
    """Approve in push+PR mode => landing; merged => done (error cleared)."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(pulls={7: {"merged": True, "mergeable": True, "state": "open"}})
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "land.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)

            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing", approved
            assert approved["pr_index"] == 7
            assert approved["pr_url"] == "http://gitea.local/acme/app/pulls/7"

            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_reapprove_after_land_failure_and_rerun_reuses_the_open_pr(
    tmp_path, monkeypatch
):
    """Incident 6a438b3d, end to end: land fails (merge conflict) -> reject ->
    coder rerun -> approve again. The PR from round one is still open, so the
    second approve must reuse it: exactly one POST /pulls in total, pr_index/
    pr_url unchanged, story back in `landing` (then done on merge) — never a
    409-spawned `failed`."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "incident.db"))
    monkeypatch.setattr("app.runner.MAX_CONFLICT_ROUNDS", 0)  # pin the gate bounce
    try:
        gw = ScriptedGW(rework_content="VALUE = 'reworked'\n")
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)

            # round one: approve -> landing -> the poller bounces it back to
            # the gate with the conflict
            first = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert first.status_code == 200, first.text
            assert first.json()["status"] == "landing"
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"
            assert gate["pr_index"] == 7
            original_pr_url = gate["pr_url"]

            # the human rejects with feedback; the coder rerun resumes the
            # pushed branch (the worktree was discarded after the push) and
            # adds a change on top, so it passes the no-op check — this is
            # the path that used to bypass the re-land shortcut
            rejected = client.post(
                f"/api/v1/stories/{sid}/reject",
                json={"by": "t", "reason": "fix the conflict"},
            )
            assert rejected.status_code == 200, rejected.text
            rerun = wait_for_status(client, sid, ("human_review",))
            assert rerun["status"] == "human_review", rerun.get("error")
            assert (Path(repo) / ".fubala-worktrees" / sid).exists()

            # round two: the PR is still open (state open, not merged) —
            # approve must re-enter landing on THAT pull request
            second = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert second.status_code == 200, second.text
            body = second.json()
            assert body["status"] == "landing", body
            assert body["error"] is None
            assert body["pr_index"] == 7
            assert body["pr_url"] == original_pr_url

            # exactly one PR create across both approvals
            creates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].endswith("/pulls")
            ]
            assert len(creates) == 1, server.requests

            # and the reused watch still carries the story to done on merge
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
            assert done["pr_url"] == original_pr_url

            # the reuse is visible in the event trail
            detail = client.get(f"/api/v1/stories/{sid}").json()
            notes = [n for n in note_events(detail) if n.get("delivery") == "push"]
            reuse_notes = [n for n in notes if n.get("reused_pr")]
            assert reuse_notes, notes
            assert reuse_notes[-1].get("pr_index") == 7
    finally:
        server.shutdown()
        server.server_close()


def _land_failed_story(client, repo, sid):
    """Approve a story whose PR is unmergeable: the land fails back to the
    gate. Returns the gate row (pushed_sha kept on failure)."""
    first = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    assert first.status_code == 200, first.text
    gate = wait_for_status(client, sid, ("human_review",))
    assert gate["error"].startswith("land failed:"), gate
    assert gate["pushed_sha"]
    assert not (Path(repo) / ".fubala-worktrees" / sid).exists()
    return gate


def _advance_origin_main(repo, path="other.py", content="OTHER = 1\n") -> str:
    """One new commit on main, pushed: the target moves past the story."""
    (Path(repo) / path).write_text(content)
    _git_out(repo, "add", "-A")
    _git_out(
        repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "advance main"
    )
    _git_out(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    return _git_out(repo, "rev-parse", "HEAD")


def _is_ancestor(repo, old: str, new: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", old, new]
        ).returncode
        == 0
    )


@pytest.mark.parametrize("how", ["reject", "retry"])
@pytest.mark.usefixtures("stub_proof")
def test_rework_after_land_failure_resumes_on_pushed_branch(tmp_path, monkeypatch, how):
    """Land failed (the push discarded the worktree), then a code-gate reject
    or a retry to executing: the coder starts on the pushed story branch with
    the advanced target merged in and base_ref re-pinned to it, never on a
    fresh branch off main. The later approve pushes by fast-forward."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / f"resume-{how}.db"))
    monkeypatch.setattr("app.runner.MAX_CONFLICT_ROUNDS", 0)  # pin the gate bounce
    try:
        gw = ScriptedGW(rework_content="VALUE = 'reworked'\n")
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()["id"]
            run_to_human_review(client, sid)
            gate = _land_failed_story(client, repo, sid)
            pushed_sha = gate["pushed_sha"]
            tip = _advance_origin_main(repo)

            if how == "reject":
                res = client.post(
                    f"/api/v1/stories/{sid}/reject",
                    json={"by": "t", "reason": "small fixes on top"},
                )
            else:
                from app.db import session_scope
                from app.models import Story, StoryStatus

                with session_scope(client.app.state.engine) as db:
                    row = db.get(Story, sid)
                    row.status = StoryStatus.FAILED
                    db.add(row)
                res = client.post(
                    f"/api/v1/stories/{sid}/retry",
                    json={"by": "t", "stage": "executing", "reason": "retry"},
                )
            assert res.status_code == 200, res.text
            rerun = wait_for_status(client, sid, ("human_review",))
            assert rerun["error"] is None, rerun

            wt = str(Path(repo) / ".fubala-worktrees" / sid)
            assert _is_ancestor(wt, pushed_sha, "HEAD")
            assert _is_ancestor(wt, tip, "HEAD")
            assert rerun["base_ref"] == tip
            assert (Path(wt) / "feature.py").read_text() == "VALUE = 'reworked'\n"
            resume = [
                n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                if n.get("resume_pushed")
            ]
            assert resume and resume[-1] == {"resume_pushed": pushed_sha, "merged_base": tip}
            (take_in,) = [
                n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                if n.get("phase") == "resume-take-in"
            ]
            assert take_in["head_from"] == pushed_sha != take_in["head_to"]
            assert take_in["base_ref_to"] == tip
            # the resume itself pushed nothing
            assert _git_out(bare, "rev-parse", f"refs/heads/fubala/{sid}") == pushed_sha

            # the coder's push is a fast-forward of the pushed branch: no
            # ForeignCommitsError, the same PR is reused
            second = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert second.status_code == 200, second.text
            assert second.json()["status"] == "landing", second.json()
            assert second.json()["error"] is None
            new_remote = _git_out(bare, "rev-parse", f"refs/heads/fubala/{sid}")
            assert new_remote != pushed_sha
            assert _is_ancestor(bare, pushed_sha, new_remote)
            assert _is_ancestor(bare, tip, new_remote)
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


def test_rework_after_land_failure_notes_a_resume_merge_conflict(tmp_path, monkeypatch):
    """Main touched the story's own file: the resume merge conflicts, is
    aborted and the coder starts on the pushed head, the note says so."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "resume-conflict.db"))
    monkeypatch.setattr("app.runner.MAX_CONFLICT_ROUNDS", 0)
    try:
        gw = ScriptedGW(rework_content="VALUE = 'reworked'\n")
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()["id"]
            run_to_human_review(client, sid)
            pushed_sha = _land_failed_story(client, repo, sid)["pushed_sha"]
            tip = _advance_origin_main(repo, "feature.py", "VALUE = 'main'\n")

            res = client.post(
                f"/api/v1/stories/{sid}/reject",
                json={"by": "t", "reason": "small fixes on top"},
            )
            assert res.status_code == 200, res.text
            wait_for_status(client, sid, ("human_review", "failed", "blocked"))

            detail = client.get(f"/api/v1/stories/{sid}").json()
            resume = [n for n in note_events(detail) if n.get("resume_pushed")]
            assert resume == [{"resume_pushed": pushed_sha, "merged_base": "conflict"}]
            wt = str(Path(repo) / ".fubala-worktrees" / sid)
            # aborted: the pushed commit is kept, main's commit never merged
            assert _is_ancestor(wt, pushed_sha, "HEAD")
            assert detail["base_ref"] != tip
            assert _git_out(bare, "rev-parse", f"refs/heads/fubala/{sid}") == pushed_sha
    finally:
        server.shutdown()
        server.server_close()


def _pushed_story_branch(tmp_path):
    """A repo whose story branch was pushed and then discarded: (repo, bare,
    pushed_sha), the state a failed land leaves behind."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'pushed'\n")
    pushed = str(workspaces.push(repo, "story1"))
    workspaces.discard(repo, "story1")
    return repo, bare, pushed


def test_resume_pushed_worktree_states(tmp_path):
    repo, _bare, pushed = _pushed_story_branch(tmp_path)
    # nothing pushed: nothing to resume
    assert workspaces.resume_pushed_worktree(repo, "story1", "", None) == (False, None, "")
    # target not moved: the pushed head already contains it
    assert workspaces.resume_pushed_worktree(repo, "story1", pushed, None) == (
        True,
        None,
        "up_to_date",
    )
    wt = workspaces.worktree_path(repo, "story1")
    assert _git_out(str(wt), "rev-parse", "HEAD") == pushed
    # the worktree exists now: a second call leaves it alone
    assert workspaces.resume_pushed_worktree(repo, "story1", pushed, None) == (False, None, "")
    workspaces.discard(repo, "story1")
    tip = _advance_origin_main(repo)
    resumed, merged, status = workspaces.resume_pushed_worktree(repo, "story1", pushed, None)
    assert (resumed, merged, status) == (True, tip, "merged")
    assert _is_ancestor(str(wt), pushed, "HEAD") and _is_ancestor(str(wt), tip, "HEAD")
    assert len(_git_out(str(wt), "rev-list", "--parents", "-n1", "HEAD").split()) == 3


def test_resume_pushed_worktree_falls_back_to_the_local_pushed_commit(tmp_path):
    repo, bare, pushed = _pushed_story_branch(tmp_path)
    _git_out(bare, "update-ref", "-d", "refs/heads/fubala/story1")
    assert workspaces.resume_pushed_worktree(repo, "story1", pushed, None)[0] is True
    wt = workspaces.worktree_path(repo, "story1")
    assert _git_out(str(wt), "rev-parse", "HEAD") == pushed
    # the commit is gone as well: an error, never a fresh worktree off main
    workspaces.discard(repo, "story1")
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.resume_pushed_worktree(repo, "story1", "0" * 40, None)
    assert not wt.exists()


def test_resume_pushed_worktree_conflict_aborts_the_merge(tmp_path):
    repo, _bare, pushed = _pushed_story_branch(tmp_path)
    _advance_origin_main(repo, "feature.py", "VALUE = 'main'\n")
    assert workspaces.resume_pushed_worktree(repo, "story1", pushed, None) == (
        True,
        None,
        "conflict",
    )
    wt = str(workspaces.worktree_path(repo, "story1"))
    assert _git_out(wt, "rev-parse", "HEAD") == pushed
    assert _git_out(wt, "status", "--porcelain") == ""


def test_resume_pushed_worktree_head_guard_never_fails_open(tmp_path):
    """A poisoned remote branch fails every round: the first failure removes
    the worktree it created, so round two cannot reuse it unguarded."""
    repo, bare, pushed = _pushed_story_branch(tmp_path)
    other = tmp_path / "poison"
    subprocess.run(["git", "clone", "-q", bare, str(other)], check=True)
    _git_out(str(other), "checkout", "-q", "-B", "poison", "origin/main")
    (other / "poison.py").write_text("X = 1\n")
    _git_out(str(other), "add", "-A")
    _git_out(str(other), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "poison")
    _git_out(str(other), "push", "-q", "-f", "origin", "HEAD:refs/heads/fubala/story1")
    wt = workspaces.worktree_path(repo, "story1")
    for _round in range(2):
        with pytest.raises(workspaces.HeadGuardError):
            workspaces.resume_pushed_worktree(repo, "story1", pushed, None)
        assert not wt.exists()


def _reset_worktree_to_main(repo: str, story_id: str) -> Path:
    """The state an old reject left behind: the story's worktree and branch
    sit on main, without the pushed commit."""
    wt = Path(repo) / ".fubala-worktrees" / story_id
    _git_out(repo, "worktree", "prune")
    _git_out(repo, "worktree", "add", "-q", "-B", f"fubala/{story_id}", str(wt), "main")
    return wt


def test_realign_pushed_worktree_states(tmp_path):
    repo, bare, pushed = _pushed_story_branch(tmp_path)
    # no worktree: nothing to realign
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None) == (
        False,
        None,
        "",
        "",
    )
    wt = _reset_worktree_to_main(repo, "story1")
    main_sha = _git_out(repo, "rev-parse", "main")
    # no pushed sha: nothing to realign
    assert workspaces.realign_pushed_worktree(repo, "story1", "", None)[0] is False
    assert _git_out(str(wt), "rev-parse", "HEAD") == main_sha
    # the remote branch is gone: an error naming the sha, the worktree is kept
    _git_out(bare, "update-ref", "-d", "refs/heads/fubala/story1")
    with pytest.raises(workspaces.WorkspaceError, match=pushed):
        workspaces.realign_pushed_worktree(repo, "story1", pushed, None)
    assert _git_out(str(wt), "rev-parse", "HEAD") == main_sha
    # the remote branch is back: realigned, main already contained
    _git_out(bare, "update-ref", "refs/heads/fubala/story1", pushed)
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None) == (
        True,
        main_sha,
        "up_to_date",
        main_sha,
    )
    assert _git_out(str(wt), "rev-parse", "HEAD") == pushed
    assert _git_out(repo, "rev-parse", "fubala/story1") == pushed
    # HEAD contains the pushed sha now: a no-op
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None) == (
        False,
        None,
        "",
        "",
    )


def _stale_worktree(tmp_path):
    """(repo, pushed_sha, wt): a pushed story whose worktree sits on main."""
    repo, _bare, pushed = _pushed_story_branch(tmp_path)
    return repo, pushed, _reset_worktree_to_main(repo, "story1")


def _wip_refs(repo: str) -> list[str]:
    return _git_out(
        repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/fubala-wip/"
    ).split()


def _commit_in(wt: Path, path: str) -> str:
    (wt / path).write_text("LOCAL = 1\n")
    _git_out(str(wt), "add", "-A")
    _git_out(str(wt), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "local")
    return _git_out(str(wt), "rev-parse", "HEAD")


def test_realign_pushed_worktree_saves_a_local_commit(tmp_path):
    repo, pushed, wt = _stale_worktree(tmp_path)
    local = _commit_in(wt, "local.py")
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None)[0] is True
    assert _wip_refs(repo) == [f"fubala-wip/story1-{local[:12]}"]
    assert _git_out(repo, "rev-parse", _wip_refs(repo)[0]) == local
    assert _is_ancestor(str(wt), pushed, "HEAD")


def test_realign_pushed_worktree_saves_unsaved_files(tmp_path):
    repo, pushed, wt = _stale_worktree(tmp_path)
    (wt / "new.py").write_text("NEW = 1\n")
    (wt / "README.md").write_text("# edited\n")
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None)[0] is True
    [wip] = _wip_refs(repo)
    assert _git_out(repo, "show", f"{wip}:new.py") == "NEW = 1"
    assert _git_out(repo, "show", f"{wip}:README.md") == "# edited"


def test_realign_pushed_worktree_clean_at_target_tip_saves_nothing(tmp_path):
    repo, _bare, pushed = _pushed_story_branch(tmp_path)
    _advance_origin_main(repo)
    _reset_worktree_to_main(repo, "story1")
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None)[0] is True
    assert _wip_refs(repo) == []


def test_realign_pushed_worktree_saves_the_branch_of_a_detached_head(tmp_path):
    repo, pushed, wt = _stale_worktree(tmp_path)
    local = _commit_in(wt, "local.py")
    _git_out(str(wt), "checkout", "-q", "--detach", "main")
    assert workspaces.realign_pushed_worktree(repo, "story1", pushed, None)[0] is True
    [wip] = _wip_refs(repo)
    assert _git_out(repo, "rev-parse", wip) == local


def test_realign_pushed_worktree_failed_save_changes_nothing(tmp_path):
    repo, pushed, wt = _stale_worktree(tmp_path)
    local = _commit_in(wt, "local.py")
    (wt / "new.py").write_text("NEW = 1\n")
    (wt / "README.md").write_text("# edited\n")
    status = _git_out(str(wt), "status", "--porcelain")
    # a branch named fubala-wip: git cannot create fubala-wip/...
    _git_out(repo, "branch", "fubala-wip", "main")
    with pytest.raises(workspaces.WorkspaceError):
        workspaces.realign_pushed_worktree(repo, "story1", pushed, None)
    assert _git_out(str(wt), "rev-parse", "HEAD") == local
    assert _git_out(repo, "rev-parse", "fubala/story1") == local
    assert _git_out(str(wt), "status", "--porcelain") == status
    assert (wt / "local.py").read_text() == "LOCAL = 1\n"
    assert (wt / "new.py").read_text() == "NEW = 1\n"
    assert (wt / "README.md").read_text() == "# edited\n"


def _gate_with_stale_worktree(client, repo, server, token_file):
    pid = _push_project(client, repo, server, token_file)
    sid = client.post(
        "/api/v1/stories",
        json={"title": "feature", "execution": "headless", "project_id": pid},
    ).json()["id"]
    run_to_human_review(client, sid)
    gate = _land_failed_story(client, repo, sid)
    return sid, gate["pushed_sha"], _reset_worktree_to_main(repo, sid)


def _stale_client_env(tmp_path, monkeypatch, name):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / f"{name}.db"))
    monkeypatch.setattr("app.runner.MAX_CONFLICT_ROUNDS", 0)
    gw = ScriptedGW(rework_content="VALUE = 'reworked'\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    return repo, bare, token_file, server, gw, log


def _client_settings(client, repo):
    client.patch(
        "/api/v1/settings",
        json={
            "story_poll_interval": 0.05,
            "project_root": repo,
            "write_tools_enabled": True,
            "default_model": "echo/dev",
        },
    )


def _retry_at_executing(client, sid):
    from app.db import session_scope
    from app.models import Story, StoryStatus

    with session_scope(client.app.state.engine) as db:
        row = db.get(Story, sid)
        row.status = StoryStatus.FAILED
        db.add(row)
    return client.post(
        f"/api/v1/stories/{sid}/retry",
        json={"by": "t", "stage": "executing", "reason": "retry"},
    )


def test_retry_at_executing_realigns_a_worktree_reset_to_main(tmp_path, monkeypatch):
    """An old reject reset the worktree to main; a plain retry at executing
    realigns it to the pushed branch before the coder starts."""
    repo, bare, token_file, server, gw, log = _stale_client_env(
        tmp_path, monkeypatch, "realign-retry"
    )
    try:
        with TestClient(create_app(gateway=gw)) as client:
            _client_settings(client, repo)
            sid, pushed, wt = _gate_with_stale_worktree(client, repo, server, token_file)
            tip = _advance_origin_main(repo)
            old_head = _git_out(str(wt), "rev-parse", "HEAD")
            coder_calls = len(cli_calls(log))
            assert not _is_ancestor(str(wt), pushed, "HEAD")

            res = _retry_at_executing(client, sid)
            assert res.status_code == 200, res.text
            rerun = wait_for_status(client, sid, ("human_review", "failed"))
            assert rerun["status"] == "human_review" and rerun["error"] is None, rerun

            assert _is_ancestor(str(wt), pushed, "HEAD")
            assert _is_ancestor(str(wt), tip, "HEAD")
            assert rerun["base_ref"] == tip
            assert (wt / "feature.py").read_text() == "VALUE = 'reworked'\n"
            resume = [
                n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                if n.get("resume_pushed")
            ]
            assert resume[-1] == {
                "resume_pushed": pushed,
                "merged_base": tip,
                "realigned_from": old_head,
            }
            (take_in,) = [
                n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                if n.get("phase") == "realign-take-in"
            ]
            assert take_in["head_from"] == pushed != take_in["head_to"]
            assert take_in["base_ref_to"] == tip
            assert len(cli_calls(log)) > coder_calls
            assert _git_out(bare, "rev-parse", f"refs/heads/fubala/{sid}") == pushed
    finally:
        server.shutdown()
        server.server_close()


def test_retry_at_executing_fails_without_a_coder_run_when_the_branch_is_gone(
    tmp_path, monkeypatch
):
    repo, bare, token_file, server, gw, log = _stale_client_env(
        tmp_path, monkeypatch, "realign-gone"
    )
    try:
        with TestClient(create_app(gateway=gw)) as client:
            _client_settings(client, repo)
            sid, pushed, wt = _gate_with_stale_worktree(client, repo, server, token_file)
            _git_out(bare, "update-ref", "-d", f"refs/heads/fubala/{sid}")
            subprocess.run(
                ["git", "-C", repo, "update-ref", "-d", f"refs/remotes/origin/fubala/{sid}"]
            )
            coder_calls = len(cli_calls(log))

            res = _retry_at_executing(client, sid)
            assert res.status_code == 200, res.text
            failed = wait_for_status(client, sid, ("failed", "human_review"))
            # the story holds unmerged work: parked, never failed
            assert failed["status"] == "human_review", failed
            assert failed["error"].startswith("failed with unmerged work: ")
            assert pushed in failed["error"]
            assert len(cli_calls(log)) == coder_calls
            assert not _is_ancestor(str(wt), pushed, "HEAD")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("how", ["reset_to_main", "branch_head_raises"])
def test_code_reject_records_the_pushed_sha_as_head(tmp_path, monkeypatch, how):
    repo, _bare, token_file, server, gw, _log = _stale_client_env(
        tmp_path, monkeypatch, f"reject-head-{how}"
    )
    try:
        with TestClient(create_app(gateway=gw)) as client:
            _client_settings(client, repo)
            sid, pushed, _wt = _gate_with_stale_worktree(client, repo, server, token_file)

            def _raise(*_a, **_k):
                raise workspaces.WorkspaceError("boom")

            with monkeypatch.context() as m:
                if how == "branch_head_raises":
                    m.setattr("app.workspaces.branch_head", _raise)
                res = client.post(
                    f"/api/v1/stories/{sid}/reject",
                    json={"by": "t", "reason": "small fixes on top"},
                )
            assert res.status_code == 200, res.text
            rejects = [
                n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                if n.get("code_reject")
            ]
            assert rejects and rejects[-1]["head"] == pushed
    finally:
        server.shutdown()
        server.server_close()


def test_code_reject_rechecks_the_status_after_the_git_reads(tmp_path, monkeypatch):
    from app.db import session_scope
    from app.models import Story, StoryStatus

    repo, _bare, token_file, server, gw, _log = _stale_client_env(
        tmp_path, monkeypatch, "reject-recheck"
    )
    try:
        with TestClient(create_app(gateway=gw)) as client:
            _client_settings(client, repo)
            sid, pushed, _wt = _gate_with_stale_worktree(client, repo, server, token_file)

            def _move_to_backlog(*_a, **_k):
                with session_scope(client.app.state.engine) as db:
                    row = db.get(Story, sid)
                    row.status = StoryStatus.BACKLOG
                    db.add(row)
                return pushed

            with monkeypatch.context() as m:
                m.setattr("app.workspaces.branch_head", _move_to_backlog)
                res = client.post(
                    f"/api/v1/stories/{sid}/reject",
                    json={"by": "t", "reason": "too late"},
                )
            assert res.status_code == 409, res.text
            assert res.json()["detail"] == (
                "only stories in human review can be rejected (story is backlog)"
            )
            story = client.get(f"/api/v1/stories/{sid}").json()
            assert story["status"] == "backlog"
            assert not [
                n for n in note_events(story)
                if n.get("code_reject") or n.get("reason") == "too late"
            ]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_create_pull_409_adopts_the_existing_open_pr(tmp_path, monkeypatch):
    """Second shape of the incident: the recorded PR (7) was closed by a
    human, so the re-approval falls through to create_pull — which 409s
    "already exists" because PR 8 (same head) is open. The conflict must
    resolve to PR 8 and land the story, never fail it."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "conflict.db"))
    monkeypatch.setattr("app.runner.MAX_CONFLICT_ROUNDS", 0)  # pin the gate bounce
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)

            # round one: PR 7 opens, the conflict bounces the story back
            first = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert first.status_code == 200, first.text
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["pr_index"] == 7

            # reject -> coder rerun recreates the worktree, so the next
            # approve takes the full push+PR path (not the re-land shortcut)
            rejected = client.post(
                f"/api/v1/stories/{sid}/reject",
                json={"by": "t", "reason": "fix the conflict"},
            )
            assert rejected.status_code == 200, rejected.text
            rerun = wait_for_status(client, sid, ("human_review",))
            assert rerun["status"] == "human_review", rerun.get("error")
            assert (Path(repo) / ".fubala-worktrees" / sid).exists()

            # meanwhile PR 7 was closed by hand and PR 8 exists for the same
            # head; Gitea refuses a third create with 409 "already exists"
            server.pulls[7] = {"merged": False, "mergeable": True, "state": "closed"}
            server.pulls[8] = {"merged": False, "mergeable": True, "state": "open"}
            server.open_pull_heads[sid] = 8
            server.pr_create_conflicts = 1

            second = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            assert second.status_code == 200, second.text
            body = second.json()
            assert body["status"] == "landing", body
            assert body["error"] is None
            assert body["pr_index"] == 8
            assert body["pr_url"] == "http://gitea.local/acme/app/pulls/8"

            # exactly two create POSTs across both approvals: round one's
            # successful create of PR 7 and the 409'd create — a third would
            # mean the conflict was retried blindly instead of adopted
            creates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].endswith("/pulls")
            ]
            assert len(creates) == 2, server.requests

            # the adopted watch carries the story to done on PR 8's merge
            server.pulls[8] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 8

            detail = client.get(f"/api/v1/stories/{sid}").json()
            notes = [n for n in note_events(detail) if n.get("delivery") == "push"]
            resolved = [n for n in notes if n.get("resolved_409")]
            assert resolved, notes
            assert resolved[-1].get("pr_index") == 8
    finally:
        server.shutdown()
        server.server_close()


def test_failed_ci_status_returns_the_story_to_the_gate(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(pulls={7: {"merged": False, "mergeable": True, "state": "open"}})
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cifail.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing"

            # the pushed sha fails its combined commit status
            server.statuses[approved["pushed_sha"]] = {
                "status": "failure",
                "statuses": [
                    {"status": "success", "description": "lint ok"},
                    {"status": "failure", "description": "build broke on py3.12"},
                ],
            }
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"].startswith("land failed:")
            assert "build broke on py3.12" in gate["error"]
            # visible in the board listing too
            listed = client.get("/api/v1/stories").json()
            row = next(s for s in listed if s["id"] == sid)
            assert row["status"] == "human_review"
            assert row["error"].startswith("land failed:")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_failure_on_old_head_sha_after_branch_update_keeps_the_story_landing(
    tmp_path, monkeypatch
):
    """Incident f9014e83: retry-land updates the branch, so the PR's head
    moves and the failure recorded on the PREVIOUS head must not bounce a
    landing story — only CI on the CURRENT head counts."""
    from app import runner as runner_module

    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}},
        pull_heads={7: "aaa"},
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "stalehead.db"))
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"

            # the operator fixed the base and retries: the update moves the
            # PR head from aaa to aaa-updated (the fake mirrors Gitea)
            server.pulls[7] = {"merged": False, "mergeable": True, "state": "open"}
            retried = client.post(
                f"/api/v1/stories/{sid}/retry-land", json={"by": "t"}
            ).json()
            assert retried["status"] == "landing", retried
            assert server.pull_heads[7] == "aaa-updated"

            # CI red on the OLD head (the stale verdict of the incident),
            # green on the CURRENT one: the story must stay landing
            server.statuses["aaa"] = {
                "status": "failure",
                "statuses": [{"status": "failure", "description": "build broke"}],
            }
            server.statuses["aaa-updated"] = {
                "status": "success",
                "statuses": [{"status": "success", "description": "lint ok"}],
            }
            time.sleep(0.4)
            still = client.get(f"/api/v1/stories/{sid}").json()
            assert still["status"] == "landing", still
            assert still["error"] is None, still

            # and the watch still carries it to done on merge
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_poller_closes_gate_story_whose_pr_merged(tmp_path, monkeypatch):
    """Incident 6a438b3d: a story parked at the human gate with a
    `land failed:` error closes as done once its PR merges anyway. A
    non-merged gate story is left untouched."""
    from app import runner as runner_module

    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(pulls={7: {"merged": False, "mergeable": True, "state": "open"}})
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gatemerge.db"))
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing"

            # CI fails on the pushed sha: the poller bounces the story to
            # the gate (head.sha is unseeded in the fake, so the poller
            # falls back to pushed_sha — the legacy shape)
            server.statuses[approved["pushed_sha"]] = {
                "status": "failure",
                "statuses": [{"status": "failure", "description": "build broke"}],
            }
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: build broke"

            # the PR is still open: the sweep must NOT touch the gate row
            time.sleep(0.3)
            untouched = client.get(f"/api/v1/stories/{sid}").json()
            assert untouched["status"] == "human_review", untouched
            assert untouched["error"] == "land failed: build broke"

            # someone merges the PR in Gitea anyway: the next sweep sees
            # merged and closes the story done, error cleared
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
    finally:
        server.shutdown()
        server.server_close()


def test_merge_conflict_needs_two_consecutive_false_polls(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "conflict.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing"

            # a single False observation is not a verdict…
            time.sleep(0.6)
            still = client.get(f"/api/v1/stories/{sid}").json()
            assert still["status"] == "landing", still

            # …the second consecutive one is
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_retry_land_posts_the_update_endpoint_and_relands(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "retry.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"

            # the operator fixed the base: retry re-lands without re-pushing
            server.pulls[7] = {"merged": False, "mergeable": True, "state": "open"}
            retried = client.post(
                f"/api/v1/stories/{sid}/retry-land", json={"by": "t"}
            ).json()
            assert retried["status"] == "landing", retried
            assert retried["error"] is None
            updates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].split("?")[0].endswith("/update")
            ]
            assert updates, server.requests
            assert (
                updates[-1]["path"]
                == "/api/v1/repos/acme/app/pulls/7/update?style=merge"
            )
            assert updates[-1]["auth"] == "token sekrit"

            # and the poller carries it to done once the PR merges
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_retry_land_on_merged_pr_returns_done_not_409(tmp_path, monkeypatch):
    """Incident 6a438b3d, endpoint side: retry-land against a PR that merged
    meanwhile must close the story done with a 200 — Gitea's 422 "already
    merged" must never surface as `land failed:` + 409. The verdict comes
    from the PR state, never from message strings."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mergedretry.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"

            # HARD-off the scheduler across the retry: the landing poller ALSO
            # watches gate stories whose PR merged in the background, so a
            # tick firing between the pull flip below and the POST can close
            # the story done first — the POST then 409s ("story is done") and
            # the race, not the endpoint, fails the test (it hit on a loaded
            # box, serial or xdist alike). runner.stop() awaits the cancelled
            # loop task, so no tick can interleave; retry-land needs no loop.
            runner = client.app.state.story_runner
            client.portal.call(runner.stop)

            # the PR merges before the operator (or an MCP agent) retries
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            response = client.post(f"/api/v1/stories/{sid}/retry-land", json={"by": "t"})
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["status"] == "done", body
            assert body["error"] is None
            assert body["pr_index"] == 7

            # no branch-update POST was even attempted, and no 409/land
            # failure note exists in the trail
            updates = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].split("?")[0].endswith("/update")
            ]
            assert updates == [], server.requests
            detail = client.get(f"/api/v1/stories/{sid}").json()
            notes = [n for n in note_events(detail) if n.get("delivery") == "push"]
            assert all("error" not in n for n in notes), notes
            merged_notes = [n for n in notes if n.get("merged")]
            assert merged_notes, notes
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_retry_land_on_up_to_date_500_reruns_ci_and_lands(tmp_path, monkeypatch):
    """Incident: the branch is ALREADY up to date — Gitea answers the update
    POST with a misused 500 "HeadBranch of PR 7 is up to date". The retry-land
    recovery must not burn three attempts into "transient network error": it
    takes the up-to-date branch, re-runs CI on the unchanged head and the
    poller lands the story when the run goes green."""
    from app import runner as runner_module

    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}},
        update_up_to_date=1,
        pull_heads={7: "aaa"},
        runs={"aaa": [41]},
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "uptodate.db"))
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"

            # the operator fixed the base, but the branch already contains
            # it: the update POST 500s "up to date" — the recovery must
            # rerun CI on the unchanged head, not fail the story
            server.pulls[7] = {"merged": False, "mergeable": True, "state": "open"}
            retried = client.post(
                f"/api/v1/stories/{sid}/retry-land", json={"by": "t"}
            )
            assert retried.status_code == 200, retried.text
            body = retried.json()
            assert body["status"] == "landing", body
            assert body["error"] is None

            # exactly ONE update POST (no transient retry loop) and exactly
            # ONE rerun POST of the head's latest run
            updates = [
                r
                for r in server.requests
                if r["method"] == "POST"
                and r["path"].split("?")[0].endswith("/update")
            ]
            assert len(updates) == 1, server.requests
            assert updates[0]["path"] == "/api/v1/repos/acme/app/pulls/7/update?style=merge"
            assert server.reruns == [41], server.reruns
            reruns = [
                r
                for r in server.requests
                if r["method"] == "POST" and r["path"].endswith("/rerun")
            ]
            assert reruns == [
                {
                    "method": "POST",
                    "path": "/api/v1/repos/acme/app/actions/runs/41/rerun",
                    "auth": "token sekrit",
                    "accept": "application/json",
                    "body": None,
                }
            ], server.requests

            # "transient network error" appears nowhere in the trail
            detail = client.get(f"/api/v1/stories/{sid}").json()
            assert "transient network error" not in json.dumps(detail)
            notes = [n for n in note_events(detail) if n.get("delivery") == "push"]
            rerun_notes = [n for n in notes if n.get("up_to_date")]
            assert rerun_notes, notes
            assert rerun_notes[-1].get("run_id") == 41

            # CI goes green on the (unchanged) head and the PR merges: done
            server.statuses["aaa"] = {
                "status": "success",
                "statuses": [{"status": "success", "description": "lint ok"}],
            }
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_retry_land_other_500_on_update_still_transient_fails(tmp_path, monkeypatch):
    """A plain 500 on the update POST (overload noise, not the up-to-date
    text) must keep today's shape: three attempts, then `land failed:
    transient network error (3 attempts)` and a 409."""
    from app import pr as pr_module

    monkeypatch.setattr(pr_module, "PR_BACKOFF_BASE", 0.0)
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": False, "state": "open"}},
        update_server_errors=99,
        pull_heads={7: "aaa"},
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "other500.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: merge conflict"

            # HARD-off the scheduler: with the 500s answering, a concurrent
            # poll tick racing the POST is harmless (merged stays False), but
            # the hard-off keeps the failure deterministic — same guard the
            # merged-PR test uses.
            runner = client.app.state.story_runner
            client.portal.call(runner.stop)

            response = client.post(
                f"/api/v1/stories/{sid}/retry-land", json={"by": "t"}
            )
            assert response.status_code == 409, response.text
            detail = client.get(f"/api/v1/stories/{sid}").json()
            assert detail["status"] == "human_review", detail
            # the message keeps today's shape: retried 3x, then the last
            # error's text as the suffix
            assert detail["error"] and detail["error"].startswith(
                "land failed: transient network error (3 attempts)"
            ), detail
            updates = [
                r
                for r in server.requests
                if r["method"] == "POST"
                and r["path"].split("?")[0].endswith("/update")
            ]
            assert len(updates) == 3, server.requests
            # no rerun was attempted on the failure path
            assert server.reruns == [], server.reruns
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_landing_story_survives_its_project_losing_pr_config(tmp_path, monkeypatch):
    """Regression: a story mid-landing whose project drops its pr_* config
    must be parked at the human gate with the reason — not spin in landing
    forever. The transition itself used to crash inside _watch_one_landing
    (bad arity into _landing_publish), which the poller swallowed as a
    per-story exception, leaving the story landing permanently."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}}
    )
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "noconf.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing"

            # the project is reconfigured mid-flight: no Gitea to poll anymore
            client.patch(
                f"/api/v1/projects/{pid}", json={"pr_api_base": None}
            )
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == "land failed: pull request configuration missing"
            assert gate["pr_index"] == 7  # the PR facts survive, retry-land can use them

            # and once the config is restored, the gate story re-lands on approve
            client.patch(
                f"/api/v1/projects/{pid}",
                json={"pr_api_base": f"http://127.0.0.1:{server.server_address[1]}"},
            )
            re_land = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert re_land["status"] == "landing", re_land
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
    finally:
        server.shutdown()
        server.server_close()


# ---- pr module ------------------------------------------------------------


def test_pr_error_messages_are_body_truncated_and_token_free():
    from app.pr import PullRequestError, create_pull, read_token

    server = ThreadingHTTPServer(("127.0.0.1", 0), _BigBodyHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(PullRequestError) as exc:
            create_pull(
                base_url=f"http://127.0.0.1:{server.server_address[1]}",
                repo="acme/app",
                token="sekrit",
                head="fubala/x",
                base_branch="main",
                title="t",
            )
        message = str(exc.value)
        assert "422" in message
        assert "sekrit" not in message
        assert len(message) < 900  # the huge body is capped
    finally:
        server.shutdown()
        server.server_close()

    with pytest.raises(PullRequestError) as exc:
        read_token("/definitely/not/here/token.txt")
    assert "/definitely/not/here/token.txt" in str(exc.value)
    # an empty token file is just as unusable
    empty = Path(tempfile.mkdtemp()) / "empty.txt"
    empty.write_text("   \n")
    with pytest.raises(PullRequestError) as exc:
        read_token(str(empty))
    assert "empty" in str(exc.value)


# ---- approve: merge mode must be unchanged ---------------------------------


@pytest.mark.usefixtures("stub_proof")
def test_approve_in_merge_mode_for_a_project_story_still_merges(tmp_path, monkeypatch):
    """Regression (AC: merge behavior byte-for-byte unchanged): a story bound
    to a project that stays on the default 'merge' delivery keeps the original
    approve path — merged into the ROOT checkout, 'merged': True in the status
    event, worktree discarded, no push-mode note events."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "merge.db"))

    gw = ScriptedGW()

    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = client.post(
            "/api/v1/projects", json={"name": "p", "root": repo}
        ).json()
        assert project["delivery"] == "merge"
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        sid = story["id"]
        run_to_human_review(client, sid)

        final = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
        assert final["status"] == "done"

        # the work landed in the root checkout and the worktree is gone
        assert (Path(repo) / "feature.py").read_text() == "VALUE = 'pushed'\n"
        assert not (Path(repo) / ".fubala-worktrees" / sid).exists()

        detail = client.get(f"/api/v1/stories/{sid}").json()
        status_events = [
            json.loads(e.get("data") or "{}")
            for e in detail.get("events", [])
            if e.get("kind") == "status"
        ]
        assert status_events[-1].get("merged") is True
        assert "pushed" not in status_events[-1]
        assert not [n for n in note_events(detail) if n.get("delivery") == "push"]


class _BigBodyHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = (b"x" * 50_000).decode("ascii", "replace")
        body = json.dumps({"message": payload}).encode()
        self.send_response(422)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


# ---- land race: the suite was green but main moved before the merge --------


def _race_statuses(extra_success=True):
    """The exact three-entry shape of a lost land race on one sha.

    The land context failed (the merge was refused), while the SAME sha
    carries an earlier green test context whose description holds the
    marker. Combined status / latest-per-context hides the marker, so the
    recovery reads the full list.
    """
    entries = [
        {
            "status": "failure",
            "context": "ci/acme app/ land (pull_request)",
            "description": "merge refused: base branch moved",
        },
        {
            "status": "success",
            "context": "ci/acme app/ test (pull_request)",
            "description": "suite green on the merge result",
        },
    ]
    if extra_success:
        entries.append(
            {"status": "success", "context": "ci/lint", "description": "lint ok"}
        )
    return {"status": "failure", "statuses": entries}


def _update_calls(server):
    return [
        r
        for r in server.requests
        if r["method"] == "POST" and r["path"].split("?")[0].endswith("/update")
    ]


def _race_notes(detail: dict) -> list[dict]:
    return [
        n for n in note_events(detail) if n.get("delivery") == "push" and n.get("re_land_race")
    ]


def _start_race_story(tmp_path, monkeypatch, server, db_name):
    """Approve a story into `landing` under a live poller; yields
    (client, sid, approved) inside the app's lifetime."""
    import contextlib

    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / db_name))

    @contextlib.contextmanager
    def _ctx():
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()
            sid = story["id"]
            run_to_human_review(client, sid)
            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing", approved
            yield client, sid, approved

    return _ctx()


@pytest.mark.usefixtures("stub_proof")
def test_land_race_updates_the_branch_and_lands_by_itself(tmp_path, monkeypatch):
    """Race + behind: exactly one POST …/update?style=merge, the note says
    another merge caused it (no attempt spent: 0/3), the story stays landing,
    and the later merge carries it to done — no human ever touched it."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        # behind: the merge base of main...head is NOT main's head
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        # a seeded head: the branch update moves it, so the NEXT poll judges
        # a fresh sha (no statuses) instead of re-reading the same failure
        pull_heads={7: "aaa"},
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "race.db") as (
            client,
            sid,
            approved,
        ):
            # the race signature on the CURRENT head
            server.statuses["aaa"] = _race_statuses()
            # give the poller a moment to run the recovery
            deadline = time.time() + 60.0
            while time.time() < deadline:
                if _update_calls(server):
                    break
                time.sleep(0.05)
            updates = _update_calls(server)
            assert len(updates) == 1, server.requests
            assert (
                updates[0]["path"]
                == "/api/v1/repos/acme/app/pulls/7/update?style=merge"
            )
            assert updates[0]["auth"] == "token sekrit"

            # the story NEVER bounced: still landing, no error
            current = client.get(f"/api/v1/stories/{sid}").json()
            assert current["status"] == "landing", current
            assert current["error"] is None

            # the note names the attempt
            detail = client.get(f"/api/v1/stories/{sid}").json()
            notes = _race_notes(detail)
            assert len(notes) == 1, note_events(detail)
            assert notes[0]["attempt"] == 0
            assert notes[0]["other_merge"] is True
            assert notes[0]["reason"] == "main moved during land, relanding (attempt 0/3)"
            assert notes[0]["pr_index"] == 7

            # the new CI run lands it: the PR merges, the story closes done
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
            assert len(_update_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_land_race_red_test_context_bounces_to_the_gate(tmp_path, monkeypatch):
    """A red test context (no marker anywhere) is not a race: today's bounce,
    zero update calls, no note."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "redtest.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses[approved["pushed_sha"]] = {
                "status": "failure",
                "statuses": [
                    {
                        "status": "failure",
                        "context": "ci/acme app/ land (pull_request)",
                        "description": "merge refused: base branch moved",
                    },
                    {
                        "status": "failure",
                        "context": "ci/acme app/ test (pull_request)",
                        "description": "2 tests failed",
                    },
                ],
            }
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"].startswith("land failed:")
            assert _update_calls(server) == []
            assert _race_notes(client.get(f"/api/v1/stories/{sid}").json()) == []
    finally:
        server.shutdown()
        server.server_close()


def test_land_race_land_failure_without_the_marker_bounces(tmp_path, monkeypatch):
    """A land-context failure with no green-marker entry anywhere is not a
    race: gate, zero updates, no note."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "nomarker.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses[approved["pushed_sha"]] = {
                "status": "failure",
                "statuses": [
                    {
                        "status": "failure",
                        "context": "ci/acme app/ land (pull_request)",
                        "description": "ci/land: exit 1",
                    },
                    {
                        "status": "success",
                        "context": "ci/acme app/ test (pull_request)",
                        "description": "suite green",
                    },
                ],
            }
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"].startswith("land failed:")
            assert _update_calls(server) == []
            assert _race_notes(client.get(f"/api/v1/stories/{sid}").json()) == []
    finally:
        server.shutdown()
        server.server_close()


def test_land_race_not_behind_bounces_to_the_gate(tmp_path, monkeypatch):
    """Marker + failed land context, but the merge base IS the base head (the
    PR is not behind): not a race we can fix with an update — bounce."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead1"},
        merge_base="basehead1",
        compare_ahead=1,
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "notbehind.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses[approved["pushed_sha"]] = _race_statuses()
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"].startswith("land failed:")
            assert _update_calls(server) == []
            assert _race_notes(client.get(f"/api/v1/stories/{sid}").json()) == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_race_gives_up_after_three_updates(tmp_path, monkeypatch):
    """The first re-land is free (the base head is new to the story), then
    three budgeted races against the same base: exactly 4 update calls,
    notes 0/3 to 3/3, then the gate with `land failed:` and the count of
    other merges — and no fifth call on later ticks."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "three.db") as (
            client,
            sid,
            approved,
        ):
            # the race signature on the head AND every successor (each update
            # moves the head, the next CI run loses the race again)
            server.statuses["aaa"] = _race_statuses()
            server.statuses["aaa-updated"] = _race_statuses()
            server.statuses["aaa-updated-updated"] = _race_statuses()
            server.statuses["aaa-updated-updated-updated"] = _race_statuses()
            server.statuses["aaa" + "-updated" * 4] = _race_statuses()

            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == (
                "land failed: main moved during land (3 re-land attempts used)"
                "; 1 other merges during its attempts"
            )

            # the gate story is watched by the merged-only sweep, so no
            # further update can fire: confirm the count is stable
            deadline = time.time() + 2.0
            while time.time() < deadline:
                time.sleep(0.1)
            updates = _update_calls(server)
            assert len(updates) == 4, [u["path"] for u in server.requests]
            assert all(
                u["path"] == "/api/v1/repos/acme/app/pulls/7/update?style=merge"
                for u in updates
            )

            notes = _race_notes(client.get(f"/api/v1/stories/{sid}").json())
            assert [n["attempt"] for n in notes] == [0, 1, 2, 3], notes
            assert [bool(n.get("other_merge")) for n in notes] == [
                True,
                False,
                False,
                False,
            ]
            assert notes[-1]["reason"] == (
                "main moved during land, relanding (attempt 3/3)"
            )
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_race_update_refused_on_a_merged_pr_closes_done(
    tmp_path, monkeypatch
):
    """The update POST refuses because the PR merged meanwhile: the story is
    simply done, not failed."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
        # the PR merges between the poller's read and the update POST: the
        # fake answers 422 "already merged" and records the merge, so the
        # re-read the recovery does (the retry-land pattern) sees it
        update_flip_merged=1,
    )
    try:
        with _start_race_story(
            tmp_path, monkeypatch, server, "refused-merged.db"
        ) as (client, sid, approved):
            server.statuses["aaa"] = _race_statuses()
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
            # the refused update DID fire — this is the 422-then-done path
            assert len(_update_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_race_update_refused_with_a_real_conflict_parks_at_the_gate(
    tmp_path, monkeypatch
):
    """The update POST refuses with a conflict Gitea cannot auto-fix: the
    story parks at the gate carrying the update error."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
        update_refusals=99,
    )
    try:
        with _start_race_story(
            tmp_path, monkeypatch, server, "refused-conflict.db"
        ) as (client, sid, approved):
            server.statuses["aaa"] = _race_statuses()
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"].startswith("land failed:")
            assert "cannot update branch" in gate["error"]
            # exactly one attempt was made and no race note was recorded
            assert len(_update_calls(server)) == 1
            assert _race_notes(client.get(f"/api/v1/stories/{sid}").json()) == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_race_proven_by_pr_payload_merge_base_without_compare(
    tmp_path, monkeypatch
):
    """Real Gitea's compare payload has no merge_base: the PR payload's
    merge_base proves the PR is behind, one update, then done."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        pr_merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "prmb.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses["aaa"] = _race_statuses()
            deadline = time.time() + 60.0
            while time.time() < deadline and not _update_calls(server):
                time.sleep(0.05)
            updates = _update_calls(server)
            assert len(updates) == 1, server.requests
            assert (
                updates[0]["path"]
                == "/api/v1/repos/acme/app/pulls/7/update?style=merge"
            )
            notes = _race_notes(client.get(f"/api/v1/stories/{sid}").json())
            assert len(notes) == 1
            assert notes[0]["reason"].startswith("main moved during land, relanding")
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert len(_update_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_race_stale_head_is_not_a_verdict_until_the_dwell_runs_out(
    tmp_path, monkeypatch
):
    """The update leaves the head unchanged: the old red status must not
    bounce the story while inside the dwell; past it the gate names why."""
    from app import runner as runner_module

    monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 1.5)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        pr_merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
        update_keeps_head=True,
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "stale.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses["aaa"] = _race_statuses()
            deadline = time.time() + 60.0
            while time.time() < deadline and not _update_calls(server):
                time.sleep(0.02)
            assert len(_update_calls(server)) == 1
            time.sleep(0.5)
            current = client.get(f"/api/v1/stories/{sid}").json()
            assert current["status"] == "landing", current
            gate = wait_for_status(client, sid, ("human_review",))
            assert gate["error"] == (
                "land failed: main moved during land; "
                "branch update did not move the PR head"
            )
            assert len(_update_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_land_race_counter_survives_a_healthy_poll(tmp_path, monkeypatch):
    """The healthy-poll cleanup must clear only merge_conflict stamps, never
    a land_race counter (the bug to avoid)."""
    from app import runner as runner_module

    assert runner_module._land_race_attempts("land_race:2") == 2
    assert runner_module._land_race_attempts("land_race:0") == 0
    assert runner_module._land_race_attempts("land_race:garbage") == 0
    assert runner_module._land_race_attempts("land_race:2:abc:2026-01-01T00:00:00+00:00") == 2
    assert runner_module._land_race_attempts("merge_conflict:2026-01-01") == 0
    assert runner_module._land_race_attempts(None) == 0
    assert runner_module._land_race_attempts("") == 0
    assert runner_module.LAND_RACE_MAX_ATTEMPTS == 3


# ---- land run green but the PR never merged ---------------------------------


def _green_statuses():
    """The combined view of a head whose land job went green: exactly
    "success" — the marker status is posted BEFORE the merge POST, so a
    refused merge still leaves this signature."""
    return {
        "status": "success",
        "statuses": [
            {
                "status": "success",
                "context": "ci/acme app/ test (pull_request)",
                "description": "suite green on the merge result",
            }
        ],
    }


def _fast_land_polls(monkeypatch, dwell=0.3):
    """Tight poll spacing and dwell so the recovery runs in milliseconds.

    Both constants are module globals read at call time inside the poller,
    so patching the attributes reaches the running loop (the env vars are
    only read at import, long before the test)."""
    from app import runner as runner_module

    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.05)
    monkeypatch.setattr(
        runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", float(dwell)
    )


def _ci_pr_notes(detail: dict) -> list[dict]:
    return [
        n for n in note_events(detail) if n.get("delivery") == "push" and n.get("ci_pr_green")
    ]


def _green_notes(detail: dict) -> list[dict]:
    return [
        n
        for n in note_events(detail)
        if n.get("delivery") == "push" and n.get("re_land_green")
    ]


@pytest.mark.usefixtures("stub_proof")
def test_land_green_unmerged_re_lands_after_the_dwell(tmp_path, monkeypatch):
    """Green suite, open PR, dwell elapsed: exactly one POST
    …/update?style=merge, the note says attempt 1/3, the story stays
    landing (incident run 3053 / PR 70, parked 7h)."""
    from app import runner as runner_module

    _fast_land_polls(monkeypatch, dwell=3600)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["backend/app/runner.py"]},
    )
    try:
        with _start_race_story(
            tmp_path, monkeypatch, server, "green-unmerged.db"
        ) as (client, sid, approved):
            # HARD-off the scheduler and join any sweep thread, then drive
            # the land sweeps by hand: no clock, no race with the note commit.
            runner = client.app.state.story_runner
            client.portal.call(runner.stop)
            runner._gitea_pool.shutdown(wait=True)

            server.statuses["aaa"] = _green_statuses()

            runner._poll_landing_sync()  # sweep 1: starts the dwell clock
            assert _update_calls(server) == [], server.requests
            runner._poll_landing_sync()  # sweep 2: the dwell holds
            assert _update_calls(server) == [], server.requests

            monkeypatch.setattr(
                runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0
            )
            runner._poll_landing_sync()  # sweep 3: dwell elapsed, re-land
            updates = _update_calls(server)
            assert len(updates) == 1, server.requests
            assert (
                updates[0]["path"]
                == "/api/v1/repos/acme/app/pulls/7/update?style=merge"
            )
            assert updates[0]["auth"] == "token sekrit"

            current = client.get(f"/api/v1/stories/{sid}").json()
            assert current["status"] == "landing", current
            assert current["error"] is None

            notes = _green_notes(current)
            assert len(notes) == 1, note_events(current)
            assert notes[0]["attempt"] == 1
            assert notes[0]["reason"] == (
                "land run green but the PR is not merged (attempt 1/3)"
            )
            assert notes[0]["pr_index"] == 7
    finally:
        server.shutdown()
        server.server_close()


def _merge_calls(server):
    return [
        r
        for r in server.requests
        if r["method"] == "POST" and r["path"].split("?")[0].endswith("/merge")
    ]


def _green_unmerged_case(tmp_path, monkeypatch, name, **fake):
    from app import pr as pr_module

    _fast_land_polls(monkeypatch)
    monkeypatch.setattr(pr_module, "PR_BACKOFF_BASE", 0.0)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["backend/app/runner.py"]},
        **fake,
    )
    return server


@pytest.mark.usefixtures("stub_proof")
def test_land_green_up_to_date_500_merges_the_pr_itself(tmp_path, monkeypatch):
    """Gitea's 'HeadBranch of PR 7 is up to date' 500 on update: one update
    POST, one merge POST pinned to the head, story done."""
    server = _green_unmerged_case(
        tmp_path, monkeypatch, "utd.db", update_up_to_date=1
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "utd.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses["aaa"] = _green_statuses()
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert len(_update_calls(server)) == 1, server.requests
            merges = _merge_calls(server)
            assert len(merges) == 1, server.requests
            assert merges[0]["body"]["head_commit_id"] == "aaa"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_green_other_500_parks_without_merging(tmp_path, monkeypatch):
    """A 500 that is not the up-to-date answer never triggers a merge."""
    server = _green_unmerged_case(
        tmp_path, monkeypatch, "other500.db", update_server_errors=99
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "other500.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses["aaa"] = _green_statuses()
            parked = wait_for_status(client, sid, ("human_review",))
            assert parked["error"].startswith("land failed:")
            assert "500" in parked["error"]
            assert _merge_calls(server) == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_green_up_to_date_refused_merge_parks(tmp_path, monkeypatch):
    server = _green_unmerged_case(
        tmp_path, monkeypatch, "refused.db", update_up_to_date=1, merge_refusals=1
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "refused.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses["aaa"] = _green_statuses()
            parked = wait_for_status(client, sid, ("human_review",))
            assert parked["error"].startswith("land failed:")
            assert "merge refused" in parked["error"]
            assert len(_merge_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


def _run_update_then_green_case(
    tmp_path, monkeypatch, name, check, files_after_update=None, **fake
):
    """Sweep by hand: green on aaa, dwell passes, one update moves the head,
    green arrives on the new head, then `check` inspects the outcome."""
    from app import runner as runner_module

    _fast_land_polls(monkeypatch, dwell=3600)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["docs/x.md"]},
        **fake,
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, name) as (
            client,
            sid,
            approved,
        ):
            runner = client.app.state.story_runner
            client.portal.call(runner.stop)
            runner._gitea_pool.shutdown(wait=True)
            server.statuses["aaa"] = _green_statuses()
            runner._poll_landing_sync()  # starts the dwell clock
            monkeypatch.setattr(
                runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0
            )
            runner._poll_landing_sync()  # dwell elapsed: one update
            assert len(_update_calls(server)) == 1, server.requests
            assert server.pull_heads[7] == "aaa-updated"
            assert _merge_calls(server) == []
            server.statuses["aaa-updated"] = _green_statuses()
            if files_after_update:
                server.pull_files[7] = files_after_update
            runner._poll_landing_sync()  # green on the new head: merge
            check(server, client, sid)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_green_after_own_update_merges_without_re_land(tmp_path, monkeypatch):
    def check(server, client, sid):
        merges = _merge_calls(server)
        assert len(merges) == 1, server.requests
        assert merges[0]["body"]["head_commit_id"] == "aaa-updated"
        assert len(_update_calls(server)) == 1, server.requests
        current = client.get(f"/api/v1/stories/{sid}").json()
        assert current["status"] == "done", current
        assert current["error"] is None
        notes = _green_notes(current)
        assert [n["attempt"] for n in notes if "attempt" in n] == [1], notes
        assert any(n.get("merged") and n.get("after_update") for n in notes)

    _run_update_then_green_case(tmp_path, monkeypatch, "after-update.db", check)


@pytest.mark.usefixtures("stub_proof")
def test_land_green_after_own_update_refused_merge_records_status_and_body(
    tmp_path, monkeypatch
):
    def check(server, client, sid):
        assert len(_merge_calls(server)) == 1, server.requests
        current = client.get(f"/api/v1/stories/{sid}").json()
        assert current["status"] == "human_review", current
        assert "409" in current["error"]
        assert "merge refused: not mergeable" in current["error"]
        refused = [n for n in note_events(current) if n.get("merge_refused")]
        assert len(refused) == 1, note_events(current)
        assert refused[0]["http_status"] == 409
        assert "merge refused: not mergeable" in refused[0]["body"]

    _run_update_then_green_case(
        tmp_path, monkeypatch, "after-update-refused.db", check, merge_refusals=1
    )


@pytest.mark.usefixtures("stub_proof")
def test_land_green_after_own_update_never_merges_a_gitea_pr(tmp_path, monkeypatch):
    def check(server, client, sid):
        assert _merge_calls(server) == [], server.requests
        client.app.state.story_runner._poll_landing_sync()  # stamp, then dwell
        client.app.state.story_runner._poll_landing_sync()  # elapsed: the note
        assert _merge_calls(server) == [], server.requests
        assert len(_update_calls(server)) == 1, server.requests
        current = client.get(f"/api/v1/stories/{sid}").json()
        assert current["status"] == "landing", current
        parked = [n for n in note_events(current) if n.get("ci_pr_green")]
        assert len(parked) == 1, note_events(current)

    _run_update_then_green_case(
        tmp_path,
        monkeypatch,
        "after-update-gitea.db",
        check,
        files_after_update=[".gitea/workflows/x.yaml"],
    )


@pytest.mark.usefixtures("stub_proof")
def test_land_green_merged_pr_closes_done_with_zero_updates(tmp_path, monkeypatch):
    """A merged PR outranks the green-unmerged signal (the merged check runs
    first): done, and no branch update was ever attempted."""
    _fast_land_polls(monkeypatch)
    server = _fake_gitea(
        pulls={7: {"merged": True, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["backend/app/runner.py"]},
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "green-done.db") as (
            client,
            sid,
            approved,
        ):
            server.statuses["aaa"] = _green_statuses()
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert done["pr_index"] == 7
            assert _update_calls(server) == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_green_in_progress_merge_inside_the_dwell_never_updates(
    tmp_path, monkeypatch
):
    """Green+unmerged observed well INSIDE the dwell, then the PR merges:
    done with ZERO update calls — the dwell is what keeps a landing human
    merge from being fought by the safety net."""
    # a dwell far longer than the poll spacing: the negative window below
    # is honest (a dropped dwell condition would fire inside it)
    _fast_land_polls(monkeypatch, dwell=5.0)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["backend/app/runner.py"]},
    )
    try:
        with _start_race_story(
            tmp_path, monkeypatch, server, "green-inflight.db"
        ) as (client, sid, approved):
            server.statuses["aaa"] = _green_statuses()

            # several sweeps happen inside the dwell (poll spacing 0.05s):
            # none of them may touch the branch
            deadline = time.time() + 1.5
            while time.time() < deadline:
                assert _update_calls(server) == [], server.requests
                current = client.get(f"/api/v1/stories/{sid}").json()
                assert current["status"] == "landing", current
                time.sleep(0.05)
            assert _update_calls(server) == [], server.requests

            # the human merge lands well inside the dwell
            server.pulls[7] = {"merged": True, "mergeable": True, "state": "open"}
            done = wait_for_status(client, sid, ("done",))
            assert done["error"] is None
            assert _update_calls(server) == [], server.requests
    finally:
        server.shutdown()
        server.server_close()


def test_land_green_pending_status_never_triggers_a_re_land(tmp_path, monkeypatch):
    """Only the literal "success" qualifies: a pending combined status (CI
    still running) leaves the story landing with zero update calls."""
    _fast_land_polls(monkeypatch)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["backend/app/runner.py"]},
    )
    try:
        with _start_race_story(
            tmp_path, monkeypatch, server, "green-pending.db"
        ) as (client, sid, approved):
            server.statuses["aaa"] = {
                "status": "pending",
                "statuses": [
                    {
                        "status": "pending",
                        "context": "ci/acme app/ test (pull_request)",
                        "description": "suite running",
                    }
                ],
            }
            deadline = time.time() + 1.5
            while time.time() < deadline:
                assert _update_calls(server) == [], server.requests
                current = client.get(f"/api/v1/stories/{sid}").json()
                assert current["status"] == "landing", current
                time.sleep(0.05)
            assert _update_calls(server) == []
            detail = client.get(f"/api/v1/stories/{sid}").json()
            assert _green_notes(detail) == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_land_green_ci_pr_waits_for_the_coordinator(tmp_path, monkeypatch):
    """A CI PR (files under .gitea/) is green-and-unmerged on purpose: zero
    update calls, exactly ONE explanatory note, the story stays landing."""
    _fast_land_polls(monkeypatch)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: [".gitea/workflows/ci.yml", "README.md"]},
    )
    try:
        with _start_race_story(
            tmp_path, monkeypatch, server, "green-cipr.db"
        ) as (client, sid, approved):
            server.statuses["aaa"] = _green_statuses()

            # the note appears once the dwell has passed
            deadline = time.time() + 60.0
            while time.time() < deadline:
                if _ci_pr_notes(client.get(f"/api/v1/stories/{sid}").json()):
                    break
                time.sleep(0.05)

            # idempotent: later sweeps never re-note and never re-land
            deadline = time.time() + 1.0
            while time.time() < deadline:
                time.sleep(0.05)
            detail = client.get(f"/api/v1/stories/{sid}").json()
            notes = _ci_pr_notes(detail)
            assert len(notes) == 1, note_events(detail)
            assert notes[0]["reason"] == (
                "CI PR green, waiting for the coordinator's force-merge"
            )
            assert notes[0]["pr_index"] == 7
            assert _update_calls(server) == [], server.requests
            assert _green_notes(detail) == []
            assert detail["status"] == "landing", detail
    finally:
        server.shutdown()
        server.server_close()


# ---- pr_web_base: public PR links -------------------------------------------


def test_public_pr_url_branches():
    from app.pr import public_pr_url

    kw = {"api_base": "http://gitea.svc:3000/", "repo": "acme/app", "index": 7}
    internal = "http://gitea.gitea.svc.cluster.local:3000/acme/app/pulls/7"
    # web_base set, html_url present: re-hosted; port and trailing slash kept
    assert (
        public_pr_url(internal, web_base="https://git.example.com", **kw)
        == "https://git.example.com/acme/app/pulls/7"
    )
    assert (
        public_pr_url(internal + "?x=1", web_base="https://git.example.com:8443/", **kw)
        == "https://git.example.com:8443/acme/app/pulls/7?x=1"
    )
    # web_base set, no html_url
    assert (
        public_pr_url(None, web_base="https://git.example.com/", **kw)
        == "https://git.example.com/acme/app/pulls/7"
    )
    # web_base unset: unchanged, or built from api_base
    assert public_pr_url(internal, web_base=None, **kw) == internal
    assert (
        public_pr_url(None, web_base=None, **kw)
        == "http://gitea.svc:3000/acme/app/pulls/7"
    )


def _approve_with_web_base(tmp_path, monkeypatch, web_base, **fake):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(**fake)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "web.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            body = {
                "name": "p",
                "root": repo,
                "delivery": "push",
                "pr_api_base": f"http://127.0.0.1:{server.server_address[1]}",
                "pr_repo": "acme/app",
                "pr_base_branch": "main",
                "pr_token_file": str(token_file),
            }
            if web_base:
                body["pr_web_base"] = web_base
            project = client.post("/api/v1/projects", json=body).json()
            story = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": project["id"]},
            ).json()
            run_to_human_review(client, story["id"])
            final = client.post(
                f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}
            ).json()
            posts = [r for r in server.requests if r["method"] == "POST"]
            return final, posts
    finally:
        server.shutdown()
        server.server_close()


def test_internal_html_url_is_rehosted_on_pr_web_base(tmp_path, monkeypatch):
    final, posts = _approve_with_web_base(
        tmp_path,
        monkeypatch,
        "https://git.example.com",
        pr_html_url="http://gitea.gitea.svc.cluster.local:3000/acme/app/pulls/7",
    )
    assert final["status"] == "landing", final
    assert final["pr_url"] == "https://git.example.com/acme/app/pulls/7"
    assert [p["path"] for p in posts] == ["/api/v1/repos/acme/app/pulls"]


def test_html_url_is_stored_unchanged_without_pr_web_base(tmp_path, monkeypatch):
    internal = "http://gitea.gitea.svc.cluster.local:3000/acme/app/pulls/7"
    final, _ = _approve_with_web_base(
        tmp_path, monkeypatch, None, pr_html_url=internal
    )
    assert final["pr_url"] == internal


def test_missing_html_url_is_built_from_pr_web_base(tmp_path, monkeypatch):
    final, _ = _approve_with_web_base(
        tmp_path, monkeypatch, "https://git.example.com", pr_html_url=None
    )
    assert final["status"] == "landing", final
    assert final["pr_url"] == "https://git.example.com/acme/app/pulls/7"


def test_pr_web_base_round_trips_through_patch(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "rt.db"))
    with TestClient(create_app(gateway=ScriptedGW())) as client:
        pid = client.post(
            "/api/v1/projects", json={"name": "p", "root": str(tmp_path)}
        ).json()["id"]
        def listed():
            rows = client.get("/api/v1/projects").json()
            return next(r for r in rows if r["id"] == pid)["pr_web_base"]

        assert listed() is None
        res = client.patch(
            f"/api/v1/projects/{pid}", json={"pr_web_base": "https://git.example.com"}
        )
        assert res.json()["pr_web_base"] == "https://git.example.com"
        assert listed() == "https://git.example.com"
        res = client.patch(f"/api/v1/projects/{pid}", json={"pr_web_base": ""})
        assert res.json()["pr_web_base"] is None


def test_gitea_push_gets_no_extra_env(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("gitea-token\n")

    pushes: list[dict] = []
    real_push = workspaces.push

    def spy_push(*args, **kwargs):
        pushes.append(kwargs)
        return real_push(*args, **kwargs)

    monkeypatch.setattr(workspaces, "push", spy_push)
    server = _fake_gitea()
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gpe.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            project = client.post(
                "/api/v1/projects",
                json={
                    "name": "p",
                    "root": repo,
                    "delivery": "push",
                    "forge": "gitea",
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
            assert run_to_human_review(client, story["id"])["status"] == "human_review"
            final = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}).json()
            assert final["status"] == "landing", final
        assert pushes
        assert all("extra_env" not in kw for kw in pushes)
    finally:
        server.shutdown()
        server.server_close()


# ---- PR merged externally between land attempts -----------------------------


def _merged_gate(tmp_path, monkeypatch):
    """Context for a push story at the code gate with its worktree kept, a
    pr_index set and the fake reporting that PR as merged."""
    import contextlib

    @contextlib.contextmanager
    def ctx():
        repo = init_repo(tmp_path)
        bare = init_remote(tmp_path, repo)
        token_file = tmp_path / "token.txt"
        token_file.write_text("sekrit\n")
        server = _fake_gitea(pulls={7: {"merged": True, "mergeable": True, "state": "open"}})
        monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mergedgate.db"))
        try:
            gw = ScriptedGW()
            use_script_fake(tmp_path, monkeypatch, gw)
            with TestClient(create_app(gateway=gw)) as client:
                client.patch(
                    "/api/v1/settings",
                    json={
                        "story_poll_interval": 0.05,
                        "project_root": repo,
                        "write_tools_enabled": True,
                        "default_model": "echo/dev",
                    },
                )
                pid = _push_project(client, repo, server, token_file)
                sid = client.post(
                    "/api/v1/stories",
                    json={"title": "feature", "execution": "headless", "project_id": pid},
                ).json()["id"]
                client.post(f"/api/v1/stories/{sid}/queue")
                wait_for_status(client, sid, ("human_review",))  # spec gate
                client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
                deadline = time.time() + 90
                while not (Path(repo) / ".fubala-worktrees" / sid).exists():
                    assert time.time() < deadline, "code stage never started"
                    time.sleep(0.05)
                wait_for_status(client, sid, ("human_review",))  # code gate
                # HARD-off the scheduler: only the explicit calls below act
                client.portal.call(client.app.state.story_runner.stop)
                from app.db import session_scope
                from app.models import Story

                # the forge deletes a merged branch: drop what the round pushed
                _git_out(bare, "update-ref", "-d", f"refs/heads/fubala/{sid}")
                _git_out(repo, "update-ref", "-d", f"refs/remotes/origin/fubala/{sid}")
                with session_scope(client.app.state.engine) as db:
                    story = db.get(Story, sid)
                    story.pr_index = 7
                    story.pr_url = "http://gitea.local/acme/app/pulls/7"
                    db.add(story)
                yield client, sid, server, bare
        finally:
            server.shutdown()
            server.server_close()

    return ctx()


def _assert_closed_without_push(client, sid, server, bare):
    from sqlmodel import Session

    from app.models import Story, StoryStatus

    with Session(client.app.state.engine) as db:
        assert db.get(Story, sid).status == StoryStatus.DONE
        assert db.get(Story, sid).landed_sha
    creates = [
        r for r in server.requests if r["method"] == "POST" and r["path"].endswith("/pulls")
    ]
    assert creates == []
    ref = subprocess.run(
        ["git", "-C", bare, "rev-parse", "--verify", "-q", f"refs/heads/fubala/{sid}"],
        capture_output=True,
    )
    assert ref.returncode != 0, "the remote story branch must not have been pushed"
    detail = client.get(f"/api/v1/stories/{sid}").json()
    statuses = [
        json.loads(e.get("data") or "{}")
        for e in detail.get("events", [])
        if e.get("kind") == "status"
    ]
    assert any(d.get("merged") and d.get("to") == "done" for d in statuses), statuses


@pytest.mark.usefixtures("stub_proof")
def test_approve_on_externally_merged_pr_goes_done_without_push(tmp_path, monkeypatch):
    with _merged_gate(tmp_path, monkeypatch) as (client, sid, server, bare):
        res = client.post(
            f"/api/v1/stories/{sid}/approve",
            json={"by": "t", "override_verify": True, "justification": "merged by hand"},
        )
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "done"
        _assert_closed_without_push(client, sid, server, bare)


@pytest.mark.usefixtures("stub_proof")
def test_conflict_round_land_on_externally_merged_pr_goes_done(tmp_path, monkeypatch):
    from fastapi import BackgroundTasks
    from sqlmodel import Session

    from app.models import Story
    from app.routers import stories as stories_router

    with _merged_gate(tmp_path, monkeypatch) as (client, sid, server, bare):
        engine = client.app.state.engine
        with Session(engine) as db:
            story = db.get(Story, sid)
            stories_router._land_executed_story(
                engine,
                BackgroundTasks(),
                db,
                story,
                story.status,
                "t",
                True,
                "merged by hand",
                conflict_round=True,
            )
        _assert_closed_without_push(client, sid, server, bare)


@pytest.mark.usefixtures("stub_proof")
def test_resume_sweep_on_externally_merged_pr_goes_done(tmp_path, monkeypatch):
    from datetime import timedelta

    from sqlmodel import Session

    from app.db import session_scope
    from app.models import Story, utcnow
    from app.schemas import as_utc_iso

    with _merged_gate(tmp_path, monkeypatch) as (client, sid, server, bare):
        engine = client.app.state.engine
        with session_scope(engine) as db:
            story = db.get(Story, sid)
            old = as_utc_iso(utcnow() - timedelta(seconds=300))
            story.land_state = f"approving:{old}:1:t"
            db.add(story)
        with Session(engine) as db:
            client.app.state.story_runner._resume_approving(db)
        _assert_closed_without_push(client, sid, server, bare)


def _set_pr_index(client, sid, index):
    from app.db import session_scope
    from app.models import Story

    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.pr_index = index
        db.add(story)


def _create_pr_posts(server):
    return [r for r in server.requests if r["method"] == "POST" and r["path"].endswith("/pulls")]


def test_approve_parks_on_a_foreign_remote_tip(tmp_path, monkeypatch):
    with _merged_gate(tmp_path, monkeypatch) as (client, sid, server, bare):
        from sqlmodel import Session, select

        from app.models import Story, StoryEvent, StoryStatus

        _set_pr_index(client, sid, None)
        other = tmp_path / "foreign-clone"
        subprocess.run(["git", "clone", "-q", bare, str(other)], check=True)
        subprocess.run(
            ["git", "-C", str(other), "checkout", "-q", "-b", f"fubala/{sid}"], check=True
        )
        (other / "foreign.py").write_text("X = 1\n")
        subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(other),
             "commit", "-qm", "foreign"], check=True,
        )
        subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "HEAD"], check=True)
        foreign = _git_out(bare, "rev-parse", f"refs/heads/fubala/{sid}")
        res = client.post(
            f"/api/v1/stories/{sid}/approve",
            json={"by": "t", "override_verify": True, "justification": "test"},
        )
        assert res.status_code == 409, res.text
        assert _git_out(bare, "rev-parse", f"refs/heads/fubala/{sid}") == foreign
        assert _create_pr_posts(server) == []
        with Session(client.app.state.engine) as db:
            story = db.get(Story, sid)
            assert story.status == StoryStatus.HUMAN_REVIEW
            assert story.error.startswith("land refused: remote")
            notes = [
                json.loads(e.data)
                for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
                if e.kind == "note"
            ]
        assert any(n.get("foreign_commits") is True and n["remote_tip"] == foreign for n in notes)


def test_rewritten_branch_pushes_when_remote_tip_is_pushed_sha(tmp_path, monkeypatch):
    """A re-run story (coder restarted on clean main) rewrites its branch: the
    remote tip is the sha Fubala last pushed, so the push is not foreign."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'v1'\n")
    first = workspaces.push(repo, "story1")
    base = _git_out(repo, "rev-parse", "main")
    subprocess.run(["git", "-C", str(wt), "reset", "-q", "--hard", base], check=True)
    (wt / "feature.py").write_text("VALUE = 'v2'\n")
    # the old tip is not in the new head; only pushed_sha vouches for it
    with pytest.raises(workspaces.ForeignCommitsError):
        workspaces.push(repo, "story1")
    second = workspaces.push(repo, "story1", expected_remote=first)
    assert _git_out(bare, "rev-parse", "refs/heads/fubala/story1") == second
    # an absent remote ref (fresh_branch deletes it) pushes with no pushed_sha
    subprocess.run(["git", "-C", bare, "update-ref", "-d", "refs/heads/fubala/story1"], check=True)
    (wt / "feature.py").write_text("VALUE = 'v3'\n")
    third = workspaces.push(repo, "story1")
    assert _git_out(bare, "rev-parse", "refs/heads/fubala/story1") == third


def test_failed_push_keeps_pushed_sha(tmp_path, monkeypatch):
    """A push that raises leaves the remote tip alone: pushed_sha must stay the
    sha Fubala last wrote or the next push reads its own tip as foreign."""
    with _merged_gate(tmp_path, monkeypatch) as (client, sid, _server, _bare):
        from sqlmodel import Session

        from app.db import session_scope
        from app.models import Story

        _set_pr_index(client, sid, None)
        with session_scope(client.app.state.engine) as db:
            story = db.get(Story, sid)
            story.pushed_sha = "a" * 40
            db.add(story)

        def boom(*_a, **_k):
            raise workspaces.WorkspaceError("remote exploded")

        monkeypatch.setattr(workspaces, "push", boom)
        client.post(
            f"/api/v1/stories/{sid}/approve",
            json={"by": "t", "override_verify": True, "justification": "test"},
        )
        with Session(client.app.state.engine) as db:
            story = db.get(Story, sid)
            assert story.status == "human_review"  # unmerged work is never failed
            assert story.error == "failed with unmerged work: remote exploded"
            assert story.pushed_sha == "a" * 40
