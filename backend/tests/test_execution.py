"""Execution: worktree isolation, command permissions, and the coder cycle."""

import json
import subprocess
import threading
import time

import pytest
from conftest import MINIMAL_SPEC, STORY_PHASE_MARKERS
from db_rows import read_rows
from headless_helpers import (  # noqa: F401
    NoOpRetryGW,
    ReasonedRetryGW,
    RecoveringRetryGW,
    TakeInGW,
    _takein_story_to_review_gate,
    _takein_wait_status,
    cli_calls,
    cli_prompts,
    use_script_fake,
    wait_for_park,
    wait_pid_gone,
)

from app import workspaces


def phase_of(messages: list[dict]) -> str | None:
    """Which story phase (`=== ... REQUEST ===` marker) this conversation
    belongs to: scan the conversation for the *latest* message whose string
    content starts with a phase marker.

    Stateful per conversation, stateless per fake: after a tool call the last
    message is a tool result (no marker), but scanning backwards still finds
    the coder/code-review marker that opened the round. Non-str content
    (lists/None) is skipped the same way conftest's `_is_story_phase` does.
    """
    found = None
    for message in messages or []:
        content = message.get("content")
        if not isinstance(content, str):
            continue
        for marker in STORY_PHASE_MARKERS:
            if content.startswith(marker):
                found = marker
    return found


def init_repo(tmp_path) -> str:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return str(repo)


# ---- workspaces ----------------------------------------------------------


def test_worktree_lifecycle(tmp_path):
    repo = init_repo(tmp_path)
    wt, base, _new = workspaces.create(repo, "story1")
    assert wt.exists() and (wt / "README.md").exists()

    (wt / "feature.py").write_text("print('new')\n")
    diff = workspaces.diff(repo, "story1")
    assert "feature.py" in diff and "new" in diff
    assert workspaces.changes_exist(repo, "story1")

    out = workspaces.merge(repo, "story1")
    assert "story1" in out.lower() or "merge" in out.lower()
    assert (Path(repo := repo) / "feature.py").exists()

    workspaces.discard(repo, "story1")
    assert not wt.exists()
    assert not workspaces.changes_exist(repo, "story1")


def test_recreated_worktree_diffs_from_fork_point(tmp_path):
    """Regression: a retry that reuses the story worktree must keep diffing
    against the ORIGINAL fork point, not the branch head — otherwise work
    committed by earlier attempts reads as "no changes"."""
    repo = init_repo(tmp_path)
    wt, base1, _ = workspaces.create(repo, "s")
    assert base1 == subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()

    # first attempt commits work onto the story branch
    (wt / "feature.py").write_text("print('v1')\n")
    workspaces.commit(repo, "s", "attempt 1")
    assert workspaces.diff(repo, "s", base1).strip()

    # retry: create() again — base must still be the fork point, and the
    # previously committed work must still count as changes vs that base
    _, base2, _ = workspaces.create(repo, "s")
    assert base2 == base1, "reused worktree must report the original fork point"
    assert "feature.py" in workspaces.diff(repo, "s", base2)


from pathlib import Path  # noqa: E402


def _git_out(repo: str, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def test_conflicting_merge_aborts_and_names_files(tmp_path):
    """Two stories touching the same file: the second merge must fail with
    the conflicted file named, and leave main exactly as the first merge
    left it — no MERGE_HEAD, no staged conflicts, no half-merged content."""
    repo = init_repo(tmp_path)
    for sid, value in (("story-a", "first"), ("story-b", "second")):
        wt, _base, _new = workspaces.create(repo, sid)
        (wt / "feature.py").write_text(f"VALUE = '{value}'\n")

    out = workspaces.merge(repo, "story-a")
    assert "story-a" in out.lower() or "merge" in out.lower()
    assert (Path(repo) / "feature.py").read_text() == "VALUE = 'first'\n"
    clean_head = _git_out(repo, "rev-parse", "HEAD")

    with pytest.raises(workspaces.WorkspaceError) as ei:
        workspaces.merge(repo, "story-b")
    message = str(ei.value)
    assert "conflicting files:" in message
    assert "feature.py" in message
    assert "discard the story" in message

    # no half-merge residue on the main checkout (regression: MERGE_HEAD)
    assert not (Path(repo) / ".git" / "MERGE_HEAD").exists()
    assert _git_out(repo, "status", "--porcelain") == ""
    # main still holds the first story's version of the file
    assert (Path(repo) / "feature.py").read_text() == "VALUE = 'first'\n"
    assert _git_out(repo, "rev-parse", "HEAD") == clean_head
    # the failed story's worktree survives so a human can resolve it
    assert (Path(repo) / ".fubala-worktrees" / "story-b").exists()


def test_merge_is_idempotent_on_retry(tmp_path):
    """Re-approving an already-merged story is a success, never a duplicate
    merge commit — with the branch still present, and again after discard
    removed it."""
    repo = init_repo(tmp_path)
    wt, _base, _new = workspaces.create(repo, "story1")
    (wt / "feature.py").write_text("VALUE = 'executed'\n")

    head_before = _git_out(repo, "rev-parse", "HEAD")
    count_before = _git_out(repo, "rev-list", "--count", "HEAD")
    first = workspaces.merge(repo, "story1")
    assert first != "already merged"
    head_merged = _git_out(repo, "rev-parse", "HEAD")
    assert head_merged != head_before

    # branch still present (worktree not yet discarded)
    assert workspaces.merge(repo, "story1") == "already merged"
    # and again once discard has removed the branch
    workspaces.discard(repo, "story1")
    assert workspaces.merge(repo, "story1") == "already merged"

    assert _git_out(repo, "rev-parse", "HEAD") == head_merged
    # exactly one story commit + one merge commit, no matter how often
    # merge/approve is retried
    assert _git_out(repo, "rev-list", "--count", "HEAD") == str(int(count_before) + 2)
    assert (Path(repo) / "feature.py").read_text() == "VALUE = 'executed'\n"


def test_retry_with_legacy_worktree(tmp_path):
    """Pre-003 stories left their worktree OUTSIDE the repo
    (parent-of-repo). A retry must discard it and rebuild in-root from
    current main — never keep executing against the untrusted path."""
    repo = init_repo(tmp_path)
    story_id = "legacy1"
    old_head = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()

    # simulate the pre-fix state: worktree + branch at the old location
    legacy = tmp_path / ".fubala-worktrees" / story_id
    legacy.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", repo, "worktree", "add", "-b", f"fubala/{story_id}", str(legacy)],
        check=True, capture_output=True,
    )
    assert legacy.exists()

    # main moves on while the story waits for a retry
    (Path(repo) / "main.txt").write_text("advanced\n")
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "advance"],
        cwd=repo, check=True,
    )
    new_head = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()

    wt, base, created_new = workspaces.create(repo, story_id)
    assert not legacy.exists(), "legacy out-of-root worktree must be discarded"
    assert wt == Path(repo) / ".fubala-worktrees" / story_id
    assert wt.exists() and (wt / "main.txt").exists()
    assert created_new is True
    assert base == new_head, "rebuilt worktree must re-pin to the new main HEAD"
    assert base != old_head


def test_retry_with_stale_branch_only(tmp_path):
    """A branch that outlived its worktree (004) must not break
    `worktree add -b`; it is recreated at current HEAD."""
    repo = init_repo(tmp_path)
    story_id = "stale1"
    head = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "-C", repo, "branch", f"fubala/{story_id}"], check=True)

    wt, base, created_new = workspaces.create(repo, story_id)
    assert created_new is True
    assert base == head
    assert wt.exists()
    checked_out = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert checked_out == head


def test_retry_clean(tmp_path):
    """A healthy in-root worktree is REUSED: cleanup must never fire, the
    base stays the original fork point, and earlier committed work still
    shows in the diff against base_ref."""
    repo = init_repo(tmp_path)
    wt1, base1, created1 = workspaces.create(repo, "clean1")
    assert created1 is True

    (wt1 / "feature.py").write_text("print('attempt 1')\n")
    workspaces.commit(repo, "clean1", "attempt 1")

    wt2, base2, created2 = workspaces.create(repo, "clean1")
    assert wt2 == wt1 and created2 is False
    assert base2 == base1, "reused worktree keeps the original fork point"
    assert "feature.py" in workspaces.diff(repo, "clean1", base1)
    assert workspaces.changes_exist(repo, "clean1", base1)


def test_worktree_add_retries_once_on_branch_exists(tmp_path, monkeypatch):
    """If `worktree add -b` fails (branch resurrected mid-flight), one
    cleanup-and-retry must recover; a second failure surfaces the stderr."""
    repo = init_repo(tmp_path)
    real_git = workspaces._git
    calls = {"add": 0}

    def flaky_git(project_root, *args, cwd=None):
        if args[:2] == ("worktree", "add"):
            calls["add"] += 1
            if calls["add"] == 1:
                raise workspaces.WorkspaceError(
                    "git worktree add: fatal: a branch named 'fubala/x' already exists"
                )
        return real_git(project_root, *args, cwd=cwd)

    monkeypatch.setattr(workspaces, "_git", flaky_git)

    wt, base, created_new = workspaces.create(repo, "x")
    assert calls["add"] == 2, "first add fails, retry succeeds"
    assert created_new is True
    assert wt.exists() and (wt / "README.md").exists()
    assert base == workspaces.head(repo)


def test_worktree_add_gives_up_after_one_retry(tmp_path, monkeypatch):
    """One retry only — persistent failures (dirty path, permissions) must
    surface their stderr instead of being masked by cleanup."""
    repo = init_repo(tmp_path)
    real_git = workspaces._git
    stderr = "fatal: '<path>' already exists and is not an empty directory"

    def broken_git(project_root, *args, cwd=None):
        if args[:2] == ("worktree", "add"):
            raise workspaces.WorkspaceError(f"git worktree add: {stderr}")
        return real_git(project_root, *args, cwd=cwd)

    monkeypatch.setattr(workspaces, "_git", broken_git)

    with pytest.raises(workspaces.WorkspaceError, match="worktree add failed"):
        workspaces.create(repo, "y")


def test_non_git_root_rejected(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(workspaces.WorkspaceError, match="git"):
        workspaces.create(str(plain), "x")


# ---- command permissions ----------------------------------------------------






# ---- full coder cycle -------------------------------------------------------


@pytest.mark.usefixtures("stub_proof")
def test_full_execution_cycle(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "exec.db"))

    # spec / reviews on the gateway; the code round runs through the fake CLI
    gateway = TakeInGW(write_path="feature.py", write_content="VALUE = 'executed'\n")
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "feature X", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # approve the spec -> execution -> code review -> back to human review
        first = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}).json()
        assert first["status"] == "executing"

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        assert current["base_ref"]

        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        assert detail["code_diff"] and "feature.py" in detail["code_diff"]

        # final approve merges the worktree into the repo
        final = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}).json()
        assert final["status"] == "done"
        assert (Path(repo) / "feature.py").read_text() == "VALUE = 'executed'\n"
        assert not (Path(repo) / ".fubala-worktrees" / story["id"]).exists()
        assert cli_prompts(log, "code")


@pytest.mark.usefixtures("stub_proof")
def test_approve_conflict_returns_409_and_keeps_story_in_review(tmp_path, monkeypatch):
    """Merge safety (endpoint): a conflicting approve is a 409 naming the
    conflicted file, the story stays in human_review, and main keeps the
    first story's version with no MERGE_HEAD residue."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "conflict.db"))

    # the first (winning) story is plain git work: merge it before the app
    # boots so the app never sees its worktree
    wt, _base, _new = workspaces.create(repo, "story-a")
    (wt / "feature.py").write_text("VALUE = 'first'\n")
    workspaces.merge(repo, "story-a")
    workspaces.discard(repo, "story-a")
    clean_head = _git_out(repo, "rev-parse", "HEAD")

    gw = TakeInGW(write_path="feature.py", write_content="VALUE = 'second'\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)

    def wait_status(client, sid, want, timeout=30.0):
        deadline = time.time() + timeout
        cur = None
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{sid}").json()
            if cur["status"] in want:
                return cur
            time.sleep(0.05)
        pytest.fail(
            f"never reached {want}; last: {cur and cur['status']} {cur and cur.get('error')}"
        )

    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05, "project_root": repo,
            "write_tools_enabled": True, "default_model": "echo/dev",
        })
        story = client.post(
            "/api/v1/stories", json={"title": "feature", "execution": "headless"}
        ).json()
        sid = story["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        # spec -> ai review -> human review
        wait_status(client, sid, ("human_review", "failed"))
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        current = wait_status(client, sid, ("human_review", "failed", "done"))
        assert current["status"] == "human_review", current.get("error")
        assert current["base_ref"]

        # main advances the SAME file after the story forked -> the approve
        # merge is now a real conflict
        (Path(repo) / "feature.py").write_text("VALUE = 'main'\n")
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo,
             "commit", "-qm", "main progress on feature.py"], check=True,
        )
        clean_head = _git_out(repo, "rev-parse", "HEAD")

        # the conflicting approve: 409 naming the file, story untouched
        res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        assert res.status_code == 409
        detail = res.json()["detail"]
        assert detail.startswith("merge failed: ")
        assert "conflicting files: feature.py" in detail
        assert "discard the story" in detail

        after = client.get(f"/api/v1/stories/{sid}").json()
        assert after["status"] == "human_review"
        assert not (Path(repo) / ".git" / "MERGE_HEAD").exists()
        assert _git_out(repo, "status", "--porcelain") == ""
        assert (Path(repo) / "feature.py").read_text() == "VALUE = 'main'\n"
        assert _git_out(repo, "rev-parse", "HEAD") == clean_head
        # the failed story's worktree survives for manual resolution
        assert (Path(repo) / ".fubala-worktrees" / sid).exists()
        assert cli_prompts(log, "code")


def test_slow_coder_not_re_entered_by_fast_ticks(tmp_path, monkeypatch):
    """A coder still in flight must not be picked up again by the next tick:
    regression for duplicate concurrent coders (multiple worktree notes and
    gateway calls for one story) when story_poll_interval is small."""
    import asyncio

    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "exec2.db"))

    class SlowReviewGW(TakeInGW):
        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            if (messages[-1].get("content") or "").startswith("=== CODE REVIEW REQUEST"):
                await asyncio.sleep(0.8)
            async for ev in super().stream_chat(
                model=model, messages=messages, tools=tools,
                max_output_tokens=max_output_tokens,
            ):
                yield ev

    # the CLI coder is slow enough for several ticks to fire
    gw = SlowReviewGW(
        write_path="thing.py", write_content="X = 1\n",
        extra_env={"FAKE_CLAUDE_DELAY": "0.8"},
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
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
        story = client.post(
            "/api/v1/stories", json={"title": "thing", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # exactly one coder run: one worktree note, one CLI code round
        worktree_notes = read_rows(
            tmp_path / "exec2.db",
            "SELECT COUNT(*) FROM story_events WHERE kind='note' AND data LIKE '%worktree%'",
        )[0][0]
        assert worktree_notes == 1, f"{worktree_notes} worktree notes — coder re-entered"
        assert len(cli_calls(log, "code")) == 1


def test_watchdog_cancels_and_requeues_hung_stream(tmp_path, monkeypatch):
    """A run whose event stream goes silent past WATCHDOG_TIMEOUT must be
    cancelled and requeued with the watchdog note — no operator restart.

    Regression: the hung asyncio task used to occupy its slot forever."""
    import asyncio

    from fastapi.testclient import TestClient

    from app import runner as runner_module
    from app.main import create_app

    repo = init_repo(tmp_path)
    db_path = tmp_path / "watchdog.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    monkeypatch.setattr(runner_module, "WATCHDOG_TIMEOUT", 0.5)

    class HungGateway:
        def __init__(self):
            self.calls = 0

        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            from app.providers import Delta as D
            from app.providers import Usage as U

            self.calls += 1
            # one chunk, then silence forever: the run is alive but mute
            yield D(text=MINIMAL_SPEC)
            await asyncio.sleep(3600)
            yield U(prompt_tokens=1, completion_tokens=1)  # pragma: no cover

    gateway = HungGateway()
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={"story_poll_interval": 0.1, "project_root": repo},
        )
        story = client.post("/api/v1/stories", json={"title": "hangs"}).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        note = None
        deadline = time.time() + 30
        while time.time() < deadline:
            rows = read_rows(
                db_path,
                "SELECT data FROM story_events "
                "WHERE kind='status' AND data LIKE '%watchdog%'",
            )
            if rows:
                note = rows[0][0]
                break
            time.sleep(0.1)

        assert note, "no watchdog requeue event recorded"
        assert "watchdog: stream hung, requeued" in note
        # requeued means picked up again: a second gateway call happened.
        # The pickup rides the story poll loop, so it can land a tick after
        # the requeue event is written — under CI load the fixed sleeps
        # above routinely burn the budget before that next poll fires.
        deadline = time.time() + 30
        while gateway.calls < 2 and time.time() < deadline:
            time.sleep(0.1)
        assert gateway.calls >= 2, (
            f"{gateway.calls} gateway calls — story never picked up again"
        )

        # CancelledError must not be converted into a _fail write by the
        # pipeline's `except Exception` handlers
        current = client.get(f"/api/v1/stories/{story['id']}").json()
        assert current["status"] != "failed", current.get("error")


@pytest.mark.usefixtures("stub_proof")
def test_verify_stage_runs_fix_round_and_gates_merge(tmp_path, monkeypatch, legacy_review):
    """Verify command fails first (marker file missing), the coder fixes it in
    a bounded fix round, verify passes, and the story carries the result."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "verify.db"))

    gateway = TakeInGW(
        write_path="feature.py", write_content="X = 1\n",
        extra_env={"FAKE_CLAUDE_FIX_PATH": "fixed.marker", "FAKE_CLAUDE_FIX_CONTENT": "ok\n"},
    )
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "verify_command": "test -f fixed.marker",
                "verify_fix_rounds": 2,
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "marker", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # approve the spec -> coder runs -> verify -> fix -> code review
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        v = current["verify_result"]
        assert v["passed"] is True
        assert v["attempts"] == 2  # first failed, fix round made it pass
        assert v["command"] == "test -f fixed.marker"
        # fix-round work landed in the worktree
        assert (Path(repo) / ".fubala-worktrees" / story["id"] / "fixed.marker").exists()

        assert cli_prompts(log, "code")
        fix_prompts = cli_prompts(log, "fix")
        assert fix_prompts
        assert fix_prompts[0].startswith("=== FIX REQUEST ===")
        assert "Verification is failing" in fix_prompts[0]

        # code reviewer was told about verification
        assert "PASSED" in gateway.prompts[-1] or "Verification" in gateway.prompts[-1]

        # merge succeeds now; verify-failed stories are blocked (next test)
        final = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}).json()
        assert final["status"] == "done"


@pytest.mark.usefixtures("stub_proof")
def test_merge_gate_blocks_failed_verify(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gate.db"))

    gw = TakeInGW(write_path="x.py", write_content="x = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "verify_command": "false",  # always fails
                "verify_fix_rounds": 0,  # no fix rounds: one attempt only
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "gate", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # approve the spec so the coder (and always-failing verify) runs
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        assert current["verify_result"]["passed"] is False
        assert cli_prompts(log, "code")

        res = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert res.status_code == 409
        assert "verification failed" in res.json()["detail"]

        # a recorded red verify blocks even with the app command cleared
        client.patch("/api/v1/settings", json={"verify_command": ""})
        res = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert res.status_code == 409
        res = client.post(
            f"/api/v1/stories/{story['id']}/approve",
            json={"by": "t", "override_verify": True, "justification": "test"},
        )
        assert res.status_code == 200 and res.json()["status"] == "done"


def test_exit_zero_with_failed_counts_is_not_passed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mismatch.db"))

    gw = TakeInGW(write_path="x.py", write_content="x = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "verify_command": "printf '3 failed, 10 passed in 1.0s\\n'; exit 0",
                "verify_fix_rounds": 0,  # no fix rounds: one attempt only
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "gate", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # approve the spec so the coder (and always-failing verify) runs
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        vr = current["verify_result"]
        assert vr["passed"] is False and vr["exit_code"] == 0
        assert cli_prompts(log, "code")
        assert "exit 0" in vr["mismatch"] and "3 failed" in vr["mismatch"]
        assert vr["counts"]["totals"]["passed"] == 10
        events = [
            json.loads(e["data"]) for e in current["events"] if e["kind"] == "verify"
        ]
        assert events and "3 failed" in events[-1]["mismatch"]
        assert events[-1]["passed"] is False


def test_fix_round_gets_fresh_call_budget(tmp_path, monkeypatch):
    """A fix round must start with a full call budget: headless maps
    tools_max_calls to --max-turns, and every CLI session (code and fix) is
    started with its own copy of it."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "budget1.db"))

    gateway = TakeInGW(write_path="a.py", write_content="a = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "tools_max_calls": 2,
                "verify_command": "false",  # always red -> one fix round
                "verify_fix_rounds": 1,
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "budget", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        current = _takein_wait_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})

        current = _takein_wait_status(
            client, story["id"], ("human_review", "failed", "done")
        )
        assert current["status"] == "human_review", current.get("error")

        assert cli_calls(log, "code"), "no code round ran"
        assert cli_calls(log, "fix"), "no fix round ran at all"
        for row in cli_calls(log, "code") + cli_calls(log, "fix"):
            assert row["max_turns"] == 2, row


@pytest.mark.usefixtures("stub_proof")
def test_red_verify_forces_code_review_rejection(tmp_path, monkeypatch, legacy_review):
    """A red verify must never reach the human gate as ai_verdict="approved",
    even when the code reviewer replies VERDICT: APPROVED (fix rounds already
    exhausted). The story lands at human_review marked rejected, with a note
    pointing at the failing verify output; the merge gate then still demands
    an explicit override to merge red code."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gate.db"))

    gw = TakeInGW(write_path="x.py", write_content="x = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "verify_command": "false",  # always fails
                "verify_fix_rounds": 0,  # no fix rounds: one attempt only
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "gate", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # approve the spec so the coder (and always-failing verify) runs
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        # red verify + "VERDICT: APPROVED" must arrive rejected, never approved
        assert current["status"] == "human_review", current.get("error")
        assert current["verify_result"]["passed"] is False
        assert cli_prompts(log, "code")
        assert current["ai_verdict"] == "rejected"
        assert current["ai_verdict"] != "approved"

        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        reasons = [
            json.loads(e["data"]).get("reason", "")
            for e in detail["events"]
            if e["kind"] == "note"
        ]
        assert any(
            "verify failed after 1 attempts" in r for r in reasons
        ), f"missing verify-failed marker note, got: {reasons}"

        # the merge gate still refuses to land red code without an override
        res = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert res.status_code == 409
        assert "verification failed" in res.json()["detail"]

        # an explicit, justified override is the only way through
        res = client.post(
            f"/api/v1/stories/{story['id']}/approve",
            json={"by": "t", "override_verify": True, "justification": "demo repo"},
        )
        assert res.status_code == 200 and res.json()["status"] == "done"


def test_missing_verdict_twice_rejects_at_human_gate(tmp_path, monkeypatch, legacy_review):
    """Test A: a code review with no parsable VERDICT line — even after its
    single corrective retry — must not land the story as ai_verdict="approved".
    It arrives at human_review marked rejected with a note saying so."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "noverdict_a.db"))

    narration = "The change is small and readable.|No obvious defects spotted."

    class NoVerdictGW(TakeInGW):
        """Every code review reply (and its retry) carries no verdict."""

        def __init__(self):
            super().__init__(write_path="x.py", write_content="x = 1\n")
            self.review_calls = 0

        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            from app.providers import Delta as D
            from app.providers import Usage as U

            if any("=== CODE REVIEW REQUEST" in (m.get("content") or "") for m in messages):
                self.review_calls += 1
                yield D(text=narration)
                yield U(prompt_tokens=1, completion_tokens=1)
                return
            async for ev in super().stream_chat(
                model=model, messages=messages, tools=tools,
                max_output_tokens=max_output_tokens,
            ):
                yield ev

    gw = NoVerdictGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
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
        story = client.post(
            "/api/v1/stories", json={"title": "gate", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        # approve the spec so the coder + code review run
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)

        assert current["status"] == "human_review", current.get("error")
        assert current["ai_verdict"] == "rejected", current
        assert current["ai_verdict"] != "approved"
        # exactly one corrective retry, never more
        assert gw.review_calls == 2, f"expected 2 code review calls, got {gw.review_calls}"
        assert cli_prompts(log, "code")

        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        notes = [
            json.loads(e["data"])
            for e in detail["events"]
            if e["kind"] == "note"
        ]
        assert {
            "reason": "code review produced no verdict",
            "by": "code-reviewer",
        } in notes, f"missing no-verdict note, got: {notes}"
        # the human sees the original reply and the retry, clearly separated
        assert "## Retry after missing verdict" in (current["ai_review"] or "")


def test_missing_verdict_retry_recovers_approval(tmp_path, monkeypatch, legacy_review):
    """Test B: the first code review carries no verdict, the corrective retry
    replies 'VERDICT: APPROVED' — the story then reaches human_review approved,
    with exactly one retry whose messages carry the nudge and the prior reply."""
    from fastapi.testclient import TestClient

    from app.main import create_app
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "noverdict_b.db"))

    class RecoverGW(TakeInGW):
        """The first code review has no verdict; the corrective retry approves."""

        def __init__(self):
            super().__init__(write_path="x.py", write_content="x = 1\n")
            self.seen: list[dict] = []

        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            from app.providers import Delta as D
            from app.providers import Usage as U

            self.seen.append({"model": model, "messages": messages})
            if any("=== CODE REVIEW REQUEST" in (m.get("content") or "") for m in messages):
                n_review = sum(
                    1 for c in self.seen
                    if "=== CODE REVIEW REQUEST" in (c["messages"][1].get("content") or "")
                )
                yield D(
                    text="Looks fine overall.|No comments." if n_review == 1
                    else "VERDICT: APPROVED"
                )
                yield U(prompt_tokens=1, completion_tokens=1)
                return
            async for ev in super().stream_chat(
                model=model, messages=messages, tools=tools,
                max_output_tokens=max_output_tokens,
            ):
                yield ev

    gw = RecoverGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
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
        story = client.post(
            "/api/v1/stories", json={"title": "gate", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")

        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)

        assert current["status"] == "human_review", current.get("error")
        assert current["ai_verdict"] == "approved", current
        assert cli_prompts(log, "code")

        review_calls = [
            c
            for c in gw.seen
            if "=== CODE REVIEW REQUEST" in c["messages"][1]["content"]
        ]
        assert len(review_calls) == 2, f"expected 2 review calls, got {len(review_calls)}"
        retry_messages = review_calls[1]["messages"]
        # multi-turn nudge: system + original request + prior reply + nudge
        assert retry_messages[2]["role"] == "assistant"
        assert "Looks fine overall." in retry_messages[2]["content"]
        nudge = retry_messages[3]["content"]
        assert retry_messages[3]["role"] == "user"
        assert "VERDICT: APPROVED" in nudge and "VERDICT: REJECTED" in nudge
        assert "exactly one line" in nudge
        assert "## Retry after missing verdict" in (current["ai_review"] or "")




def test_retry_with_legacy_worktree_rebuilds_in_root(tmp_path):
    """fubala-prompts/004: a pre-fix parent-of-repo worktree is discarded and
    rebuilt in-root from current main; a stale branch alone doesn't break
    creation; a fresh create reports created_new for base re-pinning."""
    # commit something on main AFTER the legacy worktree was forked, so we
    # can prove the rebuild bases on current main, not the stale pin
    repo = init_repo(tmp_path)
    legacy = Path(repo).parent / ".fubala-worktrees" / "old1"
    subprocess.run(
        ["git", "-C", repo, "worktree", "add", "-b", "fubala/old1", str(legacy), "HEAD"],
        check=True, capture_output=True,
    )
    (Path(repo) / "later.txt").write_text("progress on main\n")
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo, "commit", "-qm", "later"],
        check=True,
    )
    current = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()

    wt, base, created_new = workspaces.create(repo, "old1")
    assert not legacy.exists(), "legacy worktree must be discarded"
    assert str(wt).startswith(str(repo)), "rebuilt worktree must be in-root"
    assert created_new is True
    assert base == current, "rebuild must base on current main, not the stale pin"
    assert (wt / "later.txt").exists()

    # stale branch only (worktree removed, branch left behind)
    workspaces.discard(repo, "old1")
    subprocess.run(
        [
            "git", "-c", "user.name=t", "-c", "user.email=t@t",
            "-C", repo, "branch", "fubala/old1", "HEAD",
        ],
        check=True, capture_output=True,
    )
    wt2, base2, created2 = workspaces.create(repo, "old1")
    assert created2 is True and str(wt2).startswith(str(repo))
    workspaces.discard(repo, "old1")


def test_deleting_a_story_cleans_its_worktree(tmp_path, monkeypatch):
    """AC4: DELETE /stories/{id} leaves no worktree behind."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "del.db"))

    gw = TakeInGW(write_path="t.py", write_content="t = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05, "project_root": repo,
            "write_tools_enabled": True, "default_model": "echo/dev",
        })
        story = client.post(
            "/api/v1/stories", json={"title": "cleanup", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{story['id']}").json()
            if cur["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert cur["status"] == "human_review", cur.get("error")

        # approve the spec so the coder creates the worktree
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{story['id']}").json()
            if cur["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert cur["status"] == "human_review", cur.get("error")
        wt = Path(repo) / ".fubala-worktrees" / story["id"]
        assert wt.exists()
        assert cli_prompts(log, "code")

        res = client.delete(f"/api/v1/stories/{story['id']}", params={"reason": "r"})
        assert res.status_code == 204
        assert not wt.exists(), "deleted story must not leave a worktree behind"


def test_stale_base_ref_never_leaks_merged_main_into_diff(tmp_path, monkeypatch):
    """fubala-prompts/005 AC2: when a story's worktree is rebuilt (manual
    removal, legacy cleanup), the pinned base_ref is re-pinned to the new
    creation base — already-merged main commits can never masquerade as the
    coder's output in code_diff."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "stale.db"))

    # RETRY_CONTENT equals WRITE_CONTENT: the rebuilt worktree's reject-retry
    # round still produces feature.py
    gw = TakeInGW(
        write_path="feature.py", write_content="X = 1\n",
        extra_env={"FAKE_CLAUDE_RETRY_CONTENT": "X = 1\n"},
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)

    def wait_status(client, sid, want, timeout=30.0):
        deadline = time.time() + timeout
        cur = None
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{sid}").json()
            if cur["status"] in want:
                return cur
            time.sleep(0.05)
        pytest.fail(
            f"never reached {want}; last: {cur and cur['status']} {cur and cur.get('error')}"
        )

    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05, "project_root": repo,
            "write_tools_enabled": True, "default_model": "echo/dev",
        })
        sid = client.post(
            "/api/v1/stories", json={"title": "feature", "execution": "headless"}
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        wait_status(client, sid, ("human_review", "failed"))
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        first = wait_status(client, sid, ("human_review", "failed"))
        assert first["status"] == "human_review", first.get("error")
        stale_pin = first["base_ref"]

        # simulate the 005 scenario: worktree removed manually, main advances
        # with a merge of unrelated work, story requeued
        workspaces.discard(repo, sid)
        (Path(repo) / "unrelated_main_change.txt").write_text("merged work\n")
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo,
             "commit", "-qm", "unrelated main progress"], check=True,
        )
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "retry"})

        # the reject requeues with base_ref set, so the retry goes straight
        # to the coder and back to human review
        final = wait_status(client, sid, ("human_review", "failed"))

        assert final["status"] == "human_review", final.get("error")
        assert final["base_ref"] != stale_pin, "base_ref must be re-pinned on rebuild"
        diff = final.get("code_diff") or ""
        assert "unrelated_main_change" not in diff, (
            "already-merged main commits leaked into the story's code_diff"
        )
        assert "feature.py" in diff, "the coder's own work must be the diff"
        assert cli_prompts(log, "code")


def test_project_verify_command_overrides_app_default(tmp_path, monkeypatch):
    """A project can carry its own verify command (repos differ: backend/
    vs backend_root/); it wins over the app-wide setting for its stories."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pv.db"))

    gw = TakeInGW(write_path="m.py", write_content="m = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05, "project_root": repo,
            "write_tools_enabled": True, "default_model": "echo/dev",
            # app-wide verify would never pass; the project's must be used
            "verify_command": "false",
        })
        proj = client.post("/api/v1/projects", json={
            "name": "layout-x", "root": repo,
            "verify_command": "test -f m.py",
        }).json()
        story = client.post("/api/v1/stories", json={
            "title": "marker", "project_id": proj["id"], "execution": "headless",
        }).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{story['id']}").json()
            if cur["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{story['id']}").json()
            if cur["status"] in ("human_review", "failed", "done"):
                break
            time.sleep(0.05)
        assert cur["status"] == "human_review", cur.get("error")
        v = cur["verify_result"]
        assert v["passed"] is True and v["command"] == "test -f m.py"
        assert cli_prompts(log, "code")


def _run_to_execution(client, sid):
    client.post(f"/api/v1/stories/{sid}/queue")
    deadline = time.time() + 30
    while time.time() < deadline:
        cur = client.get(f"/api/v1/stories/{sid}").json()
        if cur["status"] in ("human_review", "failed"):
            break
        time.sleep(0.05)
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    deadline = time.time() + 30
    while time.time() < deadline:
        cur = client.get(f"/api/v1/stories/{sid}").json()
        if cur["status"] in ("human_review", "failed", "done"):
            break
        time.sleep(0.05)
    return cur


def test_project_story_executes_in_project_root_without_global_root(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "nr.db"))
    gw = TakeInGW(write_path="m.py", write_content="m = 1\n")
    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05, "project_root": "",
            "write_tools_enabled": True, "default_model": "echo/dev",
        })
        proj = client.post("/api/v1/projects", json={"name": "p", "root": repo}).json()
        story = client.post("/api/v1/stories", json={
            "title": "marker", "project_id": proj["id"], "execution": "headless",
        }).json()
        cur = _run_to_execution(client, story["id"])
        assert cur["status"] == "human_review", cur.get("error")
        assert "no project root configured" not in (cur.get("error") or "")
        assert cur["base_ref"]


def test_projectless_story_without_global_root_fails_clearly(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "nr2.db"))
    gw = TakeInGW(write_path="m.py", write_content="m = 1\n")
    use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05, "project_root": "",
            "write_tools_enabled": True, "default_model": "echo/dev",
        })
        story = client.post("/api/v1/stories", json={
            "title": "marker", "execution": "headless",
        }).json()
        cur = _run_to_execution(client, story["id"])
        assert cur["status"] == "failed"
        assert "no project root configured — set one in Settings → Application" in (
            json.dumps(cur, ensure_ascii=False)
        )


def test_commit_never_lands_in_main_checkout(tmp_path):
    """The 005 incident: if the story worktree is removed mid-run (or its
    registration is stale), commit() must no-op — never stage and commit
    whatever directory the path resolution lands in (an operator's dirty
    main checkout got committed onto main as a 'story' commit)."""
    repo = init_repo(tmp_path)
    # dirty the main checkout the way an operator would
    (Path(repo) / "operator_wip.py").write_text("wip\n")
    # no worktree at all -> commit is a no-op
    assert workspaces.commit(repo, "ghost", "story ghost: coder output") == ""
    # a plain directory (not a registered worktree) at the worktree path
    # must not become a commit target either
    fake = Path(repo) / ".fubala-worktrees" / "ghost"
    fake.mkdir(parents=True)
    (fake / "junk.txt").write_text("x")
    assert workspaces.commit(repo, "ghost", "story ghost: coder output") == ""
    status = subprocess.run(
        ["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert "operator_wip" in status, "operator WIP must remain uncommitted"
    log = subprocess.run(
        ["git", "-C", repo, "log", "--oneline"], capture_output=True, text=True
    ).stdout
    assert "ghost" not in log, "no story commit may land on the main branch"




def test_cancel_aborts_inflight_coder_run(tmp_path, monkeypatch):
    """POST /cancel while the coder is executing must: kill the parked fake
    CLI (its pid is gone), PRESERVE the worktree and branch (a cancelled
    story's partial work stays inspectable on fubala/<story_id>), and land
    the story in failed with error "cancelled by <by>" — after which it is
    editable and requeueable."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cancel.db"))

    marker = tmp_path / "parked.pid"
    gateway = TakeInGW(
        write_path="",
        extra_env={"FAKE_CLAUDE_PARK_ON": "code", "FAKE_CLAUDE_PARK_MARKER": str(marker)},
    )
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "slow", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})

        # the fake CLI is genuinely parked now (it wrote its pid) — cancel
        # before this and the pipeline may still be between rounds.
        pid = wait_for_park(marker)

        res = client.post(f"/api/v1/stories/{story['id']}/cancel", json={"by": "t"})
        assert res.status_code == 200, res.text
        cancelled = res.json()
        assert cancelled["status"] == "failed"
        assert cancelled["error"] == "cancelled by t"
        # the response names the branch the work survives on
        assert cancelled["branch"] == f"fubala/{story['id']}"

        # the parked fake dies with the story
        wait_pid_gone(pid)

        # the worktree is PRESERVED (nothing was written yet, so the wip
        # commit is skipped — but the worktree and branch must survive)
        wt = Path(repo) / ".fubala-worktrees" / story["id"]
        assert wt.exists(), "cancel must keep the worktree for inspection"
        branch = f"fubala/{story['id']}"
        assert (
            subprocess.run(
                ["git", "-C", repo, "rev-parse", "--verify", "--quiet", branch],
                capture_output=True,
            ).returncode
            == 0
        ), "cancel must keep the story branch"
        heads = subprocess.run(
            ["git", "-C", repo, "log", "--oneline", "--first-parent", branch],
            capture_output=True,
            text=True,
        ).stdout
        assert "wip: cancelled" not in heads, (
            "no changes were made: commit() must not create an empty wip commit"
        )

        # the dying task cannot resurrect the story
        current = client.get(f"/api/v1/stories/{story['id']}").json()
        assert current["status"] == "failed"
        assert current["error"] == "cancelled by t"

        # code review never fired: the pipeline died at the coder stage
        assert not any(
            p.startswith("=== CODE REVIEW REQUEST") for p in gateway.prompts
        ), gateway.prompts
        assert len(cli_calls(log, "code")) == 1

        # a cancelled story is editable again...
        assert (
            client.patch(
                f"/api/v1/stories/{story['id']}", json={"title": "renamed"}
            ).status_code
            == 200
        )
        # ...and requeueable
        requeued = client.post(f"/api/v1/stories/{story['id']}/queue")
        assert requeued.status_code == 200
        assert requeued.json()["status"] == "queued"


# ---- take-in-main: the worktree must verify against current main ----------

from fastapi.testclient import TestClient  # noqa: E402

from app.main import create_app  # noqa: E402


def _takein_commit(repo: str, msg: str) -> None:
    subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo,
         "commit", "-qm", msg],
        check=True, capture_output=True,
    )


def test_take_in_main_verify_sees_merged_main_breaking_change(tmp_path, monkeypatch):
    """AC1: the worktree merges current main before verify runs. Main renames
    a function the story's code calls, so the repo's own test — the verify
    command — must fail in the worktree. A stale base (worktree still sitting
    on main@A) would pass it and ship code that breaks the moment it merges."""
    repo = init_repo(tmp_path)
    (Path(repo) / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    _takein_commit(repo, "calc")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "takein1.db"))

    gw = TakeInGW(
        write_path="caller.py",
        write_content="from calc import add\n\nTOTAL = add(1, 2)\n",
        # the rerun must land a real commit: a byte-identical rewrite is a
        # no-op round under the code-reject gate (AC4), which parks the
        # story before verify ever runs — that is not what this test probes
        rewrite_content="from calc import add\n\nTOTAL = add(1, 2)  # rerun\n",
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        # verify runs the story's own code, which calls calc.add
        sid = _takein_story_to_review_gate(
            client, repo, "stale base", verify_command="python3 caller.py"
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"

        # main@B renames the function the story's code calls
        (Path(repo) / "calc.py").write_text("def sum_up(a, b):\n    return a + b\n")
        _takein_commit(repo, "rename add -> sum_up")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})

        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert final["verify_result"]["passed"] is False, (
            "verify ran against a stale base: main's breaking rename was never "
            f"taken into the worktree — verify_result: {final['verify_result']}"
        )


def test_take_in_main_identical_rerun_parks_before_verify(tmp_path, monkeypatch):
    """The no-op gate (AC4) runs before verify: a rerun whose coder round is
    byte-identical to round 1 parks the story, and verify does not run again
    even though main moved (and broke the story's code) in between. On any
    platform where the gate fails open this fails instead of passing silently."""
    # a CI pod does not set this (the image does): verify then writes
    # __pycache__ into the worktree, which must not count as coder work
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    repo = init_repo(tmp_path)
    (Path(repo) / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    _takein_commit(repo, "calc")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "takein1b.db"))

    gw = TakeInGW(
        write_path="caller.py",
        write_content="from calc import add\n\nTOTAL = add(1, 2)\n",
        rewrite_content=None,
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "identical rerun", verify_command="python3 caller.py"
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"

        (Path(repo) / "calc.py").write_text("def sum_up(a, b):\n    return a + b\n")
        _takein_commit(repo, "rename add -> sum_up")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})

        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert final["error"] == "coder made no changes after the human reject", (
            "the no-op gate failed open (reached verify): "
            f"verify_result={final.get('verify_result')} "
            f"base_ref={final.get('base_ref')} "
            f"code_reject_head={final.get('code_reject_head')}"
        )
        # round 1's result: verify did not run again against the merged main
        assert final["verify_result"]["passed"] is True, final["verify_result"]


def test_take_in_main_unrelated_main_file_is_present_and_diff_stays_clean(
    tmp_path, monkeypatch
):
    """AC2: an unrelated main@B file lands in the worktree (verify runs on
    what will actually merge), verify is green, and code_diff carries ONLY
    the story's file — main's own progress never masquerades as coder output."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "takein2.db"))

    gw = TakeInGW(
        write_path="feature.py",
        write_content="X = 1\n",
        # the rerun must land a real change: a byte-identical rewrite is a
        # no-op round under the code-reject gate, which parks the story
        # before verify ever runs (that is AC1's behaviour, not this test's)
        rewrite_content="X = 2  # rerun\n",
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client,
            repo,
            "stale base",
            verify_command="test -f unrelated_from_main.txt",
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"

        (Path(repo) / "unrelated_from_main.txt").write_text("main moved on\n")
        _takein_commit(repo, "unrelated main progress")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})

        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")

        wt = Path(repo) / ".fubala-worktrees" / sid
        assert (wt / "unrelated_from_main.txt").exists(), (
            "the worktree still sits on a stale base — current main was never taken in"
        )
        assert final["verify_result"]["passed"] is True, final["verify_result"]
        diff = final.get("code_diff") or ""
        assert diff.strip(), (
            "code_diff must not be empty — an empty diff reads as "
            "'coder produced no changes' and fails the story"
        )
        assert "feature.py" in diff, "the coder's own work must be the diff"
        assert "unrelated_from_main" not in diff, (
            "main's own progress leaked into the story's code_diff"
        )


def _code_reject_notes(client, sid):
    """note-kind events, parsed, newest last."""
    detail = client.get(f"/api/v1/stories/{sid}").json()
    return [
        json.loads(e["data"])
        for e in detail.get("events") or []
        if e["kind"] == "note"
    ]


def _takein_wait_terminal(client, sid, timeout=40.0):
    """Poll until the story parks somewhere a human must look."""
    deadline = time.time() + timeout
    cur = None
    while time.time() < deadline:
        cur = client.get(f"/api/v1/stories/{sid}").json()
        if cur["status"] in ("human_review", "failed", "done"):
            return cur
        time.sleep(0.05)
    pytest.fail(
        f"never reached a terminal gate; last: {cur and cur['status']} "
        f"{cur and cur.get('error')}"
    )


def test_code_reject_noop_round_is_never_reviewed(tmp_path, monkeypatch):
    """AC1: a human rejects at the code gate; the rerun's coder round
    commits nothing. That no-op round must NOT reach verify or code review
    as if the objection had been addressed: it gets exactly one stronger
    retry whose prompt carries the numbered reason, and when that too
    commits nothing the story parks at the human gate with the explicit
    marker — never requeued into a silent loop."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "crnoop1.db"))

    gw = NoOpRetryGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "no-op reject", verify_command=""
        )
        # snapshot what the FIRST (pre-reject) round produced: only work
        # after the reject may be judged
        pre_prompts = len(gw.prompts)
        pre_cli = len(cli_prompts(log))
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        pre_events = len(client.get(f"/api/v1/stories/{sid}").json()["events"])
        client.post(
            f"/api/v1/stories/{sid}/reject", json={"reason": "needs more logging"}
        )

        final = _takein_wait_terminal(client, sid)
        assert final["status"] == "human_review", final.get("error")
        assert final["error"] == "coder made no changes after the human reject", (
            f"a no-op coder round was not parked with the explicit marker: {final}"
        )

        retries = [
            p for p in cli_prompts(log)[pre_cli:]
            if p.startswith("=== CODE REJECT RETRY ===")
        ]
        assert len(retries) == 1, (
            f"expected exactly one stronger retry, saw {len(retries)}; "
            f"prompts seen: {[p.splitlines()[0] for p in cli_prompts(log)[pre_cli:]]}"
        )
        assert "1. needs more logging" in retries[0], (
            f"the retry prompt must carry the numbered human reason: {retries[0]}"
        )
        assert "without a commit is rejected" in retries[0]
        # no verify event, no code-review prompt AFTER the reject: the no-op
        # round was never reviewed as if the objection had been addressed
        events = client.get(f"/api/v1/stories/{sid}").json()["events"][pre_events:]
        assert not any(e["kind"] == "verify" for e in events), (
            "verify ran for a no-op post-reject round"
        )
        review_prompts = [
            p for p in gw.prompts[pre_prompts:]
            if p.startswith("=== CODE REVIEW REQUEST")
        ]
        assert not review_prompts, (
            f"a no-op round reached code review: {review_prompts}"
        )


def test_code_reject_retry_that_commits_is_reviewed_normally(tmp_path, monkeypatch):
    """AC2: the rerun reacts to the reject with a real commit. Verify and
    code review then run exactly as they do today, no retry round fires,
    and the marker is dropped so later reruns are not re-checked."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "crnoop2.db"))

    gw = RecoveringRetryGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "reacting reject", verify_command="test -f feature.py"
        )
        pre_prompts = len(gw.prompts)
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        pre_events = len(client.get(f"/api/v1/stories/{sid}").json()["events"])
        client.post(
            f"/api/v1/stories/{sid}/reject", json={"reason": "needs more logging"}
        )

        final = _takein_wait_terminal(client, sid)
        assert final["status"] == "human_review", final.get("error")
        # verify ran (the marker never short-circuited a real round)
        events = client.get(f"/api/v1/stories/{sid}").json()["events"][pre_events:]
        assert any(e["kind"] == "verify" for e in events), (
            "verify never ran for a post-reject round that committed"
        )
        review_prompts = [
            p for p in gw.prompts[pre_prompts:]
            if p.startswith("=== CODE REVIEW REQUEST")
        ]
        assert review_prompts, "code review never ran for a committed round"
        # no retry round fired: the first coder round already committed
        assert not cli_prompts(log, "reject_retry"), (
            "a retry fired although the rerun already committed"
        )


def test_code_review_must_address_each_human_reject_reason(tmp_path, monkeypatch, legacy_review):
    """AC3: with code-gate reject reasons on record, the review prompt
    carries them plus the per-point reply contract. A reviewer who approves
    but leaves a reason explicitly NOT ADDRESSED is overridden to rejected
    and the story requeued — the human's objection cannot be rubber-stamped
    away."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "crnoop3.db"))

    class ReviewGW(ReasonedRetryGW):
        def __init__(self):
            super().__init__()
            self.reasoned_reviews = 0

        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            from app.providers import Delta as D
            from app.providers import Usage as U

            prompt = (messages[-1].get("content") or "")
            if prompt.startswith("=== CODE REVIEW REQUEST"):
                self.calls += 1
                self.prompts.append(prompt)
                # key on the prompt, not a call counter: the FIRST round's
                # code review runs before any reject exists, and counting it
                # would spend the "NOT ADDRESSED" reply on a review that has
                # no reasons to address
                if "## Human reject reasons to verify" in prompt:
                    self.reasoned_reviews += 1
                    if self.reasoned_reviews == 1:
                        # approving verdict with one reason explicitly left
                        # unaddressed: the human's objection must win
                        yield D(
                            text="Reason 1: NOT ADDRESSED — no logging was added\n\n"
                            "VERDICT: APPROVED"
                        )
                    else:
                        # later rounds address everything: no infinite loop
                        yield D(
                            text="Reason 1: ADDRESSED\n\nVERDICT: APPROVED"
                        )
                else:
                    # no reasons on record (pre-reject review): plain verdict
                    yield D(text="VERDICT: APPROVED")
                yield U(prompt_tokens=1, completion_tokens=1)
                return
            async for event in super().stream_chat(
                model=model,
                messages=messages,
                tools=tools,
                max_output_tokens=max_output_tokens,
            ):
                yield event

    gw = ReviewGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "review reasons", verify_command=""
        )
        pre_prompts = len(gw.prompts)
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        pre_events = len(client.get(f"/api/v1/stories/{sid}").json()["events"])
        client.post(
            f"/api/v1/stories/{sid}/reject",
            json={"reason": "needs more logging and a docstring"},
        )

        # the reviewer approved over an unaddressed reason: the story must be
        # requeued as AI-rejected. It then reruns and (this gateway now
        # addresses the reason) reaches the human gate — so assert on the
        # durable event history rather than racing the transient status.
        final = _takein_wait_terminal(client, sid, timeout=60)
        assert final["status"] == "human_review", final.get("error")
        detail = client.get(f"/api/v1/stories/{sid}").json()
        after = detail["events"][pre_events:]
        ai_verdicts = [
            json.loads(e["data"])["verdict"]
            for e in after
            if e["kind"] == "ai_review"
        ]
        assert "rejected" in ai_verdicts, (
            f"an approving verdict over an unaddressed reason was not "
            f"overridden to rejected: {ai_verdicts}"
        )
        requeued = [
            json.loads(e["data"])
            for e in after
            if e["kind"] == "status" and json.loads(e["data"]).get("to") == "queued"
        ]
        assert any(r.get("from") == "ai_review" for r in requeued), (
            f"the story was never requeued from ai_review: {requeued}"
        )
        assert final["status"] != "failed"

        review_prompts = [
            p for p in gw.prompts[pre_prompts:]
            if p.startswith("=== CODE REVIEW REQUEST")
        ]
        assert review_prompts, "code review never ran"
        assert "## Human reject reasons to verify" in review_prompts[0]
        assert "1. needs more logging and a docstring" in review_prompts[0]
        assert "NOT ADDRESSED" in review_prompts[0]
        assert "Reason N: ADDRESSED" in review_prompts[0]


def test_respec_clears_the_code_reject_marker(tmp_path, monkeypatch):
    """Step 6b hygiene: a re-spec restarts execution from scratch, so the
    code-gate reject marker must not survive into the next round — otherwise
    a story re-specced after a human reject would park with "coder made no
    changes" even though the branch was discarded and re-forked."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "crnoop5.db"))

    gw = NoOpRetryGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "re-spec marker", verify_command=""
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        client.post(
            f"/api/v1/stories/{sid}/reject", json={"reason": "needs more logging"}
        )
        # the no-op rerun parks at the human gate with the marker recorded
        parked = _takein_wait_terminal(client, sid)
        assert parked["status"] == "human_review", parked.get("error")
        assert parked["error"] == "coder made no changes after the human reject"

        # the operator re-specs the parked story: the marker must be gone
        # (/re-spec is guarded to failed/backlog/queued, like the spec-side
        # hygiene tests, which poke the status directly). "backlog", not
        # "queued": a queued story is a scheduler candidate, so the runner
        # could claim it into executing before the re-spec lands and the
        # 409 would turn this test into a race.
        from sqlmodel import Session

        from app.models import Story

        with Session(client.app.state.engine) as db:
            row = db.get(Story, sid)
            row.status = "backlog"
            db.add(row)
            db.commit()
        resp = client.post(f"/api/v1/stories/{sid}/re-spec", json={})
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert out["status"] == "queued", out
        # the marker is internal bookkeeping on the story row: assert it is
        # gone so a fresh round is never judged against the discarded branch
        with Session(client.app.state.engine) as db:
            row = db.get(Story, sid)
            assert row.code_reject_head is None, (
                "the code-gate reject marker survived the re-spec: "
                f"{row.code_reject_head}"
            )

        # the fresh round must NOT be judged against the discarded branch:
        # NoOpRetryGW writes the same content into a rebuilt worktree, which
        # is a brand-new commit on a brand-new branch — anything but a no-op
        final = _takein_wait_terminal(client, sid, timeout=60)
        assert final["status"] == "human_review", final.get("error")
        assert final.get("error") != "coder made no changes after the human reject", (
            "the code-gate reject marker survived the re-spec and parked a "
            f"fresh round: {final}"
        )


def test_code_reject_noop_when_only_the_takein_merge_landed(tmp_path, monkeypatch):
    """AC4: main advances between the reject and the rerun. The take-in
    merge commit lands on the story branch but no coder commit does, so
    the round still counts as a no-op: merge commits are not agent work."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "crnoop4.db"))

    gw = NoOpRetryGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "merge only", verify_command=""
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        # main moves AFTER the reject pinned the branch head
        (Path(repo) / "main_moved.txt").write_text("moved\n")
        _takein_commit(repo, "main advances")
        client.post(
            f"/api/v1/stories/{sid}/reject", json={"reason": "needs more logging"}
        )

        final = _takein_wait_terminal(client, sid)
        assert final["status"] == "human_review", final.get("error")
        assert final["error"] == "coder made no changes after the human reject", (
            f"the take-in merge was counted as coder work: {final}"
        )
        # the merge really did land on the branch: main's file is in the tree
        wt = Path(repo) / ".fubala-worktrees" / sid
        assert (wt / "main_moved.txt").exists(), (
            "main never advanced into the worktree — the fixture is not "
            "exercising the take-in path"
        )


@pytest.mark.usefixtures("stub_proof")
def test_take_in_main_conflict_gets_one_resolution_round_then_marked(
    tmp_path, monkeypatch
):
    """AC3: main@B edits the file the coder wrote. Exactly one coder round is
    spent resolving (its prompt names the conflicted path); markers left
    behind park the story in human review with the conflicts named — and the
    approve endpoint refuses to merge it, so markers never land on main."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "takein3.db"))

    gw = TakeInGW(write_path="feature.py", write_content="X = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "stale base", verify_command="")

        # main@B edits the very file the story's coder wrote
        (Path(repo) / "feature.py").write_text("X = 2  # changed on main\n")
        _takein_commit(repo, "main edits feature.py")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})

        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert "merge with main has conflicts" in (final.get("error") or ""), (
            final.get("error")
        )

        resolutions = cli_prompts(log, "conflict")
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        assert len(resolutions) == 1, (
            f"expected exactly one coder resolution round, saw {len(resolutions)}; "
            f"prompts seen: {[p.splitlines()[0] for p in cli_prompts(log)]}"
        )
        assert "feature.py" in resolutions[0]

        # never silently merged: approve is refused, not merged
        res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        assert res.status_code == 409, res.text
        assert "conflict" in res.json()["detail"].lower()


def test_take_in_main_commits_coder_output_before_merging(tmp_path, monkeypatch):
    """The coder commit runs BEFORE the take-in merge. With it the other way
    round, an uncommitted coder change touching a file main also moved makes
    git refuse the merge ("Your local changes would be overwritten") — that
    surfaces as WorkspaceError and the story fails outright, with no coder
    resolution round at all. Committed, the same overlap is a normal merge
    conflict the coder gets exactly one round on (spec step 4 ordering)."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "takein4.db"))

    gw = TakeInGW(
        write_path="feature.py",
        write_content="X = 1\n",
        # the rerun writes DIFFERENT content than the committed attempt, so
        # the worktree holds a real uncommitted change over feature.py
        rewrite_content="X = 2  # second attempt\n",
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "stale base", verify_command="")

        # main@B edits the same file the rerun's coder output touches
        (Path(repo) / "feature.py").write_text("X = 9  # changed on main\n")
        _takein_commit(repo, "main edits feature.py")
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "rerun"})

        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        # a hard git refusal would have failed the story; a conflict the
        # coder could not resolve parks it in human review with the paths
        assert "merge with main has conflicts" in (final.get("error") or ""), (
            final.get("error")
        )
        assert "overwritten by merge" not in (final.get("error") or ""), (
            "git refused the merge over uncommitted coder output — the coder "
            f"commit must run before the take-in: {final.get('error')}"
        )
        resolutions = cli_prompts(log, "conflict")
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        assert len(resolutions) == 1, (
            f"expected exactly one coder resolution round, saw {len(resolutions)}; "
            f"prompts seen: {[p.splitlines()[0] for p in cli_prompts(log)]}"
        )
        assert "feature.py" in resolutions[0]


def test_take_in_main_uses_project_root_head_not_a_branch_named_main(tmp_path):
    """Coordinator gate: "current main" is the PROJECT ROOT's HEAD commit —
    whatever branch it sits on (`integration`, `fubala/integration`, ...),
    resolved with `git rev-parse HEAD`, never a branch literally named "main".

    And the diff base is the merge-base computed in the project root: after
    the take-in, main's own progress is excluded while the story's work stays
    in the diff (non-empty — an empty diff reads as "coder produced no
    changes" and fails the story)."""
    repo = init_repo(tmp_path)
    # the project root moves onto a branch with a different name
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", repo,
         "checkout", "-qb", "integration"],
        check=True, capture_output=True,
    )

    wt, base, created = workspaces.create(repo, "integ1")
    assert created is True
    (wt / "story_work.py").write_text("VALUE = 42\n")
    workspaces.commit(repo, "integ1", "story integ1: coder output")

    # main advances ON BRANCH integration (an unrelated file, no conflict)
    (Path(repo) / "from_integration_branch.txt").write_text("moved on\n")
    _takein_commit(repo, "integration branch progress")

    conflicted, paths = workspaces.take_in_main(repo, "integ1")
    assert conflicted is False, paths
    assert (wt / "from_integration_branch.txt").exists(), (
        "the worktree took in a branch named 'main' instead of the project "
        "root's HEAD (integration)"
    )

    workspaces.commit(repo, "integ1", "story integ1: merge main")
    diff = workspaces.diff(repo, "integ1", base)
    assert diff.strip(), "diff collapsed to empty — the base rewound past the pin"
    assert "story_work.py" in diff, "the coder's own work must be the diff"
    assert "from_integration_branch" not in diff, (
        "main's own progress leaked into the story's code_diff"
    )


def test_markers_in_untouched_main_file_do_not_block_merge(tmp_path):
    """AC1: conflict-marker detection only scans files the STORY changed
    (plus what the take-in reported conflicted). A literal `<<<<<<< HEAD`
    line in a main file the story never touched is pre-existing project
    content — it must not block the approve/merge."""
    repo = init_repo(tmp_path)
    (Path(repo) / "conflict_fixture.txt").write_text(
        "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> other\n"
    )
    _takein_commit(repo, "main carries a conflict fixture")

    wt, _base, _new = workspaces.create(repo, "cm1")
    (wt / "story.py").write_text("VALUE = 1\n")
    workspaces.commit(repo, "cm1", "story cm1: unrelated work")

    out = workspaces.merge(repo, "cm1")  # must NOT raise
    assert "already merged" not in out, out
    assert (Path(repo) / "story.py").exists(), "the story's file must land on main"
    assert (Path(repo) / "conflict_fixture.txt").exists(), (
        "the untouched fixture stays exactly as main had it"
    )
    assert "<<<<<<< HEAD" in (Path(repo) / "conflict_fixture.txt").read_text()


def test_markers_in_story_touched_file_block_merge(tmp_path):
    """AC2: a `<<<<<<< HEAD` left in a file the story TOUCHED still blocks
    the merge — whether the edit is uncommitted (a) or already `git add`-ed
    (b). Sub-case (b) is the regression guard: `git add` would stage the
    markers as a resolution, so marker scanning must look past the index."""
    for mode in ("loose", "staged", "committed"):
        base = tmp_path / mode
        base.mkdir(parents=True, exist_ok=True)
        repo = init_repo(base)
        wt, _base, _new = workspaces.create(repo, "cm2")
        # a file that exists on main and is edited by the story
        (wt / "story.py").write_text("VALUE = 0\n")
        workspaces.commit(repo, "cm2", "story cm2: touch the file")
        # the coder leaves unresolved markers in that touched file
        (wt / "story.py").write_text(
            "<<<<<<< HEAD\nVALUE = 1\n=======\nVALUE = 2\n>>>>>>> main\n"
        )
        if mode == "staged":
            subprocess.run(
                ["git", "-C", str(wt), "add", "story.py"],
                check=True, capture_output=True,
            )
        elif mode == "committed":
            # markers committed onto the story branch BEFORE any take-in must
            # still block: the touched set is computed vs the merge-base, not
            # the worktree HEAD
            # (commit() now refuses markers, so commit with raw git)
            for args in (["add", "-A"], ["commit", "-qm", "story cm2: markers committed"]):
                subprocess.run(
                    ["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                    check=True, capture_output=True,
                )
        with pytest.raises(workspaces.WorkspaceError, match="merge with main has conflicts") as ei:
            workspaces.merge(repo, "cm2")
        assert "story.py" in str(ei.value), (
            f"the conflicted path must be named (mode={mode}): {ei.value}"
        )
        assert not (Path(repo) / "story.py").exists(), (
            f"nothing must land on main (mode={mode})"
        )


def test_cancel_during_slow_take_in_main(tmp_path, monkeypatch):
    """POST /cancel while a slow git thread (take_in_main) is in flight must
    still drop the worktree: a merge that lands after the cancel must not
    resurrect the story's scratch checkout."""

    real = workspaces.take_in_main
    in_take_in = threading.Event()

    def slow(project_root, story_id):
        in_take_in.set()  # the coder round is over: the merge thread runs
        time.sleep(1.5)  # a slow merge / loaded machine
        return real(project_root, story_id)

    monkeypatch.setattr(workspaces, "take_in_main", slow)

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cancel2.db"))
    gateway = TakeInGW(write_path="slow.py", write_content="X = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "slow", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})

        # the pipeline is inside the slow take_in_main thread: cancel now
        assert in_take_in.wait(timeout=30), "take_in_main never started"
        assert cli_calls(log, "code"), "the fake CLI never ran a code round"
        res = client.post(f"/api/v1/stories/{story['id']}/cancel", json={"by": "t"})
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "human_review"
        assert res.json()["error"] == "failed with unmerged work: cancelled by t"

        # the worktree is PRESERVED: whether the wip commit lands before the
        # merge thread resumes or the other way round, the checkout must
        # still exist afterwards (both orderings are safe — _git retries
        # index.lock; a merge landing after the wip commit simply carries
        # it forward)
        assert (Path(repo) / ".fubala-worktrees" / story["id"]).exists(), (
            "worktree was removed by cancel"
        )
        branch = f"fubala/{story['id']}"
        assert (
            subprocess.run(
                ["git", "-C", repo, "rev-parse", "--verify", "--quiet", branch],
                capture_output=True,
            ).returncode
            == 0
        ), "branch was deleted by cancel"


# ---- cancel preserves worktree/branch (wip: cancelled) --------------------


def test_cancel_commits_wip_and_names_branch(tmp_path, monkeypatch):
    """Cancel executing with UNCOMMITTED coder changes: the worktree survives,
    its changes are committed as 'wip: cancelled' on fubala/<id>, the story
    parks in human_review with 'cancelled by t', and the cancel response carries
    branch='fubala/<id>' so an operator can push/fetch the partial work."""
    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "wip.db"))

    # the fake writes partial.py (uncommitted) and then parks
    marker = tmp_path / "parked.pid"
    gateway = TakeInGW(
        write_path="partial.py",
        write_content="PARTIAL = 1\n",
        extra_env={"FAKE_CLAUDE_PARK_ON": "code", "FAKE_CLAUDE_PARK_MARKER": str(marker)},
    )
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "wip", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})

        wt = Path(repo) / ".fubala-worktrees" / story["id"]
        # the fake writes partial.py BEFORE it parks, so the worktree provably
        # holds the uncommitted change we cancel on
        pid = wait_for_park(marker)
        assert (wt / "partial.py").exists()
        assert len(cli_calls(log, "code")) == 1

        res = client.post(f"/api/v1/stories/{story['id']}/cancel", json={"by": "t"})
        assert res.status_code == 200, res.text
        cancelled = res.json()
        assert cancelled["status"] == "human_review"
        assert cancelled["error"] == "failed with unmerged work: cancelled by t"
        assert cancelled["branch"] == f"fubala/{story['id']}"
        wait_pid_gone(pid)

        # worktree + branch survive, and the branch head IS the wip commit
        assert wt.exists(), "cancel must keep the worktree"
        branch = f"fubala/{story['id']}"
        head = subprocess.run(
            ["git", "-C", repo, "log", "-1", "--format=%s", branch],
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert head == "wip: cancelled", head
        # the partial coder change is IN that commit
        show = subprocess.run(
            ["git", "-C", repo, "show", "--name-only", "--format=", branch],
            capture_output=True,
            text=True,
        ).stdout
        assert "partial.py" in show, show
        # the worktree checkout reflects the committed state (clean tree)
        status = subprocess.run(
            ["git", "-C", wt, "status", "--porcelain"], capture_output=True, text=True
        ).stdout.strip()
        assert not status, f"changes were committed, worktree should be clean: {status}"

        # /discard is now the removal path: worktree and branch are gone,
        # the story returns to backlog
        d = client.post(f"/api/v1/stories/{story['id']}/discard", json={"reason": "r"})
        assert d.status_code == 200, d.text
        discarded = d.json()
        assert discarded["status"] == "backlog"
        assert discarded["base_ref"] is None
        assert not wt.exists(), "discard must remove the worktree"
        assert (
            subprocess.run(
                ["git", "-C", repo, "rev-parse", "--verify", "--quiet", branch],
                capture_output=True,
            ).returncode
            != 0
        ), "discard must delete the story branch"


def test_cancel_with_unresolved_conflicts_skips_wip_and_notes(tmp_path, monkeypatch):
    """A conflicted worktree must never get a wip commit: `git add -A` would
    stage the markers as if they were a resolution. Cancel instead records a
    note event naming the conflicted paths, and keeps everything else."""
    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "conflict.db"))

    # the fake writes a file that carries conflict markers (what a half-done
    # resolution round leaves behind) and parks so the test can cancel
    marker = tmp_path / "parked.pid"
    gateway = TakeInGW(
        write_path="story.py",
        write_content=(
            "<<<<<<< HEAD\nVALUE = 1\n=======\nVALUE = 2\n>>>>>>> main\n"
        ),
        extra_env={"FAKE_CLAUDE_PARK_ON": "code", "FAKE_CLAUDE_PARK_MARKER": str(marker)},
    )
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "conflicted", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{story['id']}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})

        wt = Path(repo) / ".fubala-worktrees" / story["id"]
        # the markered file is a story-touched path carrying markers, so
        # unmerged() will report it and NO commit may be created; the fake
        # writes it before it parks
        pid = wait_for_park(marker)
        assert (wt / "story.py").exists()
        assert len(cli_calls(log, "code")) == 1

        res = client.post(f"/api/v1/stories/{story['id']}/cancel", json={"by": "t"})
        assert res.status_code == 200, res.text
        assert res.json()["status"] == "human_review"
        wait_pid_gone(pid)

        # the markered file is a story-touched path carrying markers, so
        # unmerged() reports it and NO commit may be created
        branch = f"fubala/{story['id']}"
        tip = subprocess.run(
            ["git", "-C", repo, "rev-parse", branch], capture_output=True, text=True
        ).stdout.strip()
        # base_ref is pinned in the coder's start transaction, which may
        # commit after the worktree directory appears: read it AFTER the
        # cancel, never from the snapshot the wait loop above took
        base_ref = client.get(f"/api/v1/stories/{story['id']}").json()["base_ref"]
        assert base_ref, "the coder run never pinned its base_ref"
        assert tip == base_ref, (
            f"wip commit was created despite unresolved conflicts "
            f"({tip} != base {base_ref})"
        )
        # the file keeps its markers on disk (nothing was staged away)
        assert "<<<<<<< HEAD" in (wt / "story.py").read_text()

        # the skip is recorded as a note event naming the path
        events = client.get(f"/api/v1/stories/{story['id']}").json()["events"]
        notes = [
            json.loads(e["data"])
            for e in events
            if e["kind"] == "note" and "wip" in e["data"]
        ]
        assert notes, f"no 'wip skipped' note among events: {events}"
        assert any(
            "conflicts" in str(n.get("wip", "")) and "story.py" in str(n.get("paths", []))
            for n in notes
        ), notes


def test_discard_from_human_review_unchanged(tmp_path, monkeypatch):
    """The widened /discard must not weaken the original gate: human_review +
    base_ref still discards (worktree and branch removed, story to backlog),
    and the same call still 409s for a story without executed work."""
    from app.main import create_app

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "hr.db"))

    gateway = TakeInGW(write_path="m.py", write_content="m = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        sid = client.post(
            "/api/v1/stories", json={"title": "gate", "execution": "headless"}
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        # first the SPEC gate: base_ref is still None here
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{sid}").json()
            if current["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        assert current["base_ref"] is None, "no coder work yet — nothing pinned"

        # drive the coder round: the fake writes m.py, code review approved ->
        # the story re-enters human_review WITH executed work pinned
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        wt = Path(repo) / ".fubala-worktrees" / sid
        deadline = time.time() + 30
        while time.time() < deadline:
            current = client.get(f"/api/v1/stories/{sid}").json()
            if current["status"] == "human_review" and current["base_ref"]:
                break
            time.sleep(0.05)
        assert current["status"] == "human_review", current.get("error")
        assert cli_calls(log, "code"), "the fake CLI never ran a code round"
        assert current["base_ref"], "coder work must pin base_ref at the gate"
        assert wt.exists(), "executed work must have a worktree"
        assert current["branch"] == f"fubala/{sid}", (
            "the branch carrying executed work is surfaced on the story"
        )

        # discard from the human gate: exactly the pre-existing behaviour
        d = client.post(f"/api/v1/stories/{sid}/discard", json={"reason": "r"})
        assert d.status_code == 200, d.text
        discarded = d.json()
        assert discarded["status"] == "backlog"
        assert discarded["base_ref"] is None
        assert discarded["branch"] is None, "no base_ref -> no branch advertised"
        assert not (Path(repo) / ".fubala-worktrees" / sid).exists()
        assert (
            subprocess.run(
                [
                    "git",
                    "-C",
                    repo,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"fubala/{sid}",
                ],
                capture_output=True,
            ).returncode
            != 0
        ), "discard from human_review must delete the branch"

        # and the guard still holds for a story with nothing executed: a
        # fresh backlog story without base_ref cannot be discarded
        other = client.post("/api/v1/stories", json={"title": "fresh"}).json()
        guard = client.post(f"/api/v1/stories/{other['id']}/discard")
        assert guard.status_code == 409, guard.text


def _main_tip(repo: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def _branch_has(repo: str, sid: str, sha: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", repo, "merge-base", "--is-ancestor", sha, f"fubala/{sid}"],
            capture_output=True,
        ).returncode
        == 0
    )


def _spy_take_in(monkeypatch, log, tip):  # noqa: ANN001
    """Record, at the moment of each take-in, whether the branch already had
    the main commit and how many CLI rounds had run so far."""
    seen: dict[str, object] = {}
    real = workspaces.take_in_main

    def spy(project_root, story_id):  # noqa: ANN001
        if "rounds" not in seen:
            seen["rounds"] = len(cli_calls(log))
            seen["had_main"] = _branch_has(project_root, story_id, tip)
        return real(project_root, story_id)

    monkeypatch.setattr(workspaces, "take_in_main", spy)
    return seen


def test_reject_after_land_conflict_hands_conflict_with_both_sides_before_round(
    tmp_path, monkeypatch
):
    """Land conflict on feature.py (main edited the file the story wrote), then
    a code-gate reject: the take-in runs BEFORE any rework round and the first
    coder round is the conflict round, carrying both sides."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pre1.db"))
    gw = TakeInGW(write_path="feature.py", write_content="X = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "behind main", verify_command="")
        old_base = client.get(f"/api/v1/stories/{sid}").json()["base_ref"]
        (Path(repo) / "feature.py").write_text("X = 2  # changed on main\n")
        _takein_commit(repo, "main edits feature.py")
        tip = _main_tip(repo)
        seen = _spy_take_in(monkeypatch, log, tip)
        before = len(cli_calls(log))
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "take in main"})
        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert seen == {"rounds": before, "had_main": False}, seen
        new_rows = cli_calls(log)[before:]
        assert new_rows[0]["kind"] == "conflict", [r["kind"] for r in new_rows]
        prompt = new_rows[0]["prompt"]
        assert "feature.py" in prompt
        # the markers are in the worktree file with both sides present
        conflicted = (workspaces.worktree_path(repo, sid) / "feature.py").read_text()
        assert "<<<<<<<" in conflicted
        assert "X = 1" in conflicted and "X = 2  # changed on main" in conflicted
        assert old_base


def test_reject_after_land_conflict_takes_main_in_before_round(tmp_path, monkeypatch):
    """Main moved past the story base (a land conflict implies it): the take-in
    runs before the next round, the branch then contains the new main commit,
    and base_ref advances to the main tip."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pre1b.db"))
    gw = TakeInGW(
        write_path="feature.py",
        write_content="X = 1\n",
        rewrite_content="X = 2  # addressed the reject\n",
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "behind main", verify_command="")
        old_base = client.get(f"/api/v1/stories/{sid}").json()["base_ref"]
        (Path(repo) / "other.py").write_text("Y = 1\n")
        _takein_commit(repo, "main moves on")
        tip = _main_tip(repo)
        seen = _spy_take_in(monkeypatch, log, tip)
        before = len(cli_calls(log))
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "take in main"})
        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert seen == {"rounds": before, "had_main": False}, seen
        assert _branch_has(repo, sid, tip)
        assert final["base_ref"] == tip != old_base


def test_retry_at_executing_takes_main_in_before_first_tool_call(tmp_path, monkeypatch):
    """A failed story whose base is behind main is retried at stage executing:
    the take-in runs before the first coder round, the main commit is then an
    ancestor of HEAD and base_ref equals the main tip."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pre2.db"))
    gw = TakeInGW(
        write_path="feature.py",
        write_content="X = 1\n",
        rewrite_content="X = 2  # again\n",
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "retry behind", verify_command="")
        old_base = client.get(f"/api/v1/stories/{sid}").json()["base_ref"]
        from sqlmodel import Session

        from app.models import Story

        with Session(client.app.state.engine) as db:
            row = db.get(Story, sid)
            row.status = "failed"
            db.add(row)
            db.commit()
        (Path(repo) / "other2.py").write_text("Z = 1\n")
        _takein_commit(repo, "main moves again")
        tip = _main_tip(repo)
        seen = _spy_take_in(monkeypatch, log, tip)
        before = len(cli_calls(log))
        retry = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "executing"})
        assert retry.status_code == 200, retry.text
        final = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert final["status"] == "human_review", final.get("error")
        assert seen == {"rounds": before, "had_main": False}, seen
        assert _branch_has(repo, sid, tip)
        assert final["base_ref"] == tip != old_base
