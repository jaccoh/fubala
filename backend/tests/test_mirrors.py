"""Bare mirrors: pins survive force-push + gc, credentials stay in the child."""

import logging
import os
import subprocess
from pathlib import Path

import pytest

from app import mirrors, secretbox
from app.models import Repo, RepoCredKind, RepoStatus
from app.workspaces import WorkspaceError

TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def sh(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(path, name):
    (path / name).write_text(name)
    sh(path, "add", "-A")
    sh(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
    return sh(path, "rev-parse", "HEAD")


@pytest.fixture
def remote(tmp_path):
    path = tmp_path / "remote"
    path.mkdir()
    sh(path, "init", "-q", "-b", "main")
    sh(path, "config", "receive.denyCurrentBranch", "ignore")
    commit(path, "one")
    return path


@pytest.fixture
def repo(remote, tmp_path, monkeypatch):
    monkeypatch.setattr("app.runner.config_data_dir", lambda: tmp_path / "data")
    return Repo(name="r", clone_url=f"file://{remote}", default_branch="main")


def test_pin_survives_force_push_and_gc(repo, remote):
    old = commit(remote, "two")
    mirrors.fetch(repo)
    assert mirrors.pin(repo, "s1") == old
    sh(remote, "reset", "-q", "--hard", "HEAD~1")
    new = commit(remote, "three")
    mirrors.fetch(repo)
    path = mirrors.mirror_path(repo)
    sh(path, "reflog", "expire", "--expire=now", "--all")
    sh(path, "gc", "--prune=now", "-q")
    assert sh(path, "rev-parse", "refs/fubala/pins/s1") == old
    sh(path, "cat-file", "-e", old)
    assert sh(path, "rev-parse", "refs/heads/main") == new
    mirrors.unpin(repo, "s1")
    mirrors.unpin(repo, "s1")


def test_deleted_default_branch(repo, remote):
    sh(remote, "branch", "other")
    sha = mirrors.pin(repo, "s1")
    mirrors.fetch(repo)
    sh(remote, "checkout", "-q", "other")
    sh(remote, "branch", "-D", "main")
    mirrors.fetch(repo)
    assert repo.status == "default_branch_missing"
    with pytest.raises(WorkspaceError, match="main"):
        mirrors.pin(repo, "s2")
    assert sh(mirrors.mirror_path(repo), "rev-parse", "refs/fubala/pins/s1") == sha
    sh(remote, "branch", "main", "other")
    mirrors.fetch(repo)
    assert repo.status == RepoStatus.ACTIVE


def _token_repo(repo):
    repo.cred_kind = RepoCredKind.TOKEN
    repo.cred_blob = secretbox.encrypt(TOKEN)
    return repo


def test_token_never_in_env_or_argv_and_tmp_removed(repo, monkeypatch):
    _token_repo(repo)
    real = subprocess.run
    calls = []

    def spy(argv, **kw):
        env = kw["env"]
        calls.append((argv, env, Path(env["GIT_ASKPASS"]).parent if "GIT_ASKPASS" in env else None))
        if "GIT_ASKPASS" in env:
            assert Path(env["GIT_ASKPASS"]).stat().st_mode & 0o777 == 0o700
        return real(argv, **kw)

    monkeypatch.setattr(subprocess, "run", spy)
    mirrors.fetch(repo)
    mirrors.pin(repo, "s1")
    assert calls
    for argv, env, _ in calls:
        assert TOKEN not in " ".join(argv)
        assert all(TOKEN not in v for v in env.values())
        assert argv[:3] == ["git", "-c", "credential.helper="]
    authed = [c for c in calls if c[2] is not None]
    assert authed
    assert all(not d.exists() for _, _, d in authed)
    unauth = [c for c in calls if c[2] is None]
    assert unauth
    for _, env, _ in unauth:
        assert "GIT_ASKPASS" not in env and "GIT_SSH_COMMAND" not in env


def test_error_is_scrubbed(repo, monkeypatch, caplog):
    _token_repo(repo)

    def fail(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", f"fatal: bad {TOKEN} here")

    monkeypatch.setattr(subprocess, "run", fail)
    with caplog.at_level(logging.DEBUG), pytest.raises(WorkspaceError) as exc:
        mirrors.fetch(repo)
    assert TOKEN not in str(exc.value)
    assert TOKEN not in caplog.text
    assert "[REDACTED]" in str(exc.value)


def test_failed_clone_leaves_no_mirror(repo, tmp_path):
    repo.clone_url = f"file://{tmp_path}/missing"
    with pytest.raises(WorkspaceError):
        mirrors.ensure(repo)
    assert not mirrors.mirror_path(repo).exists()
    assert not any(p.name.startswith(".") for p in mirrors.mirror_path(repo).parent.iterdir())


GITEA_URLS = ["https://git.test/o/r.git", "http://gitea.test:3000/o/r.git"]


def _gitea_env(monkeypatch):
    monkeypatch.setenv("GIT_PUBLIC_HOST", "git.test")
    monkeypatch.setenv("GIT_INTERNAL_URL", "http://gitea.test:3000")


@pytest.mark.parametrize(
    ("kind", "url", "reset"),
    [
        (RepoCredKind.NONE, GITEA_URLS[0], False),
        (RepoCredKind.NONE, GITEA_URLS[1], False),
        (RepoCredKind.TOKEN, GITEA_URLS[0], True),
        (RepoCredKind.TOKEN, GITEA_URLS[1], True),
        (RepoCredKind.SSH, GITEA_URLS[0], True),
        (RepoCredKind.SSH, GITEA_URLS[1], True),
        (RepoCredKind.NONE, "https://github.com/o/r.git", True),
    ],
)
def test_git_argv_reset(monkeypatch, kind, url, reset):
    _gitea_env(monkeypatch)
    repo = Repo(name="r", clone_url=url, cred_kind=kind)
    argv = mirrors._git_argv(repo, ["fetch"])
    assert ("credential.helper=" in argv) is reset
    assert argv[-1] == "fetch"


def test_git_argv_reset_without_env(monkeypatch):
    monkeypatch.delenv("GIT_PUBLIC_HOST", raising=False)
    monkeypatch.delenv("GIT_INTERNAL_URL", raising=False)
    repo = Repo(name="r", clone_url=GITEA_URLS[0], cred_kind=RepoCredKind.NONE)
    assert "credential.helper=" in mirrors._git_argv(repo, ["fetch"])


@pytest.mark.parametrize(
    ("kind", "url", "called"),
    [
        (RepoCredKind.NONE, GITEA_URLS[0], True),
        (RepoCredKind.NONE, GITEA_URLS[1], True),
        (RepoCredKind.TOKEN, GITEA_URLS[0], False),
        (RepoCredKind.SSH, GITEA_URLS[1], False),
        (RepoCredKind.NONE, "https://github.com/o/r.git", False),
    ],
)
def test_scoped_helper_resolution(monkeypatch, tmp_path, kind, url, called):
    _gitea_env(monkeypatch)
    marker = tmp_path / "marker"
    helper = tmp_path / "helper.sh"
    helper.write_text(f"#!/bin/sh\necho called >> {marker}\necho username=u\necho password=p\n")
    helper.chmod(0o700)
    cfg = tmp_path / "gitconfig"
    cfg.write_text(
        f'[credential "http://gitea.test:3000"]\n\thelper = {helper}\n'
        f'[credential "https://git.test"]\n\thelper = {helper}\n'
    )
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_ASKPASS", "SSH_ASKPASS")}
    env.update(GIT_CONFIG_GLOBAL=str(cfg), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    repo = Repo(name="r", clone_url=url, cred_kind=kind)
    proc = subprocess.run(
        mirrors._git_argv(repo, ["credential", "fill"]),
        input=f"url={url}\n\n",
        env=env,
        capture_output=True,
        text=True,
    )
    if called:
        assert proc.returncode == 0
        assert "password=p" in proc.stdout
        assert marker.exists()
    else:
        assert "password=p" not in proc.stdout
        assert not marker.exists()
