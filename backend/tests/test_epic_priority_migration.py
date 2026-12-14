"""Boot migration: epic state, maintenance flag, per-project rank links."""

import logging
from datetime import datetime, timedelta

from sqlalchemy import create_engine, inspect, text
from sqlmodel import Session, SQLModel

from app.main import _migrate
from app.models import Epic, Project, Story

T0 = datetime(2026, 10, 1)


def _old_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        s.add_all([
            Project(id="p1", name="a", root="/tmp/a", active_limit=2),
            Project(id="p2", name="b", root="/tmp/b"),
        ])
        statuses = ["open", "open", "open", "open", "done", "open"]
        for i, status in enumerate(statuses):
            eid = f"e{i + 1}"
            s.add(Epic(id=eid, title=eid, status=status, created_at=T0 + timedelta(hours=i)))
        s.commit()
        for sid, eid, pid, status in [
            ("s1", "e1", "p1", "queued"),
            ("s2", "e2", "p1", "failed"),
            ("s3", "e3", "p1", "backlog"),
            ("s4", "e3", "p2", "done"),
            ("s5", "e4", "p1", "done"),
            ("s6", "e5", "p1", "done"),
            ("s7", "e1", "p2", "backlog"),
            ("s8", "e4", None, "backlog"),
        ]:
            s.add(Story(id=sid, title=sid, epic_id=eid, project_id=pid, status=status))
        s.commit()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE epic_projects"))
        for col in ("state", "is_maintenance"):
            conn.execute(text(f"ALTER TABLE epics DROP COLUMN {col}"))
        for col in ("active_limit", "maintenance_rank"):
            conn.execute(text(f"ALTER TABLE projects DROP COLUMN {col}"))
    return engine


def _rows(engine, sql):
    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(sql))]


def test_migration_adds_schema_and_classifies(tmp_path, caplog):
    engine = _old_db(tmp_path)
    with caplog.at_level(logging.INFO, logger="app.main"):
        _migrate(engine)
    insp = inspect(engine)
    assert {"state", "is_maintenance"} <= {c["name"] for c in insp.get_columns("epics")}
    project_cols = {c["name"] for c in insp.get_columns("projects")}
    assert {"active_limit", "maintenance_rank"} <= project_cols
    assert "epic_projects" in insp.get_table_names()
    assert _rows(engine, "SELECT DISTINCT is_maintenance FROM epics") == [(0,)]

    states = dict(_rows(engine, "SELECT id, state FROM epics"))
    assert states == {
        "e1": "active", "e2": "active", "e3": "planned", "e4": "planned",
        "e5": None, "e6": "planned",
    }
    links = _rows(engine, "SELECT epic_id, project_id, rank FROM epic_projects ORDER BY 2, 1")
    assert links == [
        ("e1", "p1", 1), ("e2", "p1", 2), ("e3", "p1", 3), ("e4", "p1", 4), ("e5", "p1", None),
        ("e1", "p2", 1), ("e3", "p2", 2),
    ]
    # e6 has no stories: no link, one log line naming it
    lines = [r.getMessage() for r in caplog.records if "no project link" in r.getMessage()]
    assert len(lines) == 1 and "e6" in lines[0]


def test_all_qualifying_epics_stay_active_over_the_limit(tmp_path):
    engine = _old_db(tmp_path)
    with engine.begin() as conn:
        for sid in ("s3", "s5"):
            conn.execute(text(f"UPDATE stories SET status='queued' WHERE id='{sid}'"))
    _migrate(engine)
    assert _rows(engine, "SELECT id FROM epics WHERE state='active' ORDER BY id") == [
        ("e1",), ("e2",), ("e3",), ("e4",),
    ]


def test_second_run_changes_nothing_and_keeps_owner_rank(tmp_path):
    engine = _old_db(tmp_path)
    _migrate(engine)
    with engine.begin() as conn:
        conn.execute(text("UPDATE epic_projects SET rank=9 WHERE epic_id='e1' AND project_id='p1'"))
    before_epics = _rows(engine, "SELECT * FROM epics ORDER BY id")
    before_links = _rows(engine, "SELECT * FROM epic_projects ORDER BY id")
    _migrate(engine)
    assert _rows(engine, "SELECT * FROM epics ORDER BY id") == before_epics
    assert _rows(engine, "SELECT * FROM epic_projects ORDER BY id") == before_links
    owner = "SELECT rank FROM epic_projects WHERE epic_id='e1' AND project_id='p1'"
    assert _rows(engine, owner) == [(9,)]


def test_epicless_stories_move_to_maintenance_once(tmp_path):
    engine = _old_db(tmp_path)
    with Session(engine) as s:
        s.add_all([
            Story(id="n1", title="n1", epic_id=None, project_id="p1"),
            Story(id="n2", title="n2", epic_id=None, project_id="p1"),
            Story(id="n3", title="n3", epic_id=None, project_id="p2"),
            Story(id="n4", title="n4", epic_id=None, project_id=None),
        ])
        s.commit()
    _migrate(engine)
    stories = dict(_rows(engine, "SELECT id, epic_id FROM stories"))
    maint = dict(
        _rows(
            engine,
            "SELECT ep.project_id, e.id FROM epics e JOIN epic_projects ep ON ep.epic_id = e.id "
            "WHERE e.is_maintenance = 1",
        )
    )
    assert set(maint) == {"p1", "p2"}
    assert stories["n1"] == stories["n2"] == maint["p1"] and stories["n3"] == maint["p2"]
    assert stories["n4"] is None and stories["s1"] == "e1" and stories["s8"] == "e4"
    before = (
        _rows(engine, "SELECT id, epic_id FROM stories ORDER BY id"),
        _rows(engine, "SELECT id, state FROM epics ORDER BY id"),
        _rows(engine, "SELECT epic_id, project_id, rank FROM epic_projects ORDER BY 1, 2"),
    )
    _migrate(engine)
    after = (
        _rows(engine, "SELECT id, epic_id FROM stories ORDER BY id"),
        _rows(engine, "SELECT id, state FROM epics ORDER BY id"),
        _rows(engine, "SELECT epic_id, project_id, rank FROM epic_projects ORDER BY 1, 2"),
    )
    assert before == after
