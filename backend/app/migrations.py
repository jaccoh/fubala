"""Numbered schema migrations, recorded in `schema_migrations`.

A model change needs a new step in STEPS. A step takes a Connection and must
not commit; it checks before it adds, because the baseline builds from the
current models."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, inspect, select
from sqlalchemy.engine import Connection, Engine

from .db import init_db
from .models import utcnow

logger = logging.getLogger(__name__)

# its own MetaData: SQLModel.metadata holds the application tables only
_metadata = MetaData()
schema_migrations = Table(
    "schema_migrations",
    _metadata,
    Column("number", Integer, primary_key=True, autoincrement=False),
    Column("name", String, nullable=False),
    Column("applied_at", DateTime, nullable=False),
)


def _baseline(bind: Engine | Connection) -> None:
    from .main import _migrate  # lazy: main imports this module

    init_db(bind)
    _migrate(bind)


# (number, name, step), ascending; a recorded step never runs again
STEPS = [(1, "baseline", _baseline)]


@contextmanager
def _transaction(engine: Engine) -> Iterator[Connection]:
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            # the driver would commit DDL on its own
            conn.exec_driver_sql("BEGIN")
        yield conn


def _record(conn: Connection, number: int, name: str) -> None:
    _metadata.create_all(conn)
    conn.execute(
        schema_migrations.insert().values(number=number, name=name, applied_at=utcnow())
    )


def run(engine: Engine) -> None:
    """Bring the database up to date. Each step and its record share one
    transaction; a new database is built and marked in a single one."""
    tables = set(inspect(engine).get_table_names())
    if not {"stories", schema_migrations.name} & tables:
        with _transaction(engine) as conn:
            init_db(conn)
            for number, name, _step in STEPS:
                _record(conn, number, name)
        return

    done: set[int] = set()
    if schema_migrations.name in tables:
        with engine.connect() as conn:
            done = set(conn.execute(select(schema_migrations.c.number)).scalars())
    newest = max(number for number, _name, _step in STEPS)
    if done and max(done) > newest:
        logger.warning(
            "database is at migration step %d, this code knows up to %d: starting anyway",
            max(done),
            newest,
        )
    for number, name, step in STEPS:
        if number in done:
            continue
        try:
            if number == 1 and engine.dialect.name == "sqlite":
                # not atomic: the table rebuilds switch foreign keys off, which
                # needs no open transaction. Idempotent, recorded on success.
                step(engine)
                with _transaction(engine) as conn:
                    _record(conn, number, name)
            else:
                with _transaction(engine) as conn:
                    step(conn)
                    _record(conn, number, name)
        except Exception as exc:
            raise RuntimeError(f"migration step {number} ({name}) failed") from exc
        logger.info("migration step %d (%s) done", number, name)
