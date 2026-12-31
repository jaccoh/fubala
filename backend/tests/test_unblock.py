"""Auto-resume of blocked dependents when the dependency reaches done
(app/unblock.py). Each test names the DONE site it drives."""

import json
import threading

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_status,
)
from sqlmodel import Session, select
from test_delivery_push import ScriptedGW
from test_failed_lane import (
    _as_legacy_failed,
    _fail_landing,
    _fake_gitea,
    _force_story_row,
    _push_project,
    init_remote,
    init_repo,
)

from app import runner as runner_module
from app import unblock
from app.main import create_app
from app.models import Story, StoryEvent, StoryKind, StoryStatus


@pytest.fixture(autouse=True)
def _fast_sweeps(monkeypatch):
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)


def _add(engine, title, status, depends_on=(), **fields) -> str:
    with Session(engine) as db:
        story = Story(
            title=title,
            status=status,
            model="echo/dev",
            depends_on=json.dumps(list(depends_on)),
            **fields,
        )
        db.add(story)
        db.commit()
        return story.id


def _block(engine, sid, prev, blocked_on) -> None:
    """Park a dependent the way Runner._cascade_failure does."""
    with Session(engine) as db:
        story = db.get(Story, sid)
        story.status = StoryStatus.BLOCKED
        story.error = "dependency failed: dep"
        db.add(story)
        db.add(
            StoryEvent(
                story_id=sid,
                kind="status",
                data=json.dumps(
                    {
                        "from": prev,
                        "to": "blocked",
                        "blocked_on": blocked_on,
                        "block_kind": "failed",
                    }
                ),
            )
        )
        db.commit()


def _state(engine, sid):
    with Session(engine) as db:
        story = db.get(Story, sid)
        events = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
    status = [json.loads(e.data) for e in events if e.kind == "status"]
    notes = [json.loads(e.data).get("reason") for e in events if e.kind == "note"]
    return story.status, story.error, status, notes


def _assert_resumed(engine, sid, want, title="dep", settled=True):
    status, error, events, notes = _state(engine, sid)
    if settled:  # a live scheduler may already have picked a queued story up
        assert status == want
        assert error is None
    assert [e for e in events if e.get("resumed")] == [
        {"from": "blocked", "to": want, "resumed": True}
    ]
    assert f"resumed: dependency {title} done" in notes


def _info_in_review(engine, title="dep") -> str:
    return _add(engine, title, StoryStatus.HUMAN_REVIEW, kind=StoryKind.INFO, spec="s")


def test_approve_site_stories_approve_resumes_queued_and_backlog_and_grandchild(
    client, monkeypatch
):
    """routers/stories.py:approve (info story, no retry): both dependents and
    a blocked grandchild are restored. The live scheduler is held off (its
    tick stubbed on this instance) so a resumed queued story is not picked up
    before the strict assertions run."""
    ticked = threading.Event()

    async def _idle_tick(max_parallel):
        ticked.set()

    monkeypatch.setattr(client.app.state.story_runner, "_tick", _idle_tick)
    # the loop is sequential: one stub call proves any real tick has finished
    assert ticked.wait(5), "stubbed scheduler tick was never observed"
    engine = client.app.state.engine
    dep = _info_in_review(engine)
    queued = _add(engine, "q", StoryStatus.QUEUED, [dep])
    backlog = _add(engine, "b", StoryStatus.BACKLOG, [dep])
    grand = _add(engine, "g", StoryStatus.QUEUED, [queued])
    _block(engine, queued, "queued", dep)
    _block(engine, backlog, "backlog", dep)
    _block(engine, grand, "queued", queued)
    assert client.post(f"/api/v1/stories/{dep}/approve", json={"by": "t"}).status_code == 200
    _assert_resumed(engine, queued, "queued")
    _assert_resumed(engine, backlog, "backlog")
    _assert_resumed(engine, grand, "queued", title="q")


def test_retry_path_adds_no_second_status_event(client, monkeypatch):
    """After POST /retry the existing restore already ran; the done hook in
    routers/stories.py:_commit_and_publish finds nothing to do."""
    ticked = threading.Event()

    async def _idle_tick(max_parallel):
        ticked.set()

    # Park the scheduler so it cannot pick the restored story up mid-test.
    monkeypatch.setattr(client.app.state.story_runner, "_tick", _idle_tick)
    assert ticked.wait(5), "stubbed scheduler tick was never observed"
    engine = client.app.state.engine
    dep = _add(engine, "dep", StoryStatus.FAILED, kind=StoryKind.INFO, spec="s")
    queued = _add(engine, "q", StoryStatus.QUEUED, [dep])
    _block(engine, queued, "queued", dep)
    res = client.post(f"/api/v1/stories/{dep}/retry", json={"stage": "human_review"})
    assert res.status_code == 200, res.text
    before = _state(engine, queued)
    assert before[0] == "queued"
    client.post(f"/api/v1/stories/{dep}/approve", json={"by": "t"})
    assert _state(engine, queued) == before


def test_second_dependency_still_failed_or_superseded_stays_blocked(client):
    """routers/stories.py:approve: a dependent with another failed or
    superseded dependency stays blocked."""
    engine = client.app.state.engine
    dep = _info_in_review(engine)
    for other_status in (StoryStatus.FAILED, StoryStatus.SUPERSEDED):
        other = _add(engine, "other", other_status)
        sid = _add(engine, "d", StoryStatus.QUEUED, [dep, other])
        _block(engine, sid, "queued", other)
        client.post(f"/api/v1/stories/{dep}/approve", json={"by": "t"})
        assert _state(engine, sid)[0] == "blocked"


def test_boot_sweep_resumes_once_and_is_idempotent(client):
    """unblock.sweep_resumable (runner.py:Runner.start): the dependency is
    done in the DB; the second call changes nothing."""
    engine = client.app.state.engine
    dep = _add(engine, "dep", StoryStatus.DONE)
    sid = _add(engine, "d", StoryStatus.BACKLOG, [dep])
    _block(engine, sid, "backlog", dep)
    unblock.sweep_resumable(engine)
    status, error, events, notes = _state(engine, sid)
    assert (status, error) == ("backlog", None)
    assert "resumed: dependency dep no longer failed (now done)" in notes
    unblock.sweep_resumable(engine)
    assert _state(engine, sid) == (status, error, events, notes)


@pytest.mark.usefixtures("stub_proof")
def test_reconcile_site_runner_reconcile_one_failed_resumes_dependents(tmp_path, monkeypatch):
    """runner.py:_reconcile_one_failed: FAILED to DONE restores a queued and a
    backlog dependent."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(
        pr_create_failures=99,
        pulls={7: {"merged": True, "mergeable": True, "state": "open", "merge_commit_sha": "abc"}},
        compare_ahead=0,
    )
    db_path = tmp_path / "reconcile.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    try:
        use_script_fake(tmp_path, monkeypatch, ScriptedGW())
        with TestClient(create_app(gateway=ScriptedGW())) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "default_model": "echo/dev",
                    "project_root": repo,
                    "write_tools_enabled": True,
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = _fail_landing(client, pid)
            failed = _as_legacy_failed(client, sid)
            engine = client.app.state.engine
            title = failed["title"]
            queued = _add(engine, "q", StoryStatus.QUEUED, [sid])
            backlog = _add(engine, "b", StoryStatus.BACKLOG, [sid])
            _block(engine, queued, "queued", sid)
            _block(engine, backlog, "backlog", sid)
            _force_story_row(db_path, story_id=sid, pr_index=7)
            server.branches[f"fubala/{sid}"] = failed["pushed_sha"]
            wait_for_status(client, sid, ("done",))
            _assert_resumed(engine, queued, "queued", title=title, settled=False)
            _assert_resumed(engine, backlog, "backlog", title=title)
    finally:
        server.shutdown()


def test_hook_diamond_dependent_resumes_after_both_parents(client):
    """routers/stories.py:approve: D depends on blocked B and C (both on the
    done story); D is not stranded by being visited while C is still blocked."""
    engine = client.app.state.engine
    dep = _info_in_review(engine)
    b = _add(engine, "b", StoryStatus.QUEUED, [dep])
    c = _add(engine, "c", StoryStatus.QUEUED, [dep])
    d = _add(engine, "d", StoryStatus.QUEUED, [b, c])
    for sid in (b, c):
        _block(engine, sid, "queued", dep)
    _block(engine, d, "queued", b)
    assert client.post(f"/api/v1/stories/{dep}/approve", json={"by": "t"}).status_code == 200
    assert _state(engine, d)[0] == "queued"


def test_boot_sweep_resumes_grandchild_regardless_of_order(client):
    """unblock.sweep_resumable: the grandchild is created before the child, so
    a single pass would visit it first and leave it blocked."""
    engine = client.app.state.engine
    dep = _add(engine, "dep", StoryStatus.DONE)
    child_id = "zz-child"
    grand = _add(engine, "g", StoryStatus.QUEUED, [child_id])
    child = _add(engine, "c", StoryStatus.QUEUED, [dep], id=child_id)
    _block(engine, grand, "queued", child_id)
    _block(engine, child, "queued", dep)
    unblock.sweep_resumable(engine)
    assert _state(engine, child)[0] == "queued"
    assert _state(engine, grand)[0] == "queued"
