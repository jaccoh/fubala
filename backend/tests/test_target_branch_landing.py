"""Prototype branches: a target epic's stories land on <t> in every delivery mode."""

from __future__ import annotations

import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_condition,
)
from sqlmodel import Session, SQLModel, create_engine, select
from test_delivery_push import (
    ScriptedGW,
    _fake_gitea,
    init_remote,
    init_repo,
    run_to_human_review,
)
from test_merge_train import (
    Train,
    _close_clients,
    _depart,
    _fake_train_gitea,
    _make_train,
    _run_story,
    _stop_server,
)
from test_train_ops import _ci

from app import train as train_module
from app.main import create_app
from app.models import (
    Epic,
    Project,
    Story,
    StoryStatus,
    TrainBatch,
    TrainBatchState,
    utcnow,
)

TARGET = "proto/x"


def _git(repo: str, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _settings(client, repo: str) -> None:
    client.patch(
        "/api/v1/settings",
        json={
            "story_poll_interval": 0.05,
            "project_root": repo,
            "write_tools_enabled": True,
            "default_model": "echo/dev",
        },
    )


def _target_story(client, project_id: str) -> str:
    epic = client.post("/api/v1/epics", json={"title": "e", "target_branch": TARGET}).json()
    story = client.post(
        "/api/v1/stories",
        json={
            "title": "feature",
            "execution": "headless",
            "project_id": project_id,
            "epic_id": epic["id"],
            "priority": "urgent",  # a planned epic only queues urgent stories
        },
    ).json()
    return story["id"]


def test_push_approve_opens_the_pr_against_the_target(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea()
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pr.db"))
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            _settings(client, repo)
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
            sid = _target_story(client, project["id"])
            final = run_to_human_review(client, sid)
            assert final["status"] == "human_review", final.get("error")
            final = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
            assert final["status"] == "landing", final
            posts = [r for r in server.requests if r["method"] == "POST"]
            assert len(posts) == 1, server.requests
            assert posts[0]["body"]["base"] == TARGET
            assert posts[0]["body"]["head"] == f"fubala/{sid}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_merge_approve_lands_on_the_target_and_leaves_root_head(tmp_path, monkeypatch):
    from app.routers import stories as stories_router

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "merge.db"))
    spawned: list[dict] = []
    monkeypatch.setattr(stories_router, "_spawn_self_update", lambda *a, **k: spawned.append(a))
    gw = ScriptedGW()
    use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        _settings(client, repo)
        client.patch("/api/v1/settings", json={"self_update_enabled": True})
        project = client.post("/api/v1/projects", json={"name": "p", "root": repo}).json()
        sid = _target_story(client, project["id"])
        head_before = _git(repo, "rev-parse", "HEAD")
        run_to_human_review(client, sid)
        final = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
        assert final["status"] == "done", final
        assert _git(repo, "rev-parse", "HEAD") == head_before
        assert not (Path(repo) / "feature.py").exists()
        assert _git(repo, "show", f"refs/heads/{TARGET}:feature.py") == "VALUE = 'pushed'"
        assert spawned == []


def _project_session():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    db = Session(engine)
    db.add(Project(id="p1", name="p", root="/nonexistent"))
    db.add(Epic(id="et", title="t", target_branch=TARGET))
    db.add(Epic(id="em", title="m"))
    for sid, epic in (("t1", "et"), ("m1", "em"), ("t2", "et"), ("m2", None)):
        db.add(Story(id=sid, title=sid, status=StoryStatus.HUMAN_REVIEW, epic_id=epic))
    db.commit()
    return db


def test_target_and_main_stories_never_share_a_batch_and_children_keep_the_target():
    db = _project_session()
    project = db.get(Project, "p1")
    for sid in ("t1", "m1", "t2", "m2"):
        train_module.join(db, project, db.get(Story, sid), "human_review", "t", "sha")
    db.commit()
    batches = db.exec(select(TrainBatch)).all()
    assert len(batches) == 2
    by_target = {b.target_branch: json.loads(b.story_ids) for b in batches}
    assert by_target == {TARGET: ["t1", "t2"], None: ["m1", "m2"]}

    target_batch = next(b for b in batches if b.target_branch == TARGET)
    train_module._bounce_code_member(db, project, target_batch, "t1", "red")
    db.commit()
    child = db.exec(
        select(TrainBatch).where(TrainBatch.parent_batch_id == target_batch.id)
    ).one()
    assert child.target_branch == TARGET
    assert child.state == TrainBatchState.FORMING


def test_target_batch_flushes_from_and_lands_on_the_target(tmp_path, monkeypatch):
    server = _fake_train_gitea()
    client = None
    try:
        client, project, repo, bare = _make_train(tmp_path, monkeypatch, server, window=1)
        t = Train(client, server, project["id"])
        sid = _target_story(client, project["id"])
        client.post(f"/api/v1/stories/{sid}/queue")
        landed = False
        deadline_hits = 0
        while not landed and deadline_hits < 4:
            wait_for_condition(
                lambda: client.get(f"/api/v1/stories/{sid}").json()["status"]
                in ("human_review", "failed"),
                what="a gate",
            )
            approved = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
            landed = approved["status"] == "landing"
            deadline_hits += 1
        assert landed, approved
        batch = _depart(t, 1, what="the batch to open")
        # the batch branch is built from origin/<t>, the PR is opened against <t>
        assert _git(bare, "rev-parse", "--verify", f"refs/heads/{TARGET}")
        _git(repo, "fetch", "-q", "origin")
        assert _git(repo, "merge-base", f"origin/{TARGET}", f"origin/train/{batch['id']}") == (
            _git(repo, "rev-parse", f"origin/{TARGET}")
        )
        posts = [
            r
            for r in server.requests
            if r["method"] == "POST" and r["path"].endswith("/pulls")
        ]
        assert [p["body"]["base"] for p in posts] == [TARGET]
    finally:
        if client:
            client.__exit__(None, None, None)
        _stop_server(server)


def test_target_story_lands_while_the_main_batch_ci_is_pending(tmp_path, monkeypatch):
    server = _fake_train_gitea()
    client = None
    try:
        client, project, repo, _bare = _make_train(tmp_path, monkeypatch, server, window=1)
        # about the train lanes, not the scheduler hold: the second story must
        # run while the main batch's CI is pending
        monkeypatch.setattr(train_module, "train_ci_hold", lambda db: None)
        monkeypatch.setattr(train_module, "train_ci_pickup_hold", lambda db: None)
        t = Train(client, server, project["id"])
        _run_story(client, project["id"])
        main = _depart(t, 1, what="the main batch to open")
        t.seed_batch_pr("pending")

        sid = _target_story(client, project["id"])
        client.post(f"/api/v1/stories/{sid}/queue")
        approved: dict = {}
        for _ in range(4):
            wait_for_condition(
                lambda: client.get(f"/api/v1/stories/{sid}").json()["status"]
                in ("human_review", "failed"),
                what="a gate",
            )
            approved = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
            if approved["status"] == "landing":
                break
        assert approved["status"] == "landing", approved

        def target_batch() -> dict | None:
            return next(
                (b for b in t.open_batches() if [m["id"] for m in b["members"]] == [sid]),
                None,
            )

        wait_for_condition(target_batch, what="the target batch to open")
        batch = target_batch()
        posts = [
            r
            for r in server.requests
            if r["method"] == "POST" and r["path"].endswith("/pulls")
        ]
        assert [p["body"]["base"] for p in posts] == ["main", TARGET]

        server.branches[f"train/{batch['id']}"] = batch["head_sha"]
        server.pull_heads[batch["pr_index"]] = batch["head_sha"]
        server.pulls[batch["pr_index"]] = {"merged": False, "mergeable": True, "state": "open"}
        _ci(t, batch, {"test pr / test (pull_request)": "skipped"}, "success")
        wait_for_condition(lambda: server.merges, what="the poll to merge the target batch")
        # the fake forge merges nothing: advance the target as Gitea would
        _git(repo, "fetch", "-q", "origin")
        _git(repo, "push", "-q", "origin", f"origin/train/{batch['id']}:refs/heads/{TARGET}")
        wait_for_condition(
            lambda: client.get(f"/api/v1/stories/{sid}").json()["status"] == "done",
            what="the target story to land",
        )
        still = next(b for b in t.batches() if b["id"] == main["id"])
        assert (still["state"], still["ci_status"]) == ("open", "pending")
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)


def _lane_session(monkeypatch, *batches):
    """Seeded batches (target, state), one LANDING member each, all due; the
    judge does nothing and a flush only opens the batch."""
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    db = Session(engine)
    db.add(Project(id="p1", name="p", root="/nonexistent", pr_base_branch="main"))
    past = utcnow() - timedelta(minutes=1)
    for i, (target, state) in enumerate(batches):
        db.add(
            Story(
                id=f"s{i}",
                title="s",
                project_id="p1",
                status=StoryStatus.LANDING,
                train_batch_id=f"b{i}",
            )
        )
        db.add(
            TrainBatch(
                id=f"b{i}",
                project_id="p1",
                target_branch=target,
                state=state,
                story_ids=json.dumps([f"s{i}"]),
                not_before=past,
                created_at=past + timedelta(seconds=i),
            )
        )
    db.commit()

    def flush(db, project, batch, red_runs=0):
        batch.state = TrainBatchState.OPEN
        db.add(batch)
        db.commit()

    monkeypatch.setattr(train_module, "_judge", lambda db, project, batch: None)
    monkeypatch.setattr(train_module, "_flush", flush)
    return db


def _tick_states(db) -> list[str]:
    train_module._tick_project(db, db.get(Project, "p1"))
    return [b.state for b in db.exec(select(TrainBatch).order_by(TrainBatch.created_at))]


@pytest.mark.parametrize("targets", [(TARGET, TARGET), (None, "main")])
def test_two_batches_for_the_same_target_stay_serial(monkeypatch, targets):
    forming, opened = TrainBatchState.FORMING, TrainBatchState.OPEN
    db = _lane_session(monkeypatch, *((target, forming) for target in targets))
    assert _tick_states(db) == [opened, forming]
    assert _tick_states(db) == [opened, forming]
    first = db.get(TrainBatch, "b0")
    first.state = TrainBatchState.MERGED
    db.add(first)
    db.commit()
    assert _tick_states(db) == [TrainBatchState.MERGED, opened]


def test_an_open_target_batch_does_not_block_main(monkeypatch):
    db = _lane_session(
        monkeypatch, (TARGET, TrainBatchState.OPEN), (None, TrainBatchState.FORMING)
    )
    assert _tick_states(db) == [TrainBatchState.OPEN, TrainBatchState.OPEN]


def test_two_target_branches_flush_in_one_tick(monkeypatch):
    db = _lane_session(
        monkeypatch, (TARGET, TrainBatchState.FORMING), ("proto/y", TrainBatchState.FORMING)
    )
    assert _tick_states(db) == [TrainBatchState.OPEN, TrainBatchState.OPEN]
