"""Story repo refs: repo:<name> pinned at one SHA, read-only, no .git."""

import json
import subprocess

import pytest
from sqlmodel import Session

from app import mirrors, refs, settings_store
from app.models import Repo, Story, StoryStatus


def sh(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(path, name, text=None):
    (path / name).write_text(text or name)
    sh(path, "add", "-A")
    sh(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", name)
    return sh(path, "rev-parse", "HEAD")


@pytest.fixture
def world(client, tmp_path, monkeypatch):
    monkeypatch.setattr("app.runner.config_data_dir", lambda: tmp_path / "data")
    monkeypatch.setattr(refs, "refs_base", lambda: tmp_path / "data" / "refs")
    remote = tmp_path / "remote"
    remote.mkdir()
    sh(remote, "init", "-q", "-b", "main")
    first = commit(remote, "one.txt")
    with Session(client.app.state.engine) as db:
        row = Repo(name="x", clone_url=f"file://{remote}")
        db.add(row)
        db.commit()
        rid = row.id
    sid = client.post("/api/v1/stories", json={"title": "s", "refs": ["repo:x"]}).json()["id"]
    return client, remote, rid, sid, first


def _repo(client, rid):
    with Session(client.app.state.engine) as db:
        return db.get(Repo, rid)


def test_pinned_sha_is_reused_and_returned(world):
    client, remote, rid, sid, first = world
    engine = client.app.state.engine
    directory, manifest = refs.stage(engine, sid, ["repo:x"])
    assert (directory / "repo/x/one.txt").read_text() == "one.txt"
    assert manifest == [{"ref": "repo:x", "path": "repo/x", "sha": first}]
    assert not list(directory.rglob(".git"))
    assert client.get(f"/api/v1/stories/{sid}").json()["repo_pins"] == {"x": first}
    refs.cleanup(sid, engine)
    commit(remote, "two.txt")
    mirrors.fetch(_repo(client, rid))
    directory, manifest = refs.stage(engine, sid, ["repo:x"])
    assert manifest == [{"ref": "repo:x", "path": "repo/x", "sha": first}]
    assert client.get(f"/api/v1/stories/{sid}").json()["repo_pins"] == {"x": first}
    assert (directory / "repo/x/one.txt").read_text() == "one.txt"
    assert not (directory / "repo/x/two.txt").exists()
    assert f"x @ {first} :" in refs.prompt_block(directory, manifest)




def test_size_cap(world):
    client, _, _, sid, _ = world
    settings_store.save_settings(client.app.state.engine, {"repo_ref_max_mb": 0})
    with pytest.raises(refs.RefError, match="repo:x.*repo_ref_max_mb"):
        refs.stage(client.app.state.engine, sid, ["repo:x"])


def test_validate_unknown_repo(world):
    client, *_ = world
    with Session(client.app.state.engine) as db:
        with pytest.raises(refs.RefError, match="unknown repo"):
            refs.validate(db, None, ["repo:nope"])
        assert refs.validate(db, None, ["repo:x@main"]) == ["repo:x@main"]
    with pytest.raises(refs.RefError):
        refs.parse("repo:x@")


def test_cleanup_unpins(world):
    client, _, rid, sid, _ = world
    engine = client.app.state.engine
    refs.stage(engine, sid, ["repo:x"])
    mirror = mirrors.mirror_path(_repo(client, rid))
    assert sh(mirror, "rev-parse", f"refs/fubala/pins/{sid}")
    refs.cleanup(sid, engine)
    out = subprocess.run(
        ["git", "rev-parse", "--verify", f"refs/fubala/pins/{sid}"], cwd=mirror,
        capture_output=True,
    )
    assert out.returncode != 0


def test_delete_blocked_while_unfinished(world):
    client, _, rid, sid, _ = world
    res = client.delete(f"/api/v1/repos/{rid}")
    assert res.status_code == 409 and sid in res.json()["detail"]
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.status = StoryStatus.DONE
        db.add(story)
        db.commit()
    assert client.delete(f"/api/v1/repos/{rid}").status_code == 204


def _project_story(client, tmp_path, **extra):
    """A project (optionally with extra fields) and a ref-less story in it."""
    root = tmp_path / "proj"
    root.mkdir(exist_ok=True)
    res = client.post("/api/v1/projects", json={"name": "p", "root": str(root), **extra})
    assert res.status_code in (200, 201), res.text
    project = res.json()
    sid = client.post("/api/v1/stories", json={"title": "q"}).json()["id"]
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.project_id = project["id"]
        db.add(story)
        db.commit()
    return project, sid


def test_project_extra_repo_is_staged_and_removal_keeps_pin(world, tmp_path):
    client, _, rid, _, first = world
    engine = client.app.state.engine
    project, sid = _project_story(client, tmp_path, extra_repo_ids=[rid])
    assert project["extra_repo_ids"] == [rid]
    _, manifest = refs.stage(engine, sid, [])
    assert [m["ref"] for m in manifest] == ["repo:x"]
    assert client.get(f"/api/v1/stories/{sid}").json()["repo_pins"] == {"x": first}
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"extra_repo_ids": []})
    assert res.status_code == 200 and res.json()["extra_repo_ids"] == []
    _, manifest = refs.stage(engine, sid, [])
    assert manifest == []
    assert client.get(f"/api/v1/stories/{sid}").json()["repo_pins"] == {"x": first}


def test_project_extra_repo_not_duplicated(world, tmp_path):
    client, _, rid, _, _ = world
    _, sid = _project_story(client, tmp_path, extra_repo_ids=[rid, rid])
    _, manifest = refs.stage(client.app.state.engine, sid, ["repo:x"])
    assert [m["ref"] for m in manifest] == ["repo:x"]
    _, manifest = refs.stage(client.app.state.engine, sid, ["repo:x@main"])
    assert [m["ref"] for m in manifest] == ["repo:x@main"]


def test_project_payload_without_field_and_unknown_id(world, tmp_path):
    client, _, rid, _, _ = world
    project, _ = _project_story(client, tmp_path)
    assert project["extra_repo_ids"] == []
    pid = project["id"]
    url = f"/api/v1/projects/{pid}"
    assert client.patch(url, json={"extra_repo_ids": [rid]}).status_code == 200
    res = client.patch(url, json={"name": "renamed"})
    assert res.status_code == 200 and res.json()["extra_repo_ids"] == [rid]
    assert client.patch(url, json={"extra_repo_ids": ["nope"]}).status_code == 422
    root = str(tmp_path / "proj")
    body = {"name": "p2", "root": root, "extra_repo_ids": ["nope"]}
    res = client.post("/api/v1/projects", json=body)
    assert res.status_code == 422 and "nope" in res.text


def test_delete_blocked_by_project_listing(world, tmp_path):
    client, _, rid, sid, _ = world
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.status = StoryStatus.DONE
        db.add(story)
        db.commit()
    project, _ = _project_story(client, tmp_path, extra_repo_ids=[rid])
    res = client.delete(f"/api/v1/repos/{rid}")
    assert res.status_code == 409 and project["id"] in res.json()["detail"]
    client.patch(f"/api/v1/projects/{project['id']}", json={"extra_repo_ids": []})
    assert client.delete(f"/api/v1/repos/{rid}").status_code == 204


def test_missing_project_repo_is_skipped_with_warning(world, tmp_path, caplog):
    client, _, _, _, _ = world
    project, sid = _project_story(client, tmp_path)
    from app.models import Project

    with Session(client.app.state.engine) as db:
        row = db.get(Project, project["id"])
        row.extra_repo_ids = json.dumps(["gone"])
        db.add(row)
        db.commit()
    with caplog.at_level("WARNING", logger="app.refs"):
        _, manifest = refs.stage(client.app.state.engine, sid, [])
    assert manifest == []
    assert "gone" in caplog.text
