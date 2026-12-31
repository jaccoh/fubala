"""Primary repo credentials in workspaces.push / sync_root: per-call env only.

A file:// remote ignores askpass, so these prove the wiring (argv, env, cleanup),
not authentication against a real server."""

import os
import subprocess
from pathlib import Path

import pytest

from app import procs, runner, secretbox, workspaces
from app.models import Repo, RepoCredKind
from app.workspaces import WorkspaceError

TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _init_project(tmp_path) -> tuple[str, str]:
    root = tmp_path / "project"
    root.mkdir()
    (root / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=root,
        check=True,
    )
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "-C", str(root), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "push", "-q", "origin", "HEAD:refs/heads/main"], check=True
    )
    return str(root), str(bare)


def _repo(bare: str, *, kind=RepoCredKind.NONE, write_allowed=True) -> Repo:
    repo = Repo(name="r", clone_url=f"file://{bare}", default_branch="main")
    repo.cred_kind = kind
    repo.write_allowed = write_allowed
    if kind == RepoCredKind.TOKEN:
        repo.cred_blob = secretbox.encrypt(TOKEN)
    return repo


def _remote_branches(bare: str) -> str:
    return subprocess.run(
        ["git", "-C", bare, "branch", "--list", "fubala/*"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def spy(monkeypatch):
    calls: list[tuple[list[str], dict]] = []
    real = subprocess.run

    def run(argv, *a, **kw):
        env = kw.get("env")
        calls.append((list(argv), dict(env) if env else {}))
        return real(argv, *a, **kw)

    monkeypatch.setattr(workspaces.subprocess, "run", run)
    return calls


def _remote_calls(calls, verb):
    return [(argv, env) for argv, env in calls if verb in argv]


def _new_story(root: str, sid: str):
    wt, _base, _new = workspaces.create(root, sid)
    (wt / "feature.py").write_text("VALUE = 1\n")


def test_token_repo_push_uses_askpass_and_cleans_up(tmp_path, spy):
    root, bare = _init_project(tmp_path)
    _new_story(root, "s1")
    repo = _repo(bare, kind=RepoCredKind.TOKEN)

    sha = workspaces.push(root, "s1", repo=repo)

    assert "fubala/s1" in _remote_branches(bare)
    assert sha
    (argv, env), = _remote_calls(spy, "--force")
    assert "credential.helper=" in argv
    assert argv.index("-c") < argv.index("push")
    assert "GIT_ASKPASS" in env
    assert TOKEN not in " ".join(argv)
    assert all(TOKEN not in v for v in env.values())
    assert not Path(env["GIT_ASKPASS"]).parent.exists()


def test_read_only_repo_refuses_before_commit(tmp_path):
    root, bare = _init_project(tmp_path)
    _new_story(root, "s1")
    before = subprocess.run(
        ["git", "-C", root, "rev-parse", "fubala/s1"], capture_output=True, text=True
    ).stdout

    with pytest.raises(WorkspaceError, match="read-only"):
        workspaces.push(root, "s1", repo=_repo(bare, kind=RepoCredKind.TOKEN, write_allowed=False))

    assert _remote_branches(bare) == ""
    after = subprocess.run(
        ["git", "-C", root, "rev-parse", "fubala/s1"], capture_output=True, text=True
    ).stdout
    assert before == after


def test_token_repo_sync_root_fetches_with_askpass(tmp_path, spy):
    root, bare = _init_project(tmp_path)
    repo = _repo(bare, kind=RepoCredKind.TOKEN)

    outcome = workspaces.sync_root(root, repo=repo)

    assert outcome.kind in ("ff", "up_to_date")
    (argv, env), = _remote_calls(spy, "fetch")
    assert "credential.helper=" in argv
    assert "GIT_ASKPASS" in env
    assert not Path(env["GIT_ASKPASS"]).parent.exists()


def test_unreadable_creds_make_sync_root_fetch_failed(tmp_path):
    root, bare = _init_project(tmp_path)
    repo = _repo(bare, kind=RepoCredKind.TOKEN)
    repo.cred_blob = "garbage"

    assert workspaces.sync_root(root, repo=repo).kind == "fetch_failed"


def test_credentials_never_reach_scrubbed_or_verify_env(tmp_path, monkeypatch):
    root, bare = _init_project(tmp_path)
    _new_story(root, "s1")
    workspaces.push(root, "s1", repo=_repo(bare, kind=RepoCredKind.TOKEN))

    banned = ("GIT_ASKPASS", "SSH_ASKPASS", "GIT_SSH_COMMAND")
    scrubbed = workspaces.scrub_child_env({**os.environ})
    assert not any(k in scrubbed for k in banned)

    seen: dict = {}

    def fake_run(self, command, cwd, env, timeout):
        seen["env"] = env
        return 0, ""

    monkeypatch.setattr(procs.LocalExecutor, "run", fake_run)
    runner._run_verify_command(tmp_path, "true", 5, project_root=root, allow_local=True)
    for env in (scrubbed, seen["env"]):
        assert not any(k in env for k in banned)
        assert all(TOKEN not in v for v in env.values())


@pytest.mark.parametrize("kind", [None, RepoCredKind.NONE])
def test_no_credentials_means_plain_push(tmp_path, spy, kind):
    root, bare = _init_project(tmp_path)
    _new_story(root, "s1")
    repo = None if kind is None else _repo(bare, kind=kind)

    workspaces.push(root, "s1", repo=repo)

    (argv, env), = _remote_calls(spy, "--force")
    assert "credential.helper=" not in argv
    assert "GIT_ASKPASS" not in env
    assert "fubala/s1" in _remote_branches(bare)
