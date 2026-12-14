"""Prototype branches: POST /epics/{id}/abandon closes a prototype epic in one action."""

from __future__ import annotations

import json
import subprocess

from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_delivery_push import init_remote, init_repo
from test_target_branch_sync_main import _client, _events, _git

from app import train
from app.db import init_db
from app.main import create_app
from app.models import (
    Epic,
    EpicEvent,
    EpicProject,
    Project,
    Repo,
    Story,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
)
from app.settings_store import set_api_token

TARGET = "proto/x"


def _seed(engine, repo: str, target: str | None = TARGET, delivery: str = "merge") -> None:
    with Session(engine) as db:
        db.add(Project(id="p1", name="p", root=repo, delivery=delivery))
        db.add(Epic(id="e1", title="e", target_branch=target))
        db.add(EpicProject(epic_id="e1", project_id="p1", rank=0))
        for sid, status in (
            ("s-backlog", StoryStatus.BACKLOG),
            ("s-queued", StoryStatus.QUEUED),
            ("s-landing", StoryStatus.LANDING),
            ("s-done", StoryStatus.DONE),
        ):
            db.add(
                Story(
                    id=sid,
                    title=sid,
                    status=status,
                    epic_id="e1",
                    project_id="p1",
                    train_batch_id="b1" if sid == "s-landing" else None,
                )
            )
        db.add(
            TrainBatch(
                id="b1",
                project_id="p1",
                state=TrainBatchState.FORMING,
                story_ids=json.dumps(["s-landing"]),
                target_branch=target,
            )
        )
        db.commit()


def _link_extra(engine, write_allowed: bool) -> None:
    with Session(engine) as db:
        extra = Repo(name="extra-w", clone_url="x", write_allowed=write_allowed)
        db.add(extra)
        db.commit()
        db.refresh(extra)
        db.get(Project, "p1").extra_repo_ids = json.dumps([extra.id])
        db.commit()


def _check(c, tip: str):
    engine = c.app.state.engine
    with Session(engine) as db:
        st = {s.id: s.status for s in db.exec(select(Story)).all()}
        assert st["s-backlog"] == st["s-queued"] == st["s-landing"] == StoryStatus.SUPERSEDED
        assert st["s-done"] == StoryStatus.DONE
        assert db.get(TrainBatch, "b1").state == TrainBatchState.RED
        assert db.get(Epic, "e1").status == "archived"
    ev = _events(engine, "abandoned")
    assert len(ev) == 1
    assert ev[0]["deleted"] == [{"project_id": "p1", "tip_sha": tip}]
    assert set(ev[0]["stories"]) == {"s-backlog", "s-queued", "s-landing"}


def test_merge_delivery_abandon(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    tip = _git(repo, "rev-parse", TARGET)
    retired = []
    monkeypatch.setattr(train, "_retire", lambda *a, **k: retired.append((a, k)))
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "abandoned"
        _check(c, tip)
        assert len(retired) == 1 and retired[0][1].get("close") is True
        assert subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "--quiet", TARGET]
        ).returncode != 0
        again = c.post("/api/v1/epics/e1/abandon")
        assert again.json()["status"] == "noop"
        assert len(_events(c.app.state.engine, "abandoned")) == 1


def test_push_delivery_abandon(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{TARGET}")
    _git(repo, "fetch", "-q", "origin")
    tip = _git(repo, "rev-parse", f"origin/{TARGET}")
    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, delivery="push")
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 200, r.text
        _check(c, tip)
        assert subprocess.run(
            ["git", "-C", bare, "rev-parse", "--verify", "--quiet", TARGET]
        ).returncode != 0
        assert _git(repo, "branch", "-r", "--list", f"origin/{TARGET}") == ""


def test_branch_already_gone_records_null_tip(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        assert c.post("/api/v1/epics/e1/abandon").status_code == 200
        assert _events(c.app.state.engine, "abandoned")[0]["deleted"][0]["tip_sha"] is None


def test_push_delivery_stale_tracking_ref_is_already_gone(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{TARGET}")
    _git(repo, "fetch", "-q", "origin")
    _git(bare, "update-ref", "-d", f"refs/heads/{TARGET}")  # deleted by hand
    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, delivery="push")
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 200, r.text
        assert _events(c.app.state.engine, "abandoned")[0]["deleted"][0]["tip_sha"] is None
        assert _git(repo, "branch", "-r", "--list", f"origin/{TARGET}") == ""


def test_inflight_story_is_cancelled_through_the_helper(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        with Session(c.app.state.engine) as db:
            db.add(Story(id="s-run", title="r", status=StoryStatus.EXECUTING, epic_id="e1",
                         project_id="p1"))
            db.commit()
        runner = c.app.state.story_runner
        cancelled = []

        async def fake_cancel(sid):
            cancelled.append(sid)

        monkeypatch.setattr(runner, "cancel", fake_cancel)
        monkeypatch.setattr(runner, "_fail", lambda *a, **k: None)
        monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
        assert c.post("/api/v1/epics/e1/abandon").status_code == 200
        assert cancelled == ["s-run"]
        with Session(c.app.state.engine) as db:
            assert db.get(Story, "s-run").status == StoryStatus.SUPERSEDED


def test_refusals(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, target=None)
        assert c.post("/api/v1/epics/e1/abandon").status_code == 409
        assert c.post("/api/v1/epics/nope/abandon").status_code == 404
        with Session(c.app.state.engine) as db:
            assert db.exec(select(EpicEvent)).all() == []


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
        assert c.post("/api/v1/epics/e1/abandon", headers=agent).status_code == 403
        assert c.post("/api/v1/epics/e1/abandon", headers=human).status_code == 200


def test_push_delivery_no_local_ref_still_deletes_remote(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    bare = init_remote(tmp_path, repo)
    _git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{TARGET}")
    tip = _git(bare, "rev-parse", f"refs/heads/{TARGET}")
    _git(repo, "update-ref", "-d", f"refs/remotes/origin/{TARGET}")  # stale fetch
    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo, delivery="push")
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 200, r.text
        _check(c, tip)
        assert _git(repo, "ls-remote", "origin", TARGET) == ""


def test_human_review_story_pr_is_closed(tmp_path, monkeypatch):
    from app import forge, forge_errors

    calls: list[tuple] = []

    class FakeForge:
        def create_pull_comment(self, base, repo, token, index, body):
            calls.append(("comment", index, body))

        def close_pull(self, base, repo, token, index):
            calls.append(("close", index))

    monkeypatch.setattr(forge, "forge_for", lambda project: FakeForge())
    monkeypatch.setattr(forge_errors, "read_token", lambda path: "tok")
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    with _client(tmp_path, monkeypatch) as c:
        engine = c.app.state.engine
        _seed(engine, repo)
        with Session(engine) as db:
            p = db.get(Project, "p1")
            p.pr_api_base, p.pr_repo, p.pr_token_file = "http://g/api", "o/r", "/tok"
            db.add(p)
            db.add(
                Story(
                    id="s-review",
                    title="r",
                    status=StoryStatus.HUMAN_REVIEW,
                    epic_id="e1",
                    project_id="p1",
                    pr_index=7,
                )
            )
            db.commit()
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 200, r.text
        with Session(engine) as db:
            assert db.get(Story, "s-review").status == StoryStatus.SUPERSEDED
        assert ("close", 7) in calls
        assert any(k[0] == "comment" and k[1] == 7 for k in calls)


def test_writable_extra_repo_is_409(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    retired = []
    monkeypatch.setattr(train, "_retire", lambda *a, **k: retired.append((a, k)))
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        _link_extra(c.app.state.engine, True)
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 409
        assert r.json()["detail"] == (
            "prototype branches do not support writable extra repos (extra-w)"
        )
        with Session(c.app.state.engine) as db:
            st = {s.id: s.status for s in db.exec(select(Story)).all()}
            assert st == {
                "s-backlog": StoryStatus.BACKLOG,
                "s-queued": StoryStatus.QUEUED,
                "s-landing": StoryStatus.LANDING,
                "s-done": StoryStatus.DONE,
            }
            assert db.get(TrainBatch, "b1").state == TrainBatchState.FORMING
            assert db.get(Epic, "e1").status != "archived"
        assert _events(c.app.state.engine, "abandoned") == []
        assert retired == []
        _git(repo, "rev-parse", "--verify", TARGET)


def test_read_only_extra_repo_passes_the_guard(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    _git(repo, "branch", TARGET)
    monkeypatch.setattr(train, "_retire", lambda *a, **k: None)
    with _client(tmp_path, monkeypatch) as c:
        _seed(c.app.state.engine, repo)
        _link_extra(c.app.state.engine, False)
        r = c.post("/api/v1/epics/e1/abandon")
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "abandoned"
