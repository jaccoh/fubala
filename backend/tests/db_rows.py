"""Row staging for tests: write and read through the app engine, so the same
test runs on SQLite and on Postgres (FUBALA_TEST_DATABASE_URL)."""

import time

from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.config import get_settings
from app.db import make_engine


def _engine(db_path):
    settings = get_settings()
    if db_path is not None:
        # a Postgres URL in the env wins inside make_engine
        settings = settings.model_copy(update={"database_path": str(db_path)})
    return make_engine(settings)


def write_sql(db_path, sql: str, **params) -> None:
    """Run one write with :named params. The runner's engine is live in
    another thread, so retry while it holds a write lock."""
    engine = _engine(db_path)
    deadline = time.time() + 10
    try:
        while True:
            try:
                with engine.begin() as conn:
                    conn.execute(text(sql), params)
                return
            except OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
    finally:
        engine.dispose()


def force_row(db_path, table: str, row_id: str, **columns) -> None:
    """UPDATE `table` SET columns WHERE id=row_id."""
    if not columns:
        return
    sets = ", ".join(f"{c}=:{c}" for c in columns)
    write_sql(
        db_path,
        f"UPDATE {table} SET {sets} WHERE id=:_row_id",
        **columns,
        _row_id=row_id,
    )


def read_rows(db_path, sql: str, **params) -> list[tuple]:
    """Run a SELECT with :named params and return the rows as tuples."""
    engine = _engine(db_path)
    try:
        with engine.connect() as conn:
            return [tuple(r) for r in conn.execute(text(sql), params).fetchall()]
    finally:
        engine.dispose()
