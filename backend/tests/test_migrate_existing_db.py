"""The startup migration on a database that predates the newest columns.

Image 3077 (24 Oct) crash-looped on the live database with "database is
locked" at PRAGMA table_xinfo("projects"): _migrate ran its ALTERs and
backfill UPDATEs inside one transaction but read the schema through a second
pooled connection. On the live database (77 MB) the backfill over every story
spilled the page cache, the spill took the exclusive lock, and the second
connection could not read. Fresh test databases never reached it --
create_all makes every column, so nothing ran inside the transaction. This
test builds the older shape instead (the gate columns dropped, enough story
rows, a small page cache so the backfill spills) and migrates it.
"""

import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlmodel import SQLModel

from app import models  # noqa: F401  (registers the tables on the metadata)
from app.main import _migrate

PROJECT_COLUMNS = ("default_gate_spec", "default_gate_code", "protected_globs",
                   "frozen_globs", "regenerate_on_conflict", "auto_max_diff_lines")
STORY_COLUMNS = (
    "gate_spec", "gate_code", "human_rejected",
    "fail_kind", "deliberate_fail_count", "last_fail_tokens",
)
NOW = "2026-10-01 00:00:00"


def test_migrate_adds_missing_columns_to_an_existing_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}", connect_args={"timeout": 1})

    @event.listens_for(engine, "connect")
    def _small_cache(dbapi_conn, _record):
        # a few pages only: the backfill UPDATE spills like on the 77 MB live db
        dbapi_conn.execute("PRAGMA cache_size=10")

    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        for column in PROJECT_COLUMNS:
            conn.execute(text(f"ALTER TABLE projects DROP COLUMN {column}"))
        for column in STORY_COLUMNS:
            conn.execute(text(f"ALTER TABLE stories DROP COLUMN {column}"))
        conn.execute(text(
            "INSERT INTO projects (id, name, root, extra_paths, enabled, created_at, updated_at) "
            f"VALUES ('p1', 'old project', '/tmp/p1', '[]', 1, '{NOW}', '{NOW}')"
        ))
        body = "x" * 4000
        for i in range(300):
            conn.execute(text(
                "INSERT INTO stories (id, title, description, acceptance, status, depends_on, "
                "created_by, kind, spec_version, spec_rejects, created_at, updated_at) "
                "VALUES (:id, 't', :body, '', 'done', '[]', 'test', 'code', 1, 0, :now, :now)"
            ), {"id": f"s{i:04d}", "body": body, "now": NOW})

    _migrate(engine)

    assert set(PROJECT_COLUMNS) <= {c["name"] for c in inspect(engine).get_columns("projects")}
    assert set(STORY_COLUMNS) <= {c["name"] for c in inspect(engine).get_columns("stories")}
    with engine.connect() as conn:
        project = conn.execute(text(
            "SELECT default_gate_spec, auto_max_diff_lines FROM projects WHERE id='p1'"
        )).one()
        humans = conn.execute(text(
            "SELECT count(*) FROM stories WHERE gate_spec='human' AND gate_code='human'"
        )).scalar_one()
    assert project == ("human", 400)
    assert humans == 300


def test_migrate_drops_dead_headless_tables_and_ab_column(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}", connect_args={"timeout": 1})
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE chat_sessions (id VARCHAR NOT NULL PRIMARY KEY, title VARCHAR NOT NULL, "
            "model VARCHAR NOT NULL, project_id VARCHAR, created_at DATETIME NOT NULL, "
            "updated_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "CREATE TABLE chat_messages (id INTEGER NOT NULL PRIMARY KEY, "
            "session_id VARCHAR NOT NULL REFERENCES chat_sessions (id), role VARCHAR NOT NULL, "
            "content VARCHAR NOT NULL, model VARCHAR, prompt_tokens INTEGER, "
            "completion_tokens INTEGER, finish_reason VARCHAR, created_at DATETIME NOT NULL)"
        ))
        conn.execute(text(
            "CREATE TABLE permission_requests (id VARCHAR NOT NULL PRIMARY KEY, "
            "kind VARCHAR NOT NULL, value VARCHAR NOT NULL, reason VARCHAR NOT NULL, "
            "status VARCHAR NOT NULL, story_id VARCHAR, session_id VARCHAR, project_id VARCHAR, "
            "created_at DATETIME NOT NULL, decided_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO chat_sessions VALUES ('c1', 'chat', 'zai/glm', NULL, :now, :now)"
        ), {"now": NOW})
        conn.execute(text(
            "INSERT INTO chat_messages (session_id, role, content, created_at) "
            "VALUES ('c1', 'user', 'hi', :now)"
        ), {"now": NOW})
        conn.execute(text(
            "INSERT INTO permission_requests VALUES "
            "('r1', 'path', '/tmp/x', 'why', 'pending', NULL, 'c1', NULL, :now, NULL)"
        ), {"now": NOW})
        conn.execute(text("ALTER TABLE projects ADD COLUMN ab_headless_share REAL"))
        conn.execute(text(
            "INSERT INTO projects (id, name, root, extra_paths, enabled, protected_globs, "
            "frozen_globs, regenerate_on_conflict, auto_max_diff_lines, created_at, updated_at, "
            "ab_headless_share) "
            "VALUES ('p1', 'legacy', '/tmp/p1', '[]', 1, '[]', '[]', '[]', 400, "
            f"'{NOW}', '{NOW}', 0.5)"
        ))
        for i in range(2):
            conn.execute(text(
                "INSERT INTO stories (id, title, description, acceptance, status, depends_on, "
                "created_by, kind, spec_version, spec_rejects, deliberate_fail_count, priority, "
                "gate_spec, gate_code, human_rejected, skill, execution, claimed_by, claimed_at, "
                "evidence, max_tool_calls, created_at, updated_at) "
                "VALUES (:id, 't', 'd', '', 'done', '[]', 'test', 'code', 1, 0, 0, 'normal', "
                "'human', 'human', 0, 'code', 'external', 'agent-1', :now, 'proof', 7, :now, :now)"
            ), {"id": f"s{i}", "now": NOW})
        before = [tuple(r) for r in conn.execute(text("SELECT * FROM stories ORDER BY id"))]

    _migrate(engine)
    _migrate(engine)

    insp = inspect(engine)
    assert not {"chat_sessions", "chat_messages", "permission_requests"} & set(
        insp.get_table_names()
    )
    assert "ab_headless_share" not in {c["name"] for c in insp.get_columns("projects")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM projects WHERE id='p1'")).scalar_one() == 1
        after = [tuple(r) for r in conn.execute(text("SELECT * FROM stories ORDER BY id"))]
    assert len(before) == 2
    assert after == before


def test_migrate_backfills_null_depends_on_and_is_idempotent(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'nulldeps.db'}", connect_args={"timeout": 1})
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        # the legacy shape: the column is added later as nullable TEXT, old rows stay NULL
        conn.execute(text("ALTER TABLE stories DROP COLUMN depends_on"))
        for sid in ("s1", "s2"):
            conn.execute(text(
                "INSERT INTO stories (id, title, description, acceptance, status, "
                "created_by, kind, spec_version, spec_rejects, created_at, updated_at) "
                "VALUES (:id, 't', 'd', '', 'done', 'test', 'code', 1, 0, :now, :now)"
            ), {"id": sid, "now": NOW})

    _migrate(engine)

    with engine.begin() as conn:
        assert (
            conn.execute(text("SELECT depends_on FROM stories WHERE id='s1'")).scalar_one() == "[]"
        )
        conn.execute(text("UPDATE stories SET depends_on='[\"x\"]' WHERE id='s2'"))
    with engine.connect() as conn:
        snapshot = [
            tuple(r) for r in conn.execute(text("SELECT id, depends_on FROM stories ORDER BY id"))
        ]
    assert snapshot == [("s1", "[]"), ("s2", '["x"]')]

    _migrate(engine)

    with engine.connect() as conn:
        again = [
            tuple(r) for r in conn.execute(text("SELECT id, depends_on FROM stories ORDER BY id"))
        ]
    assert again == snapshot


@pytest.mark.parametrize(
    ("dialect_name", "expected_type"),
    [("sqlite", "DATETIME"), ("postgresql", "TIMESTAMP")],
)
def test_migrate_datetime_columns_use_the_dialect_type(
    tmp_path, monkeypatch, dialect_name, expected_type,
):
    """Pins the emitted DDL text only. The engine is always SQLite (which
    accepts TIMESTAMP as a type name); just the dialect name is patched."""
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN scope_verdict_at"))
        conn.execute(text("ALTER TABLE projects DROP COLUMN land_lock_at"))

    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    with monkeypatch.context() as patch:
        patch.setattr(engine.dialect, "name", dialect_name)
        _migrate(engine)

    for table, column in (("stories", "scope_verdict_at"), ("projects", "land_lock_at")):
        added = [s for s in statements if s.startswith(f"ALTER TABLE {table} ADD COLUMN {column} ")]
        assert len(added) == 1, added
        assert added[0].endswith(f" {expected_type}"), added[0]
        assert column in {c["name"] for c in inspect(engine).get_columns(table)}


def test_migrate_adds_the_post_merge_columns_and_reruns_cleanly(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}", connect_args={"timeout": 1})
    SQLModel.metadata.create_all(engine)
    wanted = {"post_merge_command", "post_merge_on_red"}
    with engine.begin() as conn:
        for column in wanted:
            conn.execute(text(f"ALTER TABLE projects DROP COLUMN {column}"))
    assert not wanted & {c["name"] for c in inspect(engine).get_columns("projects")}

    _migrate(engine)
    assert wanted <= {c["name"] for c in inspect(engine).get_columns("projects")}
    _migrate(engine)
    assert wanted <= {c["name"] for c in inspect(engine).get_columns("projects")}


@pytest.mark.parametrize("old_sqlite", [False, True])
def test_migrate_drops_require_epic(tmp_path, monkeypatch, old_sqlite):
    """Both the DROP COLUMN path and the table-rebuild path (SQLite < 3.35)."""
    from app import main

    if old_sqlite:
        monkeypatch.setattr(main, "_sqlite_supports_drop_column", lambda engine: False)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'fubala.db'}", connect_args={"check_same_thread": False}
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE projects ADD COLUMN require_epic BOOLEAN"))
        conn.execute(text(
            "INSERT INTO projects (id, name, root, extra_paths, enabled, protected_globs, "
            "frozen_globs, regenerate_on_conflict, auto_max_diff_lines, created_at, updated_at, "
            "require_epic) "
            "VALUES ('p1', 'legacy', '/tmp/p1', '[]', 1, '[]', '[]', '[]', 400, "
            f"'{NOW}', '{NOW}', 1)"
        ))
        conn.execute(text(
            "INSERT INTO stories (id, title, description, acceptance, status, depends_on, "
            "created_by, kind, spec_version, spec_rejects, deliberate_fail_count, priority, "
            "project_id, created_at, updated_at) "
            "VALUES ('s1', 't', 'd', '', 'done', '[]', 'test', 'code', 1, 0, 0, 'normal', "
            "'p1', :now, :now)"
        ), {"now": NOW})
        if old_sqlite:  # a crashed earlier rebuild left its table behind
            conn.execute(text("CREATE TABLE projects_new (junk INTEGER)"))
        before = dict(conn.execute(text("SELECT * FROM projects")).mappings().one())
    # other migrations backfill defaults on NULLs: compare what the fixture set
    before = {k: v for k, v in before.items() if v is not None and k != "require_epic"}

    _migrate(engine)
    _migrate(engine)

    assert "require_epic" not in {c["name"] for c in inspect(engine).get_columns("projects")}
    assert "projects_new" not in inspect(engine).get_table_names()
    with engine.connect() as conn:
        after = dict(conn.execute(text("SELECT * FROM projects")).mappings().one())
        assert {k: after[k] for k in before} == before
        story = text("SELECT project_id FROM stories WHERE id='s1'")
        assert conn.execute(story).scalar_one() == "p1"
        assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []


def test_migrate_adds_the_post_merge_mark_column_and_run_table(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}", connect_args={"timeout": 1})
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN post_merge_state"))
        conn.execute(text("DROP TABLE post_merge_runs"))

    _migrate(engine)
    SQLModel.metadata.create_all(engine)
    _migrate(engine)
    assert "post_merge_state" in {c["name"] for c in inspect(engine).get_columns("stories")}
    assert {c["name"] for c in inspect(engine).get_columns("post_merge_runs")} == {
        "id", "project_id", "head_sha", "status", "exit_code",
        "started_at", "finished_at", "output_tail",
    }
