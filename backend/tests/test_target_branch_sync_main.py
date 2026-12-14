"""Prototype branches: POST /epics/{id}/sync-main merges the default tip into <t>."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_delivery_push import init_remote, init_repo

from app.db import init_db
from app.main import create_app
from app.models import Epic, EpicEvent, EpicProject, Project, Repo, Story
from app.settings_store import set_api_token
from app.target_branch import story_target_branch

TARGET = "proto/x"


def _git(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit(repo: str, name: str, text: str, msg: str) -> None:
    (Path(repo) / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)


def _seed(engine, repo: str, target: str | None = TARGET, delivery: str = "merge") -> None:
    with Session(engine) as db:
        db.add(Project(id="p1", name="p", root=repo, delivery=delivery))
        db.add(Epic(id="e1", title="e", target_branch=target))
        db.add(EpicProject(epic_id="e1", project_id="p1", rank=0))
        db.commit()


def _link_extra(engine, write_allowed: bool) -> None:
    with Session(engine) as db:
        extra = Repo(name="extra-w", clone_url="x", write_allowed=write_allowed)
        db.add(extra)
        db.commit()
        db.refresh(extra)
        db.get(Project, "p1").extra_repo_ids = json.dumps([extra.id])
        db.commit()


def _events(engine, kind: str) -> list[dict]:
    with Session(engine) as db:
        rows = db.exec(select(EpicEvent).where(EpicEvent.kind == kind)).all()
    return [json.loads(r.data) for r in rows]


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "s.db"))
    return TestClient(create_app())


def test_clean_sync_brings_the_default_tip_into_the_target(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    _commit(repo, "main.txt", "m\n", "main work")
    head = _git(repo, "rev-parse", "HEAD")
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        r = c.post("/api/v1/epics/e1/sync-main")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "merged" and body["target_branch"] == TARGET
        _git(repo, "merge-base", "--is-ancestor", head, TARGET)
        assert body["sha"] == _git(repo, "rev-parse", TARGET)
        assert _git(repo, "rev-parse", "HEAD") == head
        events = _events(c.app.state.engine, "sync_main")
        assert events and events[0]["default_sha"] == head
        again = c.post("/api/v1/epics/e1/sync-main").json()
        assert again["status"] == "up_to_date" and again["sha"] == body["sha"]


def test_conflicting_sync_is_aborted_and_leaves_the_branch(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", TARGET)
    _commit(repo, "README.md", "proto\n", "proto edit")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "README.md", "main\n", "main edit")
    before = _git(repo, "rev-parse", TARGET)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        r = c.post("/api/v1/epics/e1/sync-main")
        assert r.status_code == 409
        assert "README.md" in r.json()["detail"]
        assert _git(repo, "rev-parse", TARGET) == before
        wt = str(Path(repo) / ".fubala-worktrees" / "_target" / TARGET)
        assert _git(wt, "status", "--porcelain") == ""
        assert _events(c.app.state.engine, "sync_main_conflict")[0]["files"] == ["README.md"]
        with Session(c.app.state.engine) as db:
            assert db.exec(select(Story)).all() == []


def test_conflict_files_a_story_when_asked(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", TARGET)
    _commit(repo, "README.md", "proto\n", "proto edit")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "README.md", "main\n", "main edit")
    before = _git(repo, "rev-parse", TARGET)
    main_head = _git(repo, "rev-parse", "HEAD")
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        r = c.post("/api/v1/epics/e1/sync-main", json={"on_conflict": "story", "by": "owner"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "conflict_story" and body["files"] == ["README.md"]
        assert body["sha"] == before and body["default_sha"] == main_head
        with Session(c.app.state.engine) as db:
            story = db.get(Story, body["story_id"])
            assert story.epic_id == "e1" and story.project_id == "p1"
            assert "README.md" in story.description
            assert main_head in story.description and before in story.description
            assert story_target_branch(db, story) == TARGET
        assert _git(repo, "rev-parse", TARGET) == before
        wt = str(Path(repo) / ".fubala-worktrees" / "_target" / TARGET)
        assert _git(wt, "status", "--porcelain") == ""
        again = c.post("/api/v1/epics/e1/sync-main", json={"on_conflict": "story"}).json()
        assert again["story_id"] == body["story_id"] and again["existing"] is True
        with Session(c.app.state.engine) as db:
            assert len(db.exec(select(Story)).all()) == 1


def test_missing_target_branch_ref_is_409(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        r = c.post("/api/v1/epics/e1/sync-main")
        assert r.status_code == 409 and "does not exist yet" in r.json()["detail"]
        assert c.post("/api/v1/epics/nope/sync-main").status_code == 404


def test_epic_without_target_is_409(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, target=None)
        assert c.post("/api/v1/epics/e1/sync-main").status_code == 409


def test_agent_is_forbidden(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "a.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    _seed(app.state.engine, repo)
    with TestClient(app) as c:
        agent = {"Authorization": "Bearer fubal_legacy"}
        r = c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"}, headers=agent)
        human = {"Authorization": f"Bearer {r.json()['token']}"}
        assert c.post("/api/v1/epics/e1/sync-main", headers=agent).status_code == 403
        assert c.post("/api/v1/epics/e1/sync-main", headers=human).status_code == 409


def test_push_delivery_pushes_the_merge(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{TARGET}")
    _git(repo, "fetch", "-q", "origin")
    _commit(repo, "main.txt", "m\n", "main work")
    _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
    head = _git(repo, "rev-parse", "HEAD")
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, delivery="push")
        r = c.post("/api/v1/epics/e1/sync-main")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "merged"
        _git(bare, "merge-base", "--is-ancestor", head, TARGET)
        assert _git(bare, "rev-parse", TARGET) == r.json()["sha"]
        assert _git(repo, "rev-parse", "HEAD") == head


def test_writable_extra_repo_is_409(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    _commit(repo, "main.txt", "m\n", "main work")
    before = _git(repo, "rev-parse", TARGET)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        _link_extra(c.app.state.engine, True)
        r = c.post("/api/v1/epics/e1/sync-main")
        assert r.status_code == 409
        assert r.json()["detail"] == (
            "prototype branches do not support writable extra repos (extra-w)"
        )
        assert _git(repo, "rev-parse", TARGET) == before
        assert _events(c.app.state.engine, "sync_main") == []
        assert _events(c.app.state.engine, "sync_main_conflict") == []
        assert not (Path(repo) / ".fubala-worktrees" / "_target").exists()


def test_read_only_extra_repo_passes_the_guard(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    _commit(repo, "main.txt", "m\n", "main work")
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        _link_extra(c.app.state.engine, False)
        r = c.post("/api/v1/epics/e1/sync-main")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "merged"
