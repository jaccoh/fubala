"""Push delivery: keep the project root current with the remote default branch.

Before each spec run, worktree creation and take-in-before-verify, Fubala
fetches `origin` and fast-forwards the project root to the remote's default
branch — but only when the root is strictly behind. Dirty or diverged roots
are the operator's: warned about, never touched, and the story still runs on
local HEAD.

Stories are created with `"execution": "headless"`: the coder round runs
through the fake claude CLI (`use_script_fake`); spec, AI review and code
review stay on the app gateway.
"""

import contextlib
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    cli_prompts,
    use_script_fake,
    wait_for_condition,
    wait_for_status,
)
from test_land_conflict_round import break_get_url

from app import finish, workspaces
from app.main import create_app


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


def _commit(repo: str, msg: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg],
        cwd=repo,
        check=True,
    )


class ScriptedGW(TakeInGW):
    """App gateway: spec -> ai review approve -> code review approve.

    Answers only the spec, AI review and code review phases (via `TakeInGW`,
    routed on prompt markers). The coder round runs through the fake claude
    CLI in `script` mode (`use_script_fake`), writing `feature.py`.

    On the first spec prompt it records the project root's HEAD, so a test can
    prove the root was already fast-forwarded before the spec ran.
    """

    def __init__(self, root_to_watch: str | None = None):
        super().__init__(write_path="feature.py", write_content="VALUE = 'pushed'\n")
        self.root_to_watch = root_to_watch
        self.head_at_spec: str | None = None

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        prompt = messages[-1].get("content") or ""
        if (
            self.root_to_watch
            and self.head_at_spec is None
            and prompt.startswith("=== SPEC REQUEST")
        ):
            self.head_at_spec = _git_out(self.root_to_watch, "rev-parse", "HEAD")
        async for chunk in super().stream_chat(
            model=model,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
        ):
            yield chunk


def run_to_human_review(client, sid) -> dict:
    """queue -> spec gate -> (human approves the spec) -> coder -> code gate.

    AC1 needs the worktree, which only exists once the coder ran, so the
    helper walks the story all the way to the SECOND human review (the code
    gate) — the same two-gate walk as test_delivery_push.py.
    """
    client.post(f"/api/v1/stories/{sid}/queue")
    current = wait_for_status(client, sid, ("human_review", "failed"))
    assert current["status"] == "human_review", current.get("error")
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    current = wait_for_status(client, sid, ("human_review", "failed", "done"))
    assert current["status"] == "human_review", current.get("error")
    return current


def note_events(detail: dict) -> list[dict]:
    return [
        json.loads(e.get("data") or "{}")
        for e in detail.get("events", [])
        if e.get("kind") == "note"
    ]


def sync_warnings(detail: dict) -> list[dict]:
    """push-sync warning notes: authored by fubala, message prefix pinned."""
    out = []
    for n in note_events(detail):
        warning = n.get("warning")
        if isinstance(warning, str) and warning.startswith("push-sync:"):
            out.append(n)
    return out


def _board(tmp_path, monkeypatch, repo: str, gw, delivery: str = "push"):
    """(client, story_id) for a one-project board bound to `repo`.

    self_update stays OFF: merge-mode approve restarts the server through the
    detached self-update helper when the story's root is the global root, and
    that helper waits for THIS process to exit — a test that approves in
    merge mode would wedge until killed. Push mode never restarts, and no
    test here needs the feature.
    """
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "sync.db"))
    use_script_fake(tmp_path, monkeypatch, gw)

    @contextlib.contextmanager
    def _ctx():
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "self_update_enabled": False,
                    "default_model": "echo/dev",
                },
            )
            project = client.post(
                "/api/v1/projects",
                json={"name": "p", "root": repo, "delivery": delivery},
            ).json()
            story = client.post(
                "/api/v1/stories",
                json={
                    "title": "feature",
                    "execution": "headless",
                    "project_id": project["id"],
                },
            ).json()
            yield client, story["id"]

    return _ctx()


def _revert_on_remote(tmp_path, repo: str, bare: str) -> str:
    """Someone else pushes a commit that deletes `PUSH_RETRY_MAX = 5`.

    The remote advances past the root by exactly that revert, so the root is
    strictly behind and a fast-forward is the only legal move.
    """
    (Path(repo) / "config.py").write_text("PUSH_RETRY_MAX = 5\n")
    _commit(repo, "add PUSH_RETRY_MAX")
    subprocess.run(
        ["git", "-C", repo, "push", "-q", "origin", "HEAD:refs/heads/main"], check=True
    )
    dev = tmp_path / "dev"
    subprocess.run(["git", "clone", "-q", str(bare), str(dev)], check=True)
    (dev / "config.py").write_text("# PUSH_RETRY_MAX reverted upstream\n")
    _commit(str(dev), "revert PUSH_RETRY_MAX")
    subprocess.run(
        ["git", "-C", str(dev), "push", "-q", "origin", "HEAD:refs/heads/main"],
        check=True,
    )
    return _git_out(str(bare), "rev-parse", "refs/heads/main")


# ---- sync_root: unit level -------------------------------------------------


def test_sync_root_unit_outcomes(tmp_path):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)

    # no remote configured -> no_remote, no fetch attempted
    lone = tmp_path / "lone"
    lone.mkdir()
    subprocess.run(["git", "clone", "-q", str(tmp_path / "remote.git"), str(lone)], check=True)
    subprocess.run(["git", "-C", str(lone), "remote", "remove", "origin"], check=True)
    assert workspaces.sync_root(str(lone)).kind == "no_remote"

    # in sync -> up_to_date
    out = workspaces.sync_root(repo)
    assert out.kind == "up_to_date"
    assert out.ref  # the resolved default ref is reported


def test_sync_root_fast_forwards_a_strictly_behind_root(tmp_path):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    tip = _revert_on_remote(tmp_path, repo, bare)

    out = workspaces.sync_root(repo)

    assert out.kind == "ff"
    assert out.old != out.new == tip
    assert _git_out(repo, "rev-parse", "HEAD") == tip
    assert "PUSH_RETRY_MAX = 5" not in (Path(repo) / "config.py").read_text()


def test_sync_root_leaves_ahead_and_dirty_roots_alone(tmp_path):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)

    # root ahead of the remote (a commit the remote lacks)
    (Path(repo) / "local.txt").write_text("operator's own work\n")
    _commit(repo, "local only")
    head = _git_out(repo, "rev-parse", "HEAD")
    out = workspaces.sync_root(repo)
    assert out.kind == "diverged"
    assert _git_out(repo, "rev-parse", "HEAD") == head

    # root dirty (tracked change, uncommitted)
    (Path(repo) / "README.md").write_text("# dirty\n")
    out = workspaces.sync_root(repo)
    assert out.kind == "dirty"
    assert _git_out(repo, "rev-parse", "HEAD") == head


def test_sync_root_reports_a_failed_fetch(tmp_path):
    repo = init_repo(tmp_path)
    subprocess.run(
        ["git", "-C", repo, "remote", "add", "origin", str(tmp_path / "missing.git")],
        check=True,
    )
    out = workspaces.sync_root(repo)
    assert out.kind == "fetch_failed"


def test_sync_root_untracked_files_do_not_block_the_fast_forward(tmp_path):
    """Gate note: only tracked changes count as dirty — a stray mockup or
    editor file must never turn every story into a warning."""
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    tip = _revert_on_remote(tmp_path, repo, bare)
    (Path(repo) / "stray-mockup.md").write_text("an untested idea\n")
    (Path(repo) / ".idea").mkdir()
    (Path(repo) / ".idea" / "workspace.xml").write_text("<editor/>\n")

    out = workspaces.sync_root(repo)

    assert out.kind == "ff"
    assert _git_out(repo, "rev-parse", "HEAD") == tip
    # the untracked files survive the fast-forward untouched
    assert (Path(repo) / "stray-mockup.md").exists()


# ---- sync_root: the three runner trigger points -----------------------------


def test_behind_root_is_ffed_before_spec_run_and_worktree_creation(
    tmp_path, monkeypatch
):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    tip = _revert_on_remote(tmp_path, repo, bare)

    gw = ScriptedGW(root_to_watch=repo)
    with _board(tmp_path, monkeypatch, repo, gw) as (client, sid):
        run_to_human_review(client, sid)

        # the sync ran BEFORE the spec writer read the root
        assert gw.head_at_spec == tip
        # the coder round ran on the fake claude CLI
        assert cli_prompts(tmp_path / "cli-prompts.jsonl", "code")
        # and before the worktree was forked: the coder's worktree carries the
        # remote's version of the reverted line
        assert _git_out(repo, "rev-parse", "HEAD") == tip
        wt = Path(repo) / ".fubala-worktrees" / sid
        assert wt.exists(), f"worktree missing: {list(wt.parent.glob('*'))}"
        cfg = wt / "config.py"
        assert cfg.exists(), f"config.py missing; worktree holds {list(wt.iterdir())}"
        assert "PUSH_RETRY_MAX = 5" not in cfg.read_text()
        # an in-sync root is a non-event: no warning
        assert sync_warnings(client.get(f"/api/v1/stories/{sid}").json()) == []


def test_diverged_root_is_left_alone_with_a_warning(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    (Path(repo) / "local.txt").write_text("operator's own work\n")
    _commit(repo, "local only")
    head = _git_out(repo, "rev-parse", "HEAD")

    with _board(tmp_path, monkeypatch, repo, ScriptedGW()) as (client, sid):
        run_to_human_review(client, sid)

        assert _git_out(repo, "rev-parse", "HEAD") == head
        detail = client.get(f"/api/v1/stories/{sid}").json()
        warnings = sync_warnings(detail)
        assert warnings, note_events(detail)
        assert warnings[0].get("by") == "fubala"
        assert "diverged" in warnings[0]["warning"]


def test_dirty_root_is_left_alone_with_a_warning(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    (Path(repo) / "README.md").write_text("# operator is mid-edit\n")
    head = _git_out(repo, "rev-parse", "HEAD")

    with _board(tmp_path, monkeypatch, repo, ScriptedGW()) as (client, sid):
        run_to_human_review(client, sid)

        assert _git_out(repo, "rev-parse", "HEAD") == head
        detail = client.get(f"/api/v1/stories/{sid}").json()
        warnings = sync_warnings(detail)
        assert warnings, json.dumps(detail.get("events"))[:3000]
        assert warnings[0].get("by") == "fubala"
        assert "dirty" in warnings[0]["warning"]


def test_unreachable_remote_still_reaches_human_review(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    subprocess.run(
        ["git", "-C", repo, "remote", "add", "origin", str(tmp_path / "missing.git")],
        check=True,
    )
    head = _git_out(repo, "rev-parse", "HEAD")

    with _board(tmp_path, monkeypatch, repo, ScriptedGW()) as (client, sid):
        run_to_human_review(client, sid)

        # the story proceeds on local HEAD, never fails for a remote problem
        assert _git_out(repo, "rev-parse", "HEAD") == head
        detail = client.get(f"/api/v1/stories/{sid}").json()
        warnings = sync_warnings(detail)
        assert warnings, note_events(detail)
        assert warnings[0].get("by") == "fubala"
        assert "fetch" in warnings[0]["warning"]


@pytest.mark.usefixtures("stub_proof")
def test_merge_delivery_project_never_syncs(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    calls = []
    real = workspaces.sync_root

    def spy(project_root, remote="origin"):
        calls.append(project_root)
        return real(project_root, remote)

    monkeypatch.setattr(workspaces, "sync_root", spy)
    with _board(tmp_path, monkeypatch, repo, ScriptedGW(), delivery="merge") as (
        client,
        sid,
    ):
        run_to_human_review(client, sid)
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        final = wait_for_status(client, sid, ("done", "failed"))
        assert final["status"] == "done", final.get("error")
        assert calls == []  # merge delivery: no fetch, no ff, ever


# ---- a failed `remote get-url` is not "no origin" -----------------------------

GIT_ERROR = "cannot tell whether origin exists: git failed: timed out"


def _failed(client, sid) -> dict:
    current = wait_for_status(client, sid, ("human_review", "failed", "done"))
    assert current["status"] == "failed", current
    assert GIT_ERROR in current["error"]
    return current


def _spec_gate(client, sid) -> None:
    client.post(f"/api/v1/stories/{sid}/queue")
    current = wait_for_status(client, sid, ("human_review", "failed"))
    assert current["status"] == "human_review", current.get("error")


def test_unreadable_origin_raises_from_sync_root_and_target_ref(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    hits = break_get_url(monkeypatch)

    with pytest.raises(workspaces.OriginUnknown, match=GIT_ERROR):
        workspaces.sync_root(repo)
    with pytest.raises(workspaces.OriginUnknown, match=GIT_ERROR):
        workspaces.ensure_target_remote_ref(repo, "main")
    assert len(hits) == 2


def test_unreadable_origin_at_spec_entry_fails_before_the_spec(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    gw = ScriptedGW()

    with _board(tmp_path, monkeypatch, repo, gw) as (client, sid):
        break_get_url(monkeypatch)
        client.post(f"/api/v1/stories/{sid}/queue")

        _failed(client, sid)
        assert not [p for p in gw.prompts if p.startswith("=== SPEC REQUEST")]


@pytest.mark.parametrize("delivery", ["push", "merge"])
def test_unreadable_origin_after_the_spec_gate_makes_no_worktree(
    tmp_path, monkeypatch, delivery
):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)

    with _board(tmp_path, monkeypatch, repo, ScriptedGW(), delivery=delivery) as (client, sid):
        _spec_gate(client, sid)
        break_get_url(monkeypatch)
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})

        _failed(client, sid)
        assert not (Path(repo) / ".fubala-worktrees" / sid).exists()


def test_unreadable_origin_after_the_coder_commit_takes_nothing_in(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    real_commit, heads = workspaces.commit, []

    def commit_then_break(project_root, story_id, message, *args, **kwargs):
        result = real_commit(project_root, story_id, message, *args, **kwargs)
        if not heads:
            heads.append(_git_out(repo, "rev-parse", f"fubala/{story_id}"))
            # something to take in, should the run go on
            (Path(repo) / "moved.txt").write_text("moved\n")
            _commit(repo, "root moves on")
            break_get_url(monkeypatch)
        return result

    with _board(tmp_path, monkeypatch, repo, ScriptedGW()) as (client, sid):
        _spec_gate(client, sid)
        monkeypatch.setattr(workspaces, "commit", commit_then_break)
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})

        # a failed run with unmerged work is parked, never `failed` (finish.py)
        wait_for_condition(
            lambda: client.get(f"/api/v1/stories/{sid}").json()["error"], "the run error"
        )
        current = client.get(f"/api/v1/stories/{sid}").json()
        assert current["status"] == "human_review", current
        assert current["error"] == f"{finish.UNMERGED_FAILED}{GIT_ERROR}"
        assert _git_out(repo, "rev-parse", f"fubala/{sid}") == heads[0]


def test_without_origin_nothing_changes(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)

    assert workspaces.sync_root(repo).kind == "no_remote"
    assert workspaces.ensure_target_remote_ref(repo, "main") == ""
    with _board(tmp_path, monkeypatch, repo, ScriptedGW(), delivery="merge") as (client, sid):
        run_to_human_review(client, sid)


# ---- an unreadable default branch is not "no remote" ---------------------------

BRANCH_ERROR = "cannot read origin's default branch: git failed: timed out"
DEFAULT_BRANCH_READS = (
    ("symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"),
    ("remote", "set-head", "origin", "--auto"),
    ("ls-remote", "--symref", "origin", "HEAD"),
)


def break_default_branch(monkeypatch, error: str = "git failed: timed out") -> list[tuple]:
    """Every read of origin's default branch fails; returns the hits."""
    real, hits = workspaces._git, []

    def fake(root, *args, **kwargs):
        if args in DEFAULT_BRANCH_READS:
            hits.append(args)
            raise workspaces.WorkspaceError(error)
        return real(root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", fake)
    return hits


def test_unreadable_default_branch_raises_from_sync_root(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    hits = break_default_branch(monkeypatch)

    with pytest.raises(workspaces.OriginUnknown, match=BRANCH_ERROR):
        workspaces.sync_root(repo)
    assert DEFAULT_BRANCH_READS[-1] in hits


def test_unreadable_default_branch_error_is_scrubbed(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    header = "Authorization: Basic c2VjcmV0LXRva2Vu"
    env = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": header,
    }
    break_default_branch(monkeypatch, f"git failed: sent {header}")

    with pytest.raises(workspaces.OriginUnknown, match="default branch") as caught:
        workspaces.sync_root(repo, extra_env=env)
    assert header not in str(caught.value)
    assert "c2VjcmV0LXRva2Vu" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_unreadable_default_branch_at_spec_entry_fails_before_the_spec(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    gw = ScriptedGW()

    with _board(tmp_path, monkeypatch, repo, gw) as (client, sid):
        break_default_branch(monkeypatch)
        client.post(f"/api/v1/stories/{sid}/queue")

        current = wait_for_status(client, sid, ("human_review", "failed", "done"))
        assert current["status"] == "failed", current
        assert BRANCH_ERROR in current["error"]
        assert not [p for p in gw.prompts if p.startswith("=== SPEC REQUEST")]


def test_remote_without_a_default_branch_has_its_own_kind_and_note(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    _git_out(bare, "symbolic-ref", "HEAD", "refs/heads/nonexistent")
    message = "remote 'origin' has no default branch; using local HEAD"

    out = workspaces.sync_root(repo)
    assert (out.kind, out.message) == ("no_default_branch", message)

    with _board(tmp_path, monkeypatch, repo, ScriptedGW()) as (client, sid):
        run_to_human_review(client, sid)

        detail = client.get(f"/api/v1/stories/{sid}").json()
        assert f"push-sync: {message}" in [n["warning"] for n in sync_warnings(detail)]


def test_remote_default_ref_stays_empty_on_a_git_failure(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    break_default_branch(monkeypatch)

    assert workspaces._remote_default_ref(Path(repo), "origin") == ""
