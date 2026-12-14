"""Post-merge check: detached checkout of the default branch head."""

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from app import workspaces

PID = "abc123"


def git(cwd, *args, check=True):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    shas = []
    for i in range(3):
        (root / "f.txt").write_text(f"v{i}\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", f"c{i}")
        shas.append(git(root, "rev-parse", "HEAD").stdout.strip())
    return root, shas


def snapshot(root: Path) -> dict:
    return {
        "branches": git(root, "for-each-ref", "refs/heads").stdout,
        "branch_list": git(root, "branch", "--list").stdout,
        "head": git(root, "rev-parse", "HEAD").stdout,
        "status": git(root, "status", "--porcelain").stdout,
        "stage": git(root, "ls-files", "--stage").stdout,
        "index": hashlib.sha256((root / ".git" / "index").read_bytes()).hexdigest(),
    }


def test_detached_checkout_at_older_sha(repo):
    root, shas = repo
    wt = workspaces.create_postmerge_worktree(str(root), PID, shas[0])
    assert wt == workspaces.postmerge_worktree_path(str(root), PID)
    assert git(wt, "rev-parse", "HEAD").stdout.strip() == shas[0]
    assert git(wt, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0
    workspaces.remove_postmerge_worktree(str(root), PID)
    assert not wt.exists()
    workspaces.remove_postmerge_worktree(str(root), PID)  # idempotent


def test_root_untouched(repo):
    root, shas = repo
    (root / "f.txt").write_text("dirty\n")
    (root / "staged.txt").write_text("s\n")
    git(root, "add", "staged.txt")
    before = snapshot(root)
    wt = workspaces.create_postmerge_worktree(str(root), PID, shas[0])
    workspaces.remove_postmerge_worktree(str(root), PID)
    assert not wt.exists()
    assert snapshot(root) == before


def test_stale_unregistered_directory(repo):
    root, shas = repo
    wt = workspaces.postmerge_worktree_path(str(root), PID)
    wt.mkdir(parents=True)
    (wt / "junk.txt").write_text("junk")
    out = workspaces.create_postmerge_worktree(str(root), PID, shas[1])
    assert git(out, "rev-parse", "HEAD").stdout.strip() == shas[1]
    assert not (out / "junk.txt").exists()


def test_stale_registered_missing_directory(repo):
    root, shas = repo
    wt = workspaces.create_postmerge_worktree(str(root), PID, shas[0])
    shutil.rmtree(wt)
    out = workspaces.create_postmerge_worktree(str(root), PID, shas[1])
    assert git(out, "rev-parse", "HEAD").stdout.strip() == shas[1]


def test_invalid_project_id(repo):
    root, shas = repo
    for bad in ("", "../x", "a/b"):
        with pytest.raises(workspaces.WorkspaceError):
            workspaces.create_postmerge_worktree(str(root), bad, shas[0])


class FakeForge:
    def __init__(self, sha=None, exc=None):
        self.sha, self.exc = sha, exc

    def branch_head(self, base_url, repo, token, branch, timeout=None):
        if self.exc:
            raise self.exc
        return self.sha


def test_head_merge_delivery(repo):
    root, shas = repo
    assert workspaces.default_branch_head(str(root), delivery="merge") == shas[-1]
    assert workspaces.default_branch_head(str(root), delivery=None) == shas[-1]


def test_head_push_delivery_fetches(tmp_path, repo):
    root, shas = repo
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(root), str(bare))
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(bare), str(clone))
    (clone / "f.txt").write_text("new\n")
    git(clone, "commit", "-qam", "new")
    git(clone, "push", "-q", "origin", "main")
    new_sha = git(clone, "rev-parse", "HEAD").stdout.strip()
    git(root, "remote", "add", "origin", str(bare))
    assert git(root, "cat-file", "-e", f"{new_sha}^{{commit}}", check=False).returncode != 0
    branches = git(root, "for-each-ref", "refs/heads").stdout
    got = workspaces.default_branch_head(
        str(root), delivery="push", forge=FakeForge(new_sha), base_branch="main"
    )
    assert got == new_sha
    assert git(root, "cat-file", "-e", f"{new_sha}^{{commit}}").returncode == 0
    assert git(root, "for-each-ref", "refs/heads").stdout == branches


def test_head_unreadable_returns_none(tmp_path, repo):
    root, _ = repo
    assert workspaces.default_branch_head(str(root), delivery="push", forge=FakeForge()) is None
    boom = FakeForge(exc=RuntimeError("boom"))
    assert workspaces.default_branch_head(str(root), delivery="push", forge=boom) is None
    assert workspaces.default_branch_head(str(tmp_path / "nope"), delivery="merge") is None
    # forge sha that cannot be fetched
    git(root, "remote", "add", "origin", str(tmp_path / "missing.git"))
    unknown = FakeForge("f" * 40)
    assert workspaces.default_branch_head(str(root), delivery="push", forge=unknown) is None


def test_head_push_fetch_ok_but_sha_not_in_history(tmp_path, repo):
    root, _ = repo
    bare = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(root), str(bare))
    git(root, "remote", "add", "origin", str(bare))
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    (other / "g.txt").write_text("x\n")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "foreign")
    foreign = git(other, "rev-parse", "HEAD").stdout.strip()
    before = snapshot(root)
    refs = git(root, "for-each-ref").stdout
    got = workspaces.default_branch_head(
        str(root), delivery="push", forge=FakeForge(foreign), base_branch="main"
    )
    assert got is None
    assert git(root, "cat-file", "-e", f"{foreign}^{{commit}}", check=False).returncode != 0
    assert not workspaces.postmerge_worktree_path(str(root), PID).exists()
    assert snapshot(root) == before
    assert git(root, "for-each-ref", "refs/heads").stdout == before["branches"]
    assert "refs/heads/" not in git(root, "for-each-ref", "refs/remotes").stdout
    assert refs.count("refs/heads") == 1
