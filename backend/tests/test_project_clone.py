"""create_project clones a missing root from the repo's mirror; an existing root is untouched."""

import subprocess

import pytest
from sqlmodel import Session, select

from app import mirrors, secretbox, workspaces
from app.models import Project, Repo, RepoCredKind

TOKEN = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def sh(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    path = tmp_path / "remote"
    path.mkdir()
    sh(path, "init", "-q", "-b", "trunk")
    (path / "one").write_text("one")
    sh(path, "add", "-A")
    sh(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "one")
    sh(path, "branch", "other")
    return path


def add_repo(client, **kw) -> Repo:
    repo = Repo(name=kw.pop("name", "r"), **kw)
    with Session(client.app.state.engine) as db:
        db.add(repo)
        db.commit()
        db.refresh(repo)
        db.expunge(repo)
    return repo


def rows(client, model):
    with Session(client.app.state.engine) as db:
        return db.exec(select(model)).all()


def test_missing_root_is_cloned(client, remote, tmp_path):
    repo = add_repo(client, clone_url=f"file://{remote}", default_branch="trunk")
    root = tmp_path / "projects" / "p1"
    r = client.post("/api/v1/projects", json={"name": "p1", "root": str(root), "repo_id": repo.id})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["root_exists"] is True
    assert body["checkout_sha"] == sh(remote, "rev-parse", "trunk")
    assert len(body["checkout_sha"]) == 40
    assert sh(root, "remote", "get-url", "origin") == f"file://{remote}"
    assert sh(root, "symbolic-ref", "refs/remotes/origin/HEAD") == "refs/remotes/origin/trunk"
    assert sh(root, "rev-parse", "--abbrev-ref", "HEAD") == "trunk"
    assert [p.name for p in root.parent.iterdir()] == ["p1"]
    with Session(client.app.state.engine) as db:
        assert db.get(Project, body["id"]).primary_repo_id == repo.id
    path, base, created = workspaces.create(str(root), "s1")
    assert created and path.exists() and base == body["checkout_sha"]


def test_clone_url_registers_repo_with_mirror_default_branch(client, remote, tmp_path):
    root = tmp_path / "p2"
    url = f"file://{remote}"
    # file:// is refused by the URL rule: resolve and clone below the HTTP layer
    from app.routers import projects

    payload = projects.ProjectCreate(name="p2", root=str(root))
    payload.clone_url = url
    repo, new = projects._resolve_repo(client.app.state.engine, payload, str(root.resolve()))
    assert new and repo.name == "p2" and repo.write_allowed
    sha = mirrors.checkout_root(repo, root, detect_branch=True)
    assert repo.default_branch == "trunk"
    assert sha == sh(remote, "rev-parse", "trunk")


def test_existing_root_untouched(client, remote, tmp_path, monkeypatch):
    repo = add_repo(client, clone_url=f"file://{remote}", default_branch="trunk")
    root = tmp_path / "existing"
    root.mkdir()
    marker = root / "marker"
    marker.write_text("x")
    before = (sorted(p.name for p in root.iterdir()), marker.stat().st_mtime_ns)
    calls = []
    monkeypatch.setattr(mirrors, "_git", lambda *a, **k: calls.append(a))
    r = client.post(
        "/api/v1/projects", json={"name": "ex", "root": str(root), "repo_id": repo.id}
    )
    assert r.status_code == 201, r.text
    assert r.json()["checkout_sha"] is None
    assert r.json()["root_exists"] is True
    assert (sorted(p.name for p in root.iterdir()), marker.stat().st_mtime_ns) == before
    assert calls == []
    assert not mirrors.mirror_path(repo).exists()


def _assert_clean(client, root):
    assert not root.exists()
    assert not root.parent.exists() or list(root.parent.iterdir()) == []
    assert rows(client, Project) == []


def test_bad_url_registered_repo(client, tmp_path):
    repo = add_repo(client, clone_url="file:///nonexistent", default_branch="main")
    root = tmp_path / "bad" / "p"
    r = client.post("/api/v1/projects", json={"name": "b", "root": str(root), "repo_id": repo.id})
    assert r.status_code == 422
    assert "git clone failed" in r.json()["detail"]
    assert "nonexistent" in r.json()["detail"]
    _assert_clean(client, root)


def test_bad_url_on_the_fly_leaves_no_repo(client, tmp_path):
    root = tmp_path / "bad" / "p"
    r = client.post(
        "/api/v1/projects",
        json={"name": "b", "root": str(root), "clone_url": "https://127.0.0.1:1/x.git"},
    )
    assert r.status_code == 422
    assert "git clone failed" in r.json()["detail"]
    _assert_clean(client, root)
    assert rows(client, Repo) == []
    mirror_dir = tmp_path / "mirrors"
    assert not mirror_dir.exists() or list(mirror_dir.iterdir()) == []


def test_token_not_in_error(client, tmp_path, monkeypatch):
    repo = add_repo(
        client,
        clone_url="https://127.0.0.1:1/x.git",
        cred_kind=RepoCredKind.TOKEN,
        cred_blob=secretbox.encrypt(TOKEN),
    )

    def fail(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", f"fatal: bad {TOKEN} here")

    monkeypatch.setattr(mirrors.subprocess, "run", fail)
    root = tmp_path / "tok"
    r = client.post("/api/v1/projects", json={"name": "t", "root": str(root), "repo_id": repo.id})
    assert r.status_code == 422
    assert TOKEN not in r.text
    assert "[REDACTED]" in r.json()["detail"]
    assert not root.exists()


def test_validation(client, tmp_path):
    root = str(tmp_path / "v")
    both = {"name": "v", "root": root, "repo_id": "x", "clone_url": "https://h/x.git"}
    assert client.post("/api/v1/projects", json=both).status_code == 422
    bad = {"name": "v", "root": root, "clone_url": "http://h/x.git"}
    assert client.post("/api/v1/projects", json=bad).status_code == 422
    unknown = {"name": "v", "root": root, "repo_id": "nope"}
    r = client.post("/api/v1/projects", json=unknown)
    assert r.status_code == 422 and "unknown repo id" in r.json()["detail"]
    assert rows(client, Project) == []
