import json

from sqlmodel import select

from app.config import Settings
from app.db import init_db, make_engine, session_scope
from app.main import _migrate
from app.models import Story, StoryEvent, StoryStatus
from app.routers.stories import CASCADE_ERROR_PREFIX


def _engine(tmp_path):
    engine = make_engine(Settings(database_path=str(tmp_path / "m.db")))
    init_db(engine)
    return engine


def _story(db, title, status, error=None, deps=None, prior=None):
    s = Story(title=title, status=status, error=error, depends_on=json.dumps(deps or []))
    db.add(s)
    db.flush()
    if prior:
        db.add(
            StoryEvent(
                story_id=s.id,
                kind="status",
                data=json.dumps({"from": prior, "to": "failed"}),
            )
        )
    return s.id


def _events(db, sid):
    return db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()


def _snapshot(db):
    return {s.id: (s.status, len(_events(db, s.id))) for s in db.exec(select(Story)).all()}


def test_migrate_cascade_failed_to_blocked(tmp_path):
    engine = _engine(tmp_path)
    err = CASCADE_ERROR_PREFIX + "Parent"
    with session_scope(engine) as db:
        parent = _story(db, "Parent", StoryStatus.FAILED, "boom")
        ok = _story(db, "Ok", StoryStatus.DONE)
        stuck = _story(db, "Stuck", StoryStatus.FAILED, err, [parent], "queued")
        resumed_q = _story(
            db, "RQ", StoryStatus.FAILED, CASCADE_ERROR_PREFIX + "Ok", [ok], "queued"
        )
        resumed_b = _story(db, "RB", StoryStatus.FAILED, CASCADE_ERROR_PREFIX + "Ok", [ok])
        orphan = _story(db, "Orphan", StoryStatus.FAILED, err, ["gone"])
        own = _story(db, "Own", StoryStatus.FAILED, "own failure", [parent])
        other = _story(db, "Other", StoryStatus.FAILED, "dependency discarded: X", [parent])
    _migrate(engine)
    with session_scope(engine) as db:
        s = db.get(Story, stuck)
        assert s.status == StoryStatus.BLOCKED and s.error == err
        ev = [json.loads(e.data) for e in _events(db, stuck) if json.loads(e.data).get("migrated")]
        assert len(ev) == 1
        assert ev[0]["blocked_on"] == parent and ev[0]["resume_to"] == "queued"
        assert ev[0]["from"] == "failed" and ev[0]["block_kind"] == "failed"
        assert db.get(Story, resumed_q).status == StoryStatus.QUEUED
        assert db.get(Story, resumed_b).status == StoryStatus.BACKLOG
        # nothing holds a story with a garbled dependency: it resumes at once
        assert db.get(Story, orphan).status == StoryStatus.BACKLOG
        for sid in (own, other):
            assert db.get(Story, sid).status == StoryStatus.FAILED
            assert _events(db, sid) == []
        before = _snapshot(db)
    _migrate(engine)
    with session_scope(engine) as db:
        assert _snapshot(db) == before


def test_sweep_failure_does_not_stop_migration(tmp_path, monkeypatch):
    from app import unblock

    def boom(engine):
        raise RuntimeError("sweep down")

    monkeypatch.setattr(unblock, "sweep_resumable", boom)
    engine = _engine(tmp_path)
    with session_scope(engine) as db:
        parent = _story(db, "Parent", StoryStatus.FAILED, "boom")
        stuck = _story(
            db, "Stuck", StoryStatus.FAILED, CASCADE_ERROR_PREFIX + "Parent", [parent], "queued"
        )
    _migrate(engine)
    with session_scope(engine) as db:
        assert db.get(Story, stuck).status == StoryStatus.BLOCKED


def test_retry_restore_uses_resume_to(tmp_path):
    from app.routers.stories import _cascade_restore_target

    engine = _engine(tmp_path)
    with session_scope(engine) as db:
        parent = _story(db, "Parent", StoryStatus.DONE)
        stuck = _story(
            db, "Stuck", StoryStatus.FAILED, CASCADE_ERROR_PREFIX + "Parent", [parent], "queued"
        )
        story = db.get(Story, stuck)
        story.status = StoryStatus.BLOCKED
        db.add(story)
        db.add(
            StoryEvent(
                story_id=stuck,
                kind="status",
                data=json.dumps(
                    {"from": "failed", "to": "blocked", "migrated": True, "resume_to": "queued"}
                ),
            )
        )
        db.flush()
        assert _cascade_restore_target(db, story) == "queued"
