"""A story that joins a batch after its branch was built is never listed on it."""

import json
import threading

from headless_helpers import wait_for_condition
from sqlmodel import Session, select
from test_merge_train import (
    Train,
    _close_clients,
    _depart,
    _fake_train_gitea,
    _git,
    _make_train,
    _run_stories_together,
    _stop_server,
)

from app import pr as pr_module
from app import train as train_module
from app.models import Story, StoryStatus, TrainBatch


def _to_code_gate(client, project_id: str) -> str:
    """Run one story to its code gate and leave it there, unapproved."""
    sid = client.post(
        "/api/v1/stories",
        json={"title": "late", "project_id": project_id, "execution": "headless"},
    ).json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")

    def at_gate() -> bool:
        return client.get(f"/api/v1/stories/{sid}").json()["status"] == "human_review"

    wait_for_condition(at_gate, what="spec gate")
    approved = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"}).json()
    assert approved["status"] == "executing", approved
    wait_for_condition(at_gate, what="code gate")
    return sid


def _batch_of(client, sid: str) -> str | None:
    with Session(client.app.state.engine) as db:
        return db.get(Story, sid).train_batch_id


def _forming(t: Train) -> list[dict]:
    return [b for b in t.batches() if b["state"] == "forming"]


def _hook_create_pull(monkeypatch, before) -> None:
    """Run `before()` once the batch branch is built, then the real create_pull."""
    real = pr_module.create_pull
    state = {"done": False}

    def patched(**kwargs):
        if not state["done"]:
            state["done"] = True
            before()
        return real(**kwargs)

    monkeypatch.setattr(pr_module, "create_pull", patched)


def test_story_joining_during_the_flush_lands_in_the_next_batch(tmp_path, monkeypatch):
    server = _fake_train_gitea()
    client = None
    try:
        client, project, repo, bare = _make_train(tmp_path, monkeypatch, server)
        t = Train(client, server, project["id"])
        early = _run_stories_together(client, project["id"], 2)
        late = _to_code_gate(client, project["id"])
        threads: list[threading.Thread] = []

        def approve_late() -> None:
            client.post(f"/api/v1/stories/{late}/approve", json={"by": "t"})

        def before() -> None:
            # keep the next batch forming so the test can observe it
            train_module.TRAIN_HOLD_FORMING = True
            th = threading.Thread(target=approve_late, daemon=True)
            th.start()
            threads.append(th)
            th.join(timeout=2.0)

        _hook_create_pull(monkeypatch, before)
        batch1 = _depart(t, 2, what="the first batch to open")
        threads[0].join(timeout=30.0)

        assert sorted(m["id"] for m in batch1["members"]) == sorted(early)
        wait_for_condition(lambda: len(_forming(t)) == 1, what="the next forming batch")
        nxt = _forming(t)[0]
        assert [m["id"] for m in nxt["members"]] == [late]
        assert _batch_of(client, late) == nxt["id"]

        train_module.TRAIN_HOLD_FORMING = False

        def merge_open(want_id: str | None) -> dict:
            wait_for_condition(
                lambda: any(
                    b["state"] == "open" and (want_id is None or b["id"] == want_id)
                    for b in t.batches()
                ),
                what="an open batch",
            )
            b = next(b for b in t.batches() if b["state"] == "open")
            server.branches[f"train/{b['id']}"] = b["head_sha"]
            server.pull_heads[b["pr_index"]] = b["head_sha"]
            server.pulls[b["pr_index"]] = {
                "merged": True,
                "mergeable": True,
                "state": "open",
            }
            server.statuses[b["head_sha"]] = {
                "status": "success",
                "statuses": [{"status": "success", "description": "ok"}],
            }
            _git(repo, "fetch", "-q", "origin")
            _git(repo, "merge", "--no-edit", f"origin/train/{b['id']}")
            _git(repo, "push", "-q", "origin", "HEAD:refs/heads/main")
            return b

        merge_open(batch1["id"])
        for sid in early:
            wait_for_condition(lambda sid=sid: t.story(sid)["status"] == "done", what="done")
        merge_open(nxt["id"])
        _git(repo, "reset", "-q", "--hard", "origin/main")

        for sid in [*early, late]:
            wait_for_condition(lambda sid=sid: t.story(sid)["status"] == "done", what=f"{sid} done")
            assert t.story(sid)["error"] is None
        merged = {b["id"]: b for b in t.batches() if b["state"] == "merged"}
        assert sorted(m["id"] for m in merged[batch1["id"]]["members"]) == sorted(early)
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)


def test_member_added_outside_the_lock_is_moved_to_a_forming_batch(
    tmp_path, monkeypatch
):
    server = _fake_train_gitea()
    client = None
    try:
        client, project, repo, bare = _make_train(tmp_path, monkeypatch, server)
        t = Train(client, server, project["id"])
        _run_stories_together(client, project["id"], 2)
        late = _to_code_gate(client, project["id"])

        def before() -> None:
            train_module.TRAIN_HOLD_FORMING = True
            with Session(client.app.state.engine) as db:
                batch = next(
                    b
                    for b in db.exec(select(TrainBatch)).all()
                    if b.state == "forming" and len(json.loads(b.story_ids)) == 2
                )
                batch.story_ids = json.dumps([*json.loads(batch.story_ids), late])
                story = db.get(Story, late)
                story.train_batch_id = batch.id
                story.status = StoryStatus.LANDING
                db.add(batch)
                db.add(story)
                db.commit()

        _hook_create_pull(monkeypatch, before)
        batch1 = _depart(t, 2, what="the first batch to open")

        assert late not in [m["id"] for m in batch1["members"]]
        wait_for_condition(lambda: len(_forming(t)) == 1, what="the moved member's batch")
        nxt = _forming(t)[0]
        assert [m["id"] for m in nxt["members"]] == [late]
        story = t.story(late)
        assert _batch_of(client, late) == nxt["id"]
        moved = [n for n in story["_notes"] if n.get("moved_from")]
        assert moved, story["_notes"]
        assert moved[-1]["moved_from"] == batch1["id"]
        assert moved[-1]["train_batch_id"] == nxt["id"]
        assert nxt["id"] in moved[-1]["reason"]
    finally:
        if client:
            _close_clients(client)
        _stop_server(server)
