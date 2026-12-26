"""Restart safety of the merge train flush and the land poller.

Crash points of `train._flush` (a: after the force push, before create_pull;
b: after create_pull, before the batch commit; c: mid-member merge) are
simulated by raising `Crash` (a BaseException, so it gets past `train_tick`'s
`except Exception` like a dead process would). The "restart" there is a fresh
`Session` plus a second `train_tick`, not a new process; boot recovery is
exercised only by (d) and (e), which restart the app on the same database.

The fake Gitea below models two real-Gitea behaviours the shared fake lacks:
creating a PR for a head that already has an open PR answers 409, and
`GET .../pulls?state=open` lists the open PRs. A green (b) therefore proves
the adoption path against this model only, not against production Gitea.
"""

import io
import json
import threading

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select
from test_merge_train import (
    ScriptedGW,
    _close_clients,
    _fake_train_gitea,
    _git,
    _make_train,
    _run_stories_together,
    _run_story,
    _stop_server,
    _TrainHandler,
)

from app import pr as app_pr
from app import train as train_module
from app.main import create_app
from app.models import Story, StoryEvent, TrainBatch, TrainBatchState, utcnow
from app.runner import StoryRunner

pytestmark = pytest.mark.timeout(120)


class Crash(BaseException):
    """A process cut off mid-flush (not an Exception)."""


class _RestartHandler(_TrainHandler):
    def _open_pulls(self):
        return [
            (index, info)
            for index, info in self.server.pulls.items()
            if info.get("state") == "open"
        ]

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/pulls") and raw:
            head = (json.loads(raw) or {}).get("head")
            if any(
                self.server.pull_branches.get(index) == head
                for index, _ in self._open_pulls()
            ):
                self._record(json.loads(raw))
                self._json(409, {"message": "pull request already exists"})
                return
        self.rfile = io.BytesIO(raw)
        super().do_POST()

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/pulls"):
            self._record(None)
            self._json(
                200,
                [
                    {
                        "number": index,
                        "html_url": f"http://gitea.local/acme/app/pulls/{index}",
                        "head": {"ref": self.server.pull_branches.get(index)},
                    }
                    for index, _ in self._open_pulls()
                ],
            )
            return
        super().do_GET()


def _restart_gitea():
    server = _fake_train_gitea()
    server.RequestHandlerClass = _RestartHandler
    return server


def _batch_and_members(runner) -> tuple[TrainBatch, list[Story]]:
    with Session(runner.engine) as db:
        batch = db.exec(select(TrainBatch)).one()
        members = list(db.exec(select(Story)).all())
        db.expunge_all()
    return batch, members


@pytest.mark.parametrize("crash", ["none", "a", "b", "c"])
def test_flush_crash_recovers_to_the_uninterrupted_end_state(
    tmp_path, monkeypatch, crash
):
    server = _restart_gitea()
    client = None
    try:
        client, project, repo, bare = _make_train(
            tmp_path, monkeypatch, server, tmax=2
        )
        _run_stories_together(client, project["id"], 2)
        runner: StoryRunner = client.app.state.story_runner
        client.portal.call(runner.stop)
        monkeypatch.setattr(train_module, "TRAIN_HOLD_FORMING", False)
        main_before = _git(bare, "rev-parse", "main")

        if crash == "none":
            patches = {}
        elif crash == "a":

            def _boom(*args, **kwargs):
                raise Crash()

            patches = {(train_module.forge_errors, "read_token"): _boom}
        elif crash == "b":
            real_create = app_pr.create_pull

            def _create_then_die(*args, **kwargs):
                real_create(*args, **kwargs)
                raise Crash()

            patches = {(app_pr, "create_pull"): _create_then_die}
        else:
            real_git = train_module._git
            merges = []

            def _git_then_die(repo_path, *args):
                out = real_git(repo_path, *args)
                if args and args[0] == "merge" and "--no-ff" in args:
                    merges.append(args)
                    if len(merges) == 2:
                        raise Crash()
                return out

            patches = {(train_module, "_git"): _git_then_die}

        if patches:
            with monkeypatch.context() as crashing:
                for (owner, name), fake in patches.items():
                    crashing.setattr(owner, name, fake)
                with Session(runner.engine) as db, pytest.raises(Crash):
                    train_module.train_tick(db)
            with Session(runner.engine) as db:
                forming = db.exec(select(TrainBatch)).one()
                assert forming.state == TrainBatchState.FORMING

        with Session(runner.engine) as db:
            train_module.train_tick(db)

        batch, members = _batch_and_members(runner)
        assert batch.state == TrainBatchState.OPEN
        assert batch.ci_status == "pending"
        open_prs = [
            index for index, info in server.pulls.items() if info["state"] == "open"
        ]
        assert open_prs == [batch.pr_index]
        assert server.pull_branches[batch.pr_index] == f"train/{batch.id}"
        assert server.pr_creates == 1
        assert len(members) == 2
        for story in members:
            assert story.train_batch_id == batch.id
            assert story.pr_index == batch.pr_index
        assert _git(bare, "rev-parse", "main") == main_before
        assert batch.base_sha == main_before
        assert _git(bare, "rev-parse", f"refs/heads/train/{batch.id}") == batch.head_sha
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)


@pytest.mark.usefixtures("stub_proof")
def test_merged_pr_of_a_landing_story_is_done_on_the_first_poll_after_restart(
    tmp_path, monkeypatch
):
    server = _restart_gitea()
    client = client2 = None
    try:
        client, project, repo, bare = _make_train(
            tmp_path, monkeypatch, server, train=False
        )
        sid = _run_story(client, project["id"])
        landing = client.get(f"/api/v1/stories/{sid}").json()
        assert landing["status"] == "landing"
        index = landing["pr_index"]
        assert index is not None
        _close_clients(client)
        client = None

        server.pulls[index]["merged"] = True
        server.pulls[index]["state"] = "closed"

        polled = threading.Event()
        real_poll = StoryRunner._poll_landing_sync

        app2 = create_app(gateway=ScriptedGW())
        engine2 = app2.state.engine
        records: list[str] = []

        def _poll_then_signal(self):
            # Only the restarted app's runner owns engine2; the phase-1 runner
            # (same DB path, other engine object) and leaked runners never match.
            if self.engine is not engine2:
                real_poll(self)
                return
            try:
                real_poll(self)
            finally:
                with Session(self.engine) as db:
                    story = db.get(Story, sid)
                    records.append(story.status if story else "missing")
                polled.set()

        monkeypatch.setattr(StoryRunner, "_poll_landing_sync", _poll_then_signal)
        client2 = TestClient(app2)
        client2.__enter__()
        assert polled.wait(30)
        assert records[0] == "done"
        # The same poll's gate sweep also closes merged rows, so the status
        # alone cannot tell the landing watcher's merged -> done from a
        # bounce to the gate that the gate sweep then rescues: only the
        # former is a landing -> done transition.
        with Session(engine2) as db:
            transitions = [
                json.loads(ev.data)
                for ev in db.exec(
                    select(StoryEvent).where(
                        StoryEvent.story_id == sid, StoryEvent.kind == "status"
                    )
                ).all()
            ]
        assert any(
            t.get("from") == "landing" and t.get("to") == "done" and t.get("merged")
            for t in transitions
        )
        assert client2.get(f"/api/v1/stories/{sid}").json()["status"] == "done"
    finally:
        if client:
            _close_clients(client)
        if client2:
            _close_clients(client2)
        _stop_server(server)


def test_pending_batch_ci_still_holds_pickups_after_restart(tmp_path, monkeypatch):
    server = _restart_gitea()
    client = None
    try:
        client, project, repo, bare = _make_train(tmp_path, monkeypatch, server)
        runner: StoryRunner = client.app.state.story_runner
        client.portal.call(runner.stop)
        with Session(runner.engine) as db:
            db.add(
                TrainBatch(
                    project_id=project["id"],
                    state=TrainBatchState.OPEN,
                    pr_index=100,
                    head_sha="abc123",
                    ci_status="pending",
                    created_at=utcnow(),
                )
            )
            db.commit()
        story = client.post(
            "/api/v1/stories", json={"title": "held", "project_id": project["id"]}
        ).json()
        sid = story["id"]
        assert client.post(f"/api/v1/stories/{sid}/queue").status_code == 200
        _close_clients(client)

        monkeypatch.setattr(train_module, "train_tick", lambda db: None)
        client = TestClient(create_app(gateway=ScriptedGW()))
        client.__enter__()
        runner = client.app.state.story_runner
        client.portal.call(runner.stop)

        def status() -> str:
            with Session(runner.engine) as db:
                return db.get(Story, sid).status

        with Session(runner.engine) as db:
            assert train_module.train_ci_hold(db) is not None
        for _ in range(3):
            client.portal.call(runner._tick, 4)
            assert status() == "queued"

        with Session(runner.engine) as db:
            batch = db.exec(select(TrainBatch)).one()
            batch.ci_status = "success"
            db.add(batch)
            db.commit()
        client.portal.call(runner._tick, 4)
        assert status() != "queued"
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)
