"""Numbered migrations: what `migrations.run` records, keeps and rolls back.

The baseline fixtures are the schema at step 1 and stay as they are."""

import logging
from pathlib import Path

import legacy_schema
import pytest
from sqlalchemy import inspect, text
from sqlmodel import Session, SQLModel

from app import migrations, unblock
from app.db import init_db
from app.main import _migrate
from app.memory_models import memory_metadata

FIXTURES = Path(__file__).parent / "fixtures"
NOW = "2026-12-01 10:00:00"

# a current-format project, epic, link, story, note, event and setting
ROWS = {
    "projects": {
        "id": "p1", "name": "p", "root": "/tmp/p", "extra_paths": "[]", "enabled": True,
        "executor": "internal", "delivery": "merge", "default_gate_spec": "human",
        "default_gate_code": "human", "protected_globs": "", "frozen_globs": "",
        "regenerate_on_conflict": "[]", "auto_max_diff_lines": 400, "land_job": True,
        "merge_train": False, "train_window_s": 300, "train_max": 6, "train_paused": False,
        "review_every": 15, "live_grace_h": 24, "created_at": NOW, "updated_at": NOW,
    },
    "epics": {
        "id": "e1", "title": "e", "description": "", "status": "open", "goal": "",
        "in_scope": "", "out_of_scope": "", "done_criterion": "", "state": "active",
        "is_maintenance": False, "created_at": NOW, "updated_at": NOW,
    },
    "epic_projects": {"epic_id": "e1", "project_id": "p1", "rank": 1},
    "stories": {
        "id": "s1", "title": "s", "description": "d", "acceptance": "a", "status": "done",
        "created_by": "t", "kind": "code", "priority": "normal", "change_type": "normal",
        "spec_version": 1, "spec_rejects": 0, "deliberate_fail_count": 0, "gate_spec": "human",
        "gate_code": "human", "human_rejected": False, "depends_on": "[]",
        "project_id": "p1", "epic_id": "e1", "created_at": NOW, "updated_at": NOW,
    },
    "story_notes": {"story_id": "s1", "body": "n", "author": "t", "created_at": NOW},
    "story_events": {"story_id": "s1", "kind": "note", "data": "{}", "created_at": NOW},
    "app_settings": {"key": "k", "value": "{}"},
}  # fmt: skip


@pytest.fixture
def make_db(tmp_path, monkeypatch, fresh_pg_schema):
    """make_db(): an engine on a further empty database of the suite's dialect."""
    made = []

    def make():
        fresh_pg_schema()
        monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / f"m{len(made)}.db"))
        made.append(legacy_schema.engine())
        return made[-1]

    yield make
    for engine in made:
        engine.dispose()


def _load_fixture(engine):
    name = "sqlite" if engine.dialect.name == "sqlite" else "postgres"
    sql = (FIXTURES / f"schema_baseline_{name}.sql").read_text()
    sql = "\n".join(line for line in sql.splitlines() if not line.startswith("--"))
    with engine.begin() as conn:
        for statement in sql.split(";\n"):
            if statement.strip():
                conn.exec_driver_sql(statement)


def _fill(engine):
    with engine.begin() as conn:
        for table, row in ROWS.items():
            # only the columns the row names; created_at etc. have no server default
            cols = {c["name"]: c for c in inspect(conn).get_columns(table)}
            missing = [
                n for n, c in cols.items()
                if n not in row and not c["nullable"] and c["default"] is None and n != "id"
            ]  # fmt: skip
            assert not missing, (table, missing)
            names = ", ".join(row)
            values = ", ".join(f":{n}" for n in row)
            conn.execute(text(f"INSERT INTO {table} ({names}) VALUES ({values})"), row)


def _rows(engine, tables=tuple(ROWS)):
    with engine.connect() as conn:
        found = {}
        for table in tables:
            rows = conn.execute(text(f"SELECT * FROM {table}")).mappings()
            found[table] = sorted((dict(r) for r in rows), key=str)
        return found


def _schema(engine):
    """Tables with their column names and index names, the record table aside."""
    insp = inspect(engine)
    return {
        t: (
            {c["name"] for c in insp.get_columns(t)},
            {i["name"] for i in insp.get_indexes(t)},
        )
        for t in insp.get_table_names()
        if t != "schema_migrations"
    }


def _records(engine):
    if not inspect(engine).has_table("schema_migrations"):
        return None
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT number, name, applied_at FROM schema_migrations"))
        return sorted(tuple(r) for r in rows)


def _numbers(engine):
    return [r[0] for r in _records(engine)]


def _all_numbers():
    return [number for number, _name, _step in migrations.STEPS]


def test_existing_database_keeps_its_rows_and_is_marked(make_db):
    engine = make_db()
    _load_fixture(engine)
    _fill(engine)
    before = _rows(engine)

    migrations.run(engine)

    after = _rows(engine)
    # a later step may add columns; what was there is unchanged
    for table, rows in before.items():
        assert [{k: r[k] for k in rows[0]} for r in after[table]] == rows, table
    assert _numbers(engine) == _all_numbers()
    assert _records(engine)[0][:2] == (1, "baseline")

    schema, records = _schema(engine), _records(engine)
    migrations.run(engine)
    assert (_rows(engine), _schema(engine), _records(engine)) == (after, schema, records)


def test_new_database_is_marked_and_matches_the_fixture(make_db):
    old = make_db()
    _load_fixture(old)
    migrations.run(old)
    new = make_db()

    migrations.run(new)

    assert _numbers(new) == _all_numbers()
    assert _schema(new) == _schema(old)


def test_marked_baseline_has_everything_in_the_models(make_db):
    """Fails when a model gains a table, column or index without a step."""
    engine = make_db()
    _load_fixture(engine)
    with engine.begin() as conn:
        migrations._record(conn, 1, "baseline")

    migrations.run(engine)

    metadatas = [SQLModel.metadata]
    if engine.dialect.name == "postgresql":
        metadatas.append(memory_metadata)
    schema = _schema(engine)
    for table in (t for m in metadatas for t in m.tables.values()):
        assert table.name in schema, table.name
        columns, indexes = schema[table.name]
        assert {c.name for c in table.columns} <= columns, table.name
        assert {i.name for i in table.indexes} <= indexes, table.name


def test_unknown_higher_number_starts_with_a_warning(make_db, caplog):
    engine = make_db()
    migrations.run(engine)
    with engine.begin() as conn:
        migrations._record(conn, 999, "from a newer image")

    with caplog.at_level(logging.WARNING, logger="app.migrations"):
        migrations.run(engine)

    assert "step 999" in caplog.text


def _postgres_only(engine):
    if engine.dialect.name != "postgresql":
        pytest.skip("atomic steps are a Postgres guarantee")


def test_failing_step_leaves_schema_rows_and_records(make_db, monkeypatch):
    engine = make_db()
    _postgres_only(engine)
    _load_fixture(engine)
    _fill(engine)
    migrations.run(engine)
    before = (_schema(engine), _rows(engine), _records(engine))

    def boom(conn):
        conn.execute(text("ALTER TABLE stories ADD COLUMN half_done TEXT"))
        conn.execute(text("UPDATE stories SET title = 'changed'"))
        raise ValueError("boom")

    monkeypatch.setattr(migrations, "STEPS", [*migrations.STEPS, (90, "half", boom)])
    with pytest.raises(RuntimeError, match=r"step 90 \(half\)") as failed:
        migrations.run(engine)

    assert isinstance(failed.value.__cause__, ValueError)
    assert (_schema(engine), _rows(engine), _records(engine)) == before


def test_failing_baseline_leaves_the_missing_column_missing(make_db, monkeypatch):
    engine = make_db()
    _postgres_only(engine)
    _load_fixture(engine)
    legacy_schema.drop_columns("stories", ["priority"])

    def boom(bind):
        raise ValueError("boom")

    monkeypatch.setattr("app.main._migrate_epic_priority", boom)
    with pytest.raises(RuntimeError, match=r"step 1 \(baseline\)"):
        migrations.run(engine)

    assert "priority" not in _schema(engine)["stories"][0]
    assert _records(engine) is None


def test_failing_sweep_does_not_stop_the_baseline(make_db, monkeypatch):
    engine = make_db()
    _load_fixture(engine)
    swept = []

    def broken_sweep(bind):
        swept.append(bind)
        with Session(bind) as db:
            db.exec(text("SELECT * FROM no_such_table"))

    monkeypatch.setattr(unblock, "sweep_resumable", broken_sweep)

    migrations.run(engine)

    assert swept
    assert _numbers(engine) == _all_numbers()


def test_migrate_on_a_connection_commits_nothing(make_db):
    engine = make_db()
    _postgres_only(engine)
    init_db(engine)
    legacy_schema.drop_columns("projects", ["landing_paused_at"])

    with engine.connect() as conn:
        _migrate(conn)
        conn.rollback()

    assert "landing_paused_at" not in _schema(engine)["projects"][0]
    _migrate(engine)
    assert "landing_paused_at" in _schema(engine)["projects"][0]
