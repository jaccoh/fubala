"""Build a legacy schema through the app's own engine (SQLite and Postgres alike)."""

from sqlalchemy import inspect, text

from app.config import get_settings
from app.db import make_engine


def engine():
    """The app's engine for the current settings. The caller must dispose it."""
    return make_engine(get_settings())


def dt(eng) -> str:
    """The date column type `_migrate` uses for this dialect."""
    return "DATETIME" if eng.dialect.name == "sqlite" else "TIMESTAMP"


def execute(sql, params=None):
    """Run one statement and return its rows (empty for statements without any)."""
    eng = engine()
    try:
        with eng.begin() as conn:
            res = conn.execute(text(sql), params or {})
            return res.fetchall() if res.returns_rows else []
    finally:
        eng.dispose()


def forget_migrations():
    """Drop the step record, so the next start migrates an aged database again."""
    execute("DROP TABLE IF EXISTS schema_migrations")


def drop_columns(table, cols):
    forget_migrations()
    eng = engine()
    try:
        with eng.begin() as conn:
            for col in cols:
                conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {col}")
    finally:
        eng.dispose()


def columns(table) -> set[str]:
    eng = engine()
    try:
        return {c["name"] for c in inspect(eng).get_columns(table)}
    finally:
        eng.dispose()
