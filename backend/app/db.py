"""Database engine and helpers."""

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import event
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.pool import NullPool
from sqlmodel import Session, SQLModel, create_engine

from . import models  # noqa: F401  (registers tables)
from .config import Settings
from .memory_models import memory_metadata

logger = logging.getLogger(__name__)

# A writer waits this long for the lock before "database is locked".
SQLITE_BUSY_TIMEOUT_S = 30

# The pool covers every thread that can hold a session at once, so a request
# never waits on the pool behind parked work (12 Nov 2026: 5 + 10 held by
# nested checkouts, every caller hung for the 30 s default timeout):
#     anyio threadpool tokens (sync endpoints, the auth middleware)   40
#   + asyncio default executor max_workers, min(32, cpu + 4)          32
#   + runner gitea pool (_gitea_pool)                                   2
#   + runner memory pool (_memory_pool)                                 1
#   + loop-side runner code (one session, one nested settings read)     2
#   = 77 = POOL_SIZE + POOL_MAX_OVERFLOW
# The /health readiness thread (single-flight) is not counted: it runs on its
# own NullPool engine (make_ready_engine), never on a shared-pool slot.
# Slots already cap the work and SQLite connections are cheap, so the pool is
# sized up rather than capped. A pool wait longer than POOL_TIMEOUT_S is a
# bug: it raises, and the API answers 503 "database busy" instead of hanging.
POOL_SIZE = 20
POOL_MAX_OVERFLOW = 57
POOL_TIMEOUT_S = 5

# Postgres uses the same pool budget (POOL_SIZE + POOL_MAX_OVERFLOW = 77, one
# server pod, worker pods use no DB), plus one readiness NullPool connection:
# the server needs max_connections >= 100 (77 + 1 + headroom).
PG_CONNECT_TIMEOUT_S = 5
# readiness connect timeout: at or below health.READY_TIMEOUT_S
READY_CONNECT_TIMEOUT_S = 2
_PG_DRIVERNAMES = {"postgresql", "postgres", "postgresql+psycopg"}


def make_engine(settings: Settings) -> Engine:
    if settings.database_url:
        return _make_pg_engine(settings.database_url)
    path = Path(settings.database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": SQLITE_BUSY_TIMEOUT_S},
        pool_size=POOL_SIZE,
        max_overflow=POOL_MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_S,
    )
    event.listen(engine, "connect", _sqlite_pragmas)
    _track_pool_full(engine)
    return engine


def _track_pool_full(engine: Engine) -> None:
    """engine.pool_full_since: monotonic time the shared pool became full
    (every slot checked out), None while any slot is free. Any checkin clears
    it, so readiness can tell a stuck pool from a momentarily full one."""
    engine.pool_full_since = None
    pool = engine.pool

    def on_checkout(_dbapi, _record, _proxy) -> None:
        if engine.pool_full_since is None and pool.checkedout() >= pool.size() + pool._max_overflow:
            engine.pool_full_since = time.monotonic()

    def on_checkin(_dbapi, _record) -> None:
        engine.pool_full_since = None

    event.listen(engine, "checkout", on_checkout)
    event.listen(engine, "checkin", on_checkin)


def make_ready_engine(settings: Settings) -> Engine:
    """Engine for the /health readiness SELECT 1: same target as make_engine,
    NullPool (a fresh connection per probe, nothing shared with the main pool)."""
    if settings.database_url:
        return create_engine(
            _pg_url(settings.database_url),
            connect_args={"connect_timeout": READY_CONNECT_TIMEOUT_S},
            poolclass=NullPool,
        )
    path = Path(settings.database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": READY_CONNECT_TIMEOUT_S},
        poolclass=NullPool,
    )


def _pg_url(raw_url: str):
    try:
        url = make_url(raw_url)
    except Exception:
        # never echo the raw URL: it carries the password
        raise ValueError("FUBALA_DATABASE_URL is not a valid database URL") from None
    if url.drivername not in _PG_DRIVERNAMES:
        raise ValueError(
            f"FUBALA_DATABASE_URL: unsupported scheme {url.drivername!r}; "
            "use postgresql:// or postgresql+psycopg://"
        )
    return url.set(drivername="postgresql+psycopg")


def _make_pg_engine(raw_url: str) -> Engine:
    url = _pg_url(raw_url)
    logger.info("Database: %s", url.render_as_string(hide_password=True))
    engine = create_engine(
        url,
        connect_args={"connect_timeout": PG_CONNECT_TIMEOUT_S},
        pool_size=POOL_SIZE,
        max_overflow=POOL_MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_S,
        pool_pre_ping=True,
    )
    _track_pool_full(engine)
    return engine


def _sqlite_pragmas(dbapi_connection, _connection_record) -> None:
    """WAL on every connection: readers never wait on the writer and the
    writer never waits on readers. The rollback journal (journal_mode=delete)
    made them block each other, and with the driver's 5 s default a busy
    minute raised "database is locked" and stopped the scheduler loop
    (26 Oct 02:52Z and 07:00Z). WAL persists in the file; /data is local
    ext4 (WAL needs a local filesystem). synchronous=NORMAL is the WAL-safe
    setting: durable at checkpoints, no fsync per commit."""
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_S * 1000}")
    cursor.close()


def init_db(engine: Engine) -> None:
    SQLModel.metadata.create_all(engine)
    if engine.dialect.name == "postgresql":
        memory_metadata.create_all(engine)


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """Context manager yielding a SQLModel Session with autocommit."""
    db = Session(engine)
    # work that must not run while the session is open (git)
    db.info["after_close"] = []
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
        for callback in db.info["after_close"]:
            try:
                callback()
            except Exception:
                logger.exception("after-close callback failed")
