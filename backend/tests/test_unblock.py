"""Auto-resume of blocked dependents when the dependency reaches done
(app/unblock.py). Each test names the DONE site it drives."""

import json
import re
import threading

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_status,
)
from sqlalchemy import event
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


def _hold_scheduler(client, monkeypatch) -> None:
    ticked = threading.Event()

    async def _idle_tick(max_parallel):
        ticked.set()

    monkeypatch.setattr(client.app.state.story_runner, "_tick", _idle_tick)
    assert ticked.wait(5), "stubbed scheduler tick was never observed"


def _scan_by_live_dependents(client, engine):
    dep = _add(engine, "dep", StoryStatus.FAILED)
    child = _add(engine, "c", StoryStatus.QUEUED, [dep])

    def run():
        with Session(engine) as db:
            assert [s.id for s in unblock.live_dependents(db, {dep})] == [child]

    return run


def _scan_by_prep_approve(client, engine):
    prep = _add(engine, "prep", StoryStatus.HUMAN_REVIEW, kind=StoryKind.PREP, spec="s")
    _add(engine, "c", StoryStatus.BACKLOG, [prep])

    def run():
        res = client.post(f"/api/v1/stories/{prep}/approve", json={"by": "t"})
        assert res.status_code == 200, res.text

    return run


def _scan_by_cascade_restore(client, engine):
    dep = _add(engine, "dep", StoryStatus.FAILED, kind=StoryKind.INFO, spec="s")
    child = _add(engine, "c", StoryStatus.FAILED, [dep], error="dependency failed: dep")
    with Session(engine) as db:
        data = json.dumps({"from": "queued", "to": "failed"})
        db.add(StoryEvent(story_id=child, kind="status", data=data))
        db.commit()

    def run():
        res = client.post(f"/api/v1/stories/{dep}/retry", json={"stage": "human_review"})
        assert res.status_code == 200, res.text
        assert _state(engine, child)[0] == "queued"

    return run


def _scan_by_create_block_children(client, engine):
    prep = _add(engine, "prep", StoryStatus.BACKLOG, kind=StoryKind.PREP)
    _add(engine, "c", StoryStatus.BACKLOG, [prep])
    runner = client.app.state.story_runner
    return lambda: runner._create_block_children(prep, StoryKind.PREP, "text")


def _scan_by_child_section(client, engine):
    prep = _add(engine, "prep", StoryStatus.BACKLOG, kind=StoryKind.PREP)
    child = _add(engine, "c", StoryStatus.BACKLOG, [prep])
    runner = client.app.state.story_runner

    def run():
        assert f"- {child}: c" in runner._with_child_section(prep, StoryKind.PREP, "text")

    return run


@pytest.mark.parametrize(
    "place",
    [
        _scan_by_live_dependents,
        _scan_by_prep_approve,
        _scan_by_cascade_restore,
        _scan_by_create_block_children,
        _scan_by_child_section,
    ],
)
def test_dependency_scan_reads_no_long_text_column(client, monkeypatch, place):
    _hold_scheduler(client, monkeypatch)
    engine = client.app.state.engine
    run = place(client, engine)
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    scans = [
        s
        for s in statements
        if s.startswith("SELECT") and re.search(r"FROM stories\b", s) and "WHERE" not in s
    ]
    assert scans
    long_text = re.compile(r"stories\.(description|acceptance|spec|code_diff)\b")
    assert not [m.group(0) for s in scans for m in long_text.finditer(s)]


def test_child_order_is_insertion_order_and_live_dependents_sorts_by_id(client, monkeypatch):
    _hold_scheduler(client, monkeypatch)
    engine = client.app.state.engine
    prep = _add(engine, "prep", StoryStatus.BACKLOG, kind=StoryKind.PREP)
    ids = ["c" * 32, "b" * 32, "a" * 32]
    for sid in ids:
        _add(engine, sid[0], StoryStatus.BACKLOG, [prep], id=sid)
    section = client.app.state.story_runner._with_child_section(prep, StoryKind.PREP, "text")
    assert re.findall(r"^- (\w+):", section, flags=re.MULTILINE) == ids
    with Session(engine) as db:
        assert [s.id for s in unblock.live_dependents(db, {prep})] == sorted(ids)


def test_dependency_on_a_longer_id_is_no_dependent_of_its_prefix(client, monkeypatch):
    _hold_scheduler(client, monkeypatch)
    engine = client.app.state.engine
    child = _add(engine, "c", StoryStatus.BACKLOG, ["abcd"])
    with Session(engine) as db:
        assert unblock.dependent_ids(db, {"abc"}) == []
        assert unblock.dependent_ids(db, {"abcd"}) == [child]


def test_live_dependents_rows_can_be_changed(client, monkeypatch):
    _hold_scheduler(client, monkeypatch)
    engine = client.app.state.engine
    child = _add(engine, "c", StoryStatus.BACKLOG, ["dep"])
    with Session(engine) as db:
        [story] = unblock.live_dependents(db, {"dep"})
        story.title = "changed"
        db.add(story)
        db.commit()
    with Session(engine) as db:
        assert db.get(Story, child).title == "changed"
