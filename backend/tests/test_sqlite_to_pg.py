import importlib.util
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlmodel import Session

from app import migrations
from app.config import Settings
from app.db import init_db, make_engine
from app.models import (
    Project,
    Provider,
    ProviderModel,
    Repo,
    Story,
    StoryNote,
    TrainBatch,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("FUBALA_TEST_DATABASE_URL"), reason="needs FUBALA_TEST_DATABASE_URL"
)

_spec = importlib.util.spec_from_file_location(
    "sqlite_to_pg", Path(__file__).resolve().parent.parent / "tools" / "sqlite_to_pg.py"
)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)


@pytest.fixture
def sqlite_path(tmp_path):
    path = tmp_path / "src.db"
    engine = make_engine(Settings(database_path=path, database_url=""))
    init_db(engine)
    with Session(engine) as db:
        db.add(Provider(id="p", display_name="P", kind="echo", enabled=False))
        db.add(Story(id="s", title="story", depends_on='["a", "b"]'))
        db.add(Repo(id="r", name="repo", clone_url="http://git/r.git", write_allowed=True))
        db.commit()
        db.add(
            Project(
                id="pr",
                name="proj",
                root="/tmp/p",
                primary_repo_id="r",
                enabled=False,
                created_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            )
        )
        db.commit()
        db.add(TrainBatch(id="tb", project_id="pr", story_ids='["s", "a"]'))
        db.add(ProviderModel(provider_id="p", model_id="m", enabled=False))
        db.add(StoryNote(story_id="s", body="note"))
        db.add(StoryNote(story_id="s", body="second"))
        db.commit()
    engine.dispose()
    return path


def _run(sqlite_path, *extra):
    return tool.main(
        ["--sqlite", str(sqlite_path), "--pg-url", os.environ["FUBALA_DATABASE_URL"], *extra]
    )


def test_copy_verifies(sqlite_path, capsys):
    assert _run(sqlite_path) == 0
    out = capsys.readouterr().out
    assert "stories: sqlite=1 pg=1" in out
    assert "MISMATCH" not in out


def test_copy_of_a_marked_file_leaves_the_target_unmarked(sqlite_path):
    engine = make_engine(Settings(database_path=sqlite_path, database_url=""))
    with engine.begin() as conn:
        migrations._record(conn, 1, "baseline")
    engine.dispose()
    target = make_engine(Settings())
    migrations.run(target)  # the target is marked too, as after a first start

    assert _run(sqlite_path) == 0

    with target.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM schema_migrations")).scalar_one() == 0
    target.dispose()


def test_tampered_row_is_a_mismatch(sqlite_path, capsys):
    assert _run(sqlite_path) == 0
    pg = make_engine(Settings(database_url=os.environ["FUBALA_DATABASE_URL"]))
    with pg.begin() as conn:
        conn.execute(text("UPDATE story_notes SET body='tampered' WHERE id=1"))
    pg.dispose()
    capsys.readouterr()
    assert _run(sqlite_path, "--verify-only") == 1
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("story_notes:") and line.endswith("MISMATCH") for line in lines)


def test_second_run_same_result_and_sequence_reset(sqlite_path, capsys):
    assert _run(sqlite_path) == 0
    first = capsys.readouterr().out
    assert _run(sqlite_path) == 0
    assert capsys.readouterr().out == first
    pg = make_engine(Settings(database_url=os.environ["FUBALA_DATABASE_URL"]))
    with Session(pg) as db:
        note = StoryNote(story_id="s", body="third")
        db.add(note)
        db.commit()
        assert note.id == 3
    pg.dispose()
