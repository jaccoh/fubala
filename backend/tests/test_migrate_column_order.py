"""Every ADD COLUMN of the startup migration runs before the first ORM query.

Release 20261129-5895 crash-looped on the live database with "no such column:
stories.landed_sha": _migrate_cascade_failed_to_blocked ran an ORM
select(Story) before _migrate_epic_priority had added the new story columns.
Fresh test databases never hit it -- create_all makes every column. The
regression test builds the 5797 shape; the guard test drops each metadata
column in turn and asserts _migrate puts it back.
"""

import shutil

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, SQLModel, select

from app import models  # noqa: F401  (registers the tables on the metadata)
from app.main import _migrate, _rebuild_stories

NOW = "2026-11-28 00:00:00"
OLD_COLUMNS = (
    ("stories", "landed_sha"),
    ("stories", "live_at"),
    ("projects", "live_namespaces"),
    ("projects", "live_grace_h"),
    ("projects", "live_check"),
)


def _columns(engine, table: str) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns(table)}


def test_migrate_adds_live_columns_before_the_cascade_select(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        for table, column in OLD_COLUMNS:
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        conn.execute(text(
            "INSERT INTO projects (id, name, root, extra_paths, enabled, protected_globs, "
            "frozen_globs, regenerate_on_conflict, auto_max_diff_lines, created_at, updated_at) "
            f"VALUES ('p1', 'old project', '/tmp/p1', '[]', 1, '', '', '[]', 400, '{NOW}', '{NOW}')"
        ))
        conn.execute(text(
            "INSERT INTO stories (id, title, description, acceptance, status, depends_on, "
            "created_by, kind, spec_version, spec_rejects, project_id, created_at, updated_at) "
            "VALUES ('s1', 't', '', '', 'failed', '[]', 'test', 'code', 1, 0, 'p1', :now, :now)"
        ), {"now": NOW})

    _migrate(engine)
    for table, column in OLD_COLUMNS:
        assert column in _columns(engine, table)
    _migrate(engine)  # idempotent
    for table, column in OLD_COLUMNS:
        assert column in _columns(engine, table)


# Columns _migrate deliberately does not re-add, with the claim the test checks.
NOT_NULL = ("not_null_no_default", "NOT NULL without a server default")
NOT_MIGRATED: dict[tuple[str, str], tuple[str, str]] = {
    ("app_settings", "key"): ("cannot_drop", "primary key"),
    ("app_settings", "value"): NOT_NULL,
    ("epic_events", "id"): ("cannot_drop", "primary key"),
    ("epic_events", "epic_id"): ("cannot_drop", "indexed"),
    ("epic_events", "kind"): NOT_NULL,
    ("epic_events", "data"): NOT_NULL,
    ("epic_events", "created_at"): NOT_NULL,
    ("epic_projects", "id"): ("cannot_drop", "primary key"),
    ("epic_projects", "epic_id"): ("cannot_drop", "unique, indexed"),
    ("epic_projects", "project_id"): ("cannot_drop", "unique, indexed"),
    ("epics", "id"): ("cannot_drop", "primary key"),
    ("epics", "title"): NOT_NULL,
    ("epics", "description"): NOT_NULL,
    ("epics", "status"): NOT_NULL,
    ("epics", "created_at"): NOT_NULL,
    ("epics", "updated_at"): NOT_NULL,
    ("human_tokens", "id"): ("cannot_drop", "primary key"),
    ("human_tokens", "label"): NOT_NULL,
    ("human_tokens", "token_hash"): ("cannot_drop", "unique"),
    ("human_tokens", "hint"): NOT_NULL,
    ("human_tokens", "created_at"): NOT_NULL,
    ("project_brief_versions", "id"): ("cannot_drop", "primary key"),
    ("project_brief_versions", "project_id"): ("cannot_drop", "unique, indexed"),
    ("project_brief_versions", "version"): ("cannot_drop", "unique"),
    ("project_brief_versions", "body"): NOT_NULL,
    ("project_brief_versions", "author"): NOT_NULL,
    ("project_brief_versions", "created_at"): NOT_NULL,
    ("project_scope_versions", "id"): ("cannot_drop", "primary key"),
    ("project_scope_versions", "project_id"): ("cannot_drop", "unique, indexed"),
    ("project_scope_versions", "version"): ("cannot_drop", "unique"),
    ("project_scope_versions", "in_scope"): NOT_NULL,
    ("project_scope_versions", "out_of_scope"): NOT_NULL,
    ("project_scope_versions", "boundaries"): NOT_NULL,
    ("project_scope_versions", "author"): NOT_NULL,
    ("project_scope_versions", "created_at"): NOT_NULL,
    ("providers", "id"): ("cannot_drop", "primary key"),
    ("providers", "display_name"): NOT_NULL,
    ("providers", "kind"): NOT_NULL,
    ("providers", "protected"): NOT_NULL,
    ("providers", "enabled"): NOT_NULL,
    ("providers", "created_at"): NOT_NULL,
    ("providers", "updated_at"): NOT_NULL,
    ("repos", "id"): ("cannot_drop", "primary key"),
    ("repos", "name"): ("cannot_drop", "unique, indexed"),
    ("repos", "clone_url"): NOT_NULL,
    ("repos", "default_branch"): NOT_NULL,
    ("repos", "write_allowed"): NOT_NULL,
    ("repos", "path_filter"): NOT_NULL,
    ("repos", "cred_kind"): NOT_NULL,
    ("repos", "status"): NOT_NULL,
    ("repos", "created_at"): NOT_NULL,
    ("repos", "updated_at"): NOT_NULL,
    ("schedule_firings", "id"): ("cannot_drop", "primary key"),
    ("schedule_firings", "schedule_id"): ("cannot_drop", "indexed"),
    ("schedule_firings", "fired_at"): NOT_NULL,
    ("schedule_firings", "outcome"): NOT_NULL,
    ("schedules", "id"): ("cannot_drop", "primary key"),
    ("schedules", "name"): NOT_NULL,
    ("schedules", "project_id"): ("cannot_drop", "indexed"),
    ("schedules", "cron"): NOT_NULL,
    ("schedules", "timezone"): NOT_NULL,
    ("schedules", "title"): NOT_NULL,
    ("schedules", "description"): NOT_NULL,
    ("schedules", "acceptance"): NOT_NULL,
    ("schedules", "kind"): NOT_NULL,
    ("schedules", "enabled"): NOT_NULL,
    ("schedules", "anchor_at"): NOT_NULL,
    ("schedules", "created_at"): NOT_NULL,
    ("schedules", "updated_at"): NOT_NULL,
    ("stories", "id"): ("cannot_drop", "primary key"),
    ("stories", "title"): NOT_NULL,
    ("stories", "description"): NOT_NULL,
    ("stories", "acceptance"): NOT_NULL,
    ("stories", "status"): ("cannot_drop", "indexed"),
    ("stories", "project_id"): ("cannot_drop", "indexed"),
    ("stories", "epic_id"): ("cannot_drop", "indexed"),
    ("stories", "promote_of_epic"): ("cannot_drop", "indexed"),
    ("stories", "created_by"): NOT_NULL,
    ("stories", "schedule_id"): ("cannot_drop", "indexed"),
    ("stories", "execution"): ("cannot_drop", "indexed"),
    ("stories", "parent_story_id"): ("cannot_drop", "indexed"),
    ("stories", "spec_version"): NOT_NULL,
    ("stories", "created_at"): NOT_NULL,
    ("stories", "updated_at"): NOT_NULL,
    ("projects", "id"): ("cannot_drop", "primary key"),
    ("projects", "name"): NOT_NULL,
    ("projects", "root"): NOT_NULL,
    ("projects", "extra_paths"): NOT_NULL,
    ("projects", "enabled"): NOT_NULL,
    ("projects", "primary_repo_id"): ("cannot_drop", "foreign key"),
    ("projects", "created_at"): NOT_NULL,
    ("projects", "updated_at"): NOT_NULL,
    ("provider_models", "id"): ("cannot_drop", "primary key"),
    ("provider_models", "provider_id"): ("cannot_drop", "foreign key, indexed"),
    ("provider_models", "model_id"): NOT_NULL,
    ("provider_models", "skill"): NOT_NULL,
    ("provider_models", "cost"): NOT_NULL,
    ("provider_models", "enabled"): NOT_NULL,
    ("story_events", "id"): ("cannot_drop", "primary key"),
    ("story_events", "story_id"): ("cannot_drop", "foreign key, indexed"),
    ("story_events", "kind"): NOT_NULL,
    ("story_events", "data"): NOT_NULL,
    ("story_events", "created_at"): NOT_NULL,
    ("story_notes", "id"): ("cannot_drop", "primary key"),
    ("story_notes", "story_id"): ("cannot_drop", "foreign key, indexed"),
    ("story_notes", "body"): NOT_NULL,
    ("story_notes", "author"): NOT_NULL,
    ("story_notes", "created_at"): NOT_NULL,
    ("builds", "id"): ("cannot_drop", "primary key"),
    ("builds", "project_id"): ("cannot_drop", "foreign key"),
    ("builds", "repo"): ("cannot_drop", "unique, indexed"),
    ("builds", "commit_sha"): NOT_NULL,
    ("builds", "image"): NOT_NULL,
    ("builds", "tag"): ("cannot_drop", "unique"),
    ("builds", "built_at"): NOT_NULL,
    ("builds", "received_at"): NOT_NULL,
    ("post_merge_runs", "id"): ("cannot_drop", "primary key"),
    ("post_merge_runs", "project_id"): ("cannot_drop", "foreign key, indexed"),
    ("post_merge_runs", "head_sha"): NOT_NULL,
    ("post_merge_runs", "status"): NOT_NULL,
    ("post_merge_runs", "started_at"): NOT_NULL,
    ("review_cycles", "id"): ("cannot_drop", "primary key"),
    ("review_cycles", "project_id"): ("cannot_drop", "unique, foreign key, indexed"),
    ("review_cycles", "from_sha"): NOT_NULL,
    ("review_cycles", "to_sha"): NOT_NULL,
    ("review_cycles", "status"): ("cannot_drop", "in the uq_review_cycles_one_open WHERE"),
    ("review_cycles", "opened_at"): NOT_NULL,
    ("train_batches", "id"): ("cannot_drop", "primary key"),
    ("train_batches", "project_id"): ("cannot_drop", "foreign key, indexed"),
    ("train_batches", "state"): NOT_NULL,
    ("train_batches", "story_ids"): NOT_NULL,
    ("train_batches", "red_runs"): NOT_NULL,
    ("train_batches", "created_at"): NOT_NULL,
    ("discard_records", "id"): ("cannot_drop", "primary key"),
    ("discard_records", "story_id"): ("cannot_drop", "indexed"),
    ("discard_records", "story_title"): NOT_NULL,
    ("discard_records", "action"): NOT_NULL,
    ("discard_records", "reason"): NOT_NULL,
    ("discard_records", "by"): NOT_NULL,
    ("discard_records", "actor_role"): NOT_NULL,
    ("discard_records", "created_at"): NOT_NULL,
    ("discard_records", "branch"): NOT_NULL,
    ("discard_records", "commit"): NOT_NULL,
    ("discard_records", "commit_count"): NOT_NULL,
    ("discard_records", "file_count"): NOT_NULL,
    ("discard_records", "lines_added"): NOT_NULL,
    ("discard_records", "lines_removed"): NOT_NULL,
    ("discard_records", "tree_hash"): NOT_NULL,
    ("discard_records", "diff"): NOT_NULL,
}

ALL_COLUMNS = [
    (table.name, column.name)
    for table in SQLModel.metadata.sorted_tables
    for column in table.columns
]


def test_not_migrated_entries_name_metadata_columns():
    assert set(NOT_MIGRATED) <= set(ALL_COLUMNS)
    assert {kind for kind, _ in NOT_MIGRATED.values()} <= {"cannot_drop", "not_null_no_default"}


@pytest.fixture(scope="module")
def template_db(tmp_path_factory):
    # create_all costs about 1 s on disk; each case copies this file instead
    path = tmp_path_factory.mktemp("template") / "template.db"
    engine = create_engine(f"sqlite:///{path}")
    SQLModel.metadata.create_all(engine)
    engine.dispose()
    return path


@pytest.mark.parametrize(("table", "column"), ALL_COLUMNS)
def test_migrate_re_adds_every_metadata_column(tmp_path, template_db, table, column):
    shutil.copyfile(template_db, tmp_path / "db.db")
    engine = create_engine(f"sqlite:///{tmp_path / 'db.db'}")
    entry = NOT_MIGRATED.get((table, column))
    if entry is not None:
        kind, _reason = entry
        if kind == "cannot_drop":
            with pytest.raises(OperationalError), engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
        else:
            meta = SQLModel.metadata.tables[table].columns[column]
            assert meta.nullable is False
            assert meta.server_default is None
        return

    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {column}"))
    _migrate(engine)
    assert column in _columns(engine, table)
    with Session(engine) as db:
        for mapper in SQLModel._sa_registry.mappers:
            db.exec(select(mapper.class_)).all()


def test_migrate_adds_startable_since_and_the_rebuild_keeps_it(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN startable_since"))

    _migrate(engine)
    assert "startable_since" in _columns(engine, "stories")

    with Session(engine) as db:
        db.add(models.Story(id="s1", title="t", startable_since=models.utcnow()))
        db.commit()
    query = text("SELECT startable_since FROM stories WHERE id='s1'")
    with engine.connect() as conn:
        before = conn.execute(query).scalar_one()
    _rebuild_stories(engine)
    with engine.connect() as conn:
        assert before and conn.execute(query).scalar_one() == before


def test_migrate_adds_resumed_turn_and_the_rebuild_keeps_it(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE stories DROP COLUMN resumed_turn"))

    _migrate(engine)
    assert "resumed_turn" in _columns(engine, "stories")

    with Session(engine) as db:
        db.add(models.Story(id="s1", title="t", resumed_turn=models.utcnow()))
        db.commit()
    query = text("SELECT resumed_turn FROM stories WHERE id='s1'")
    with engine.connect() as conn:
        before = conn.execute(query).scalar_one()
    _rebuild_stories(engine)
    with engine.connect() as conn:
        assert before and conn.execute(query).scalar_one() == before
