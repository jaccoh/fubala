import logging

import pytest
from sqlalchemy import event

from app.config import Settings
from app.db import (
    POOL_MAX_OVERFLOW,
    POOL_SIZE,
    _sqlite_pragmas,
    make_engine,
)

URL = "postgresql+psycopg://fubala:s3cretpw@db.example:5432/fubala"


def test_pg_engine_dialect_pool_and_no_pragmas():
    engine = make_engine(Settings(database_url=URL))
    assert engine.dialect.name == "postgresql"
    assert engine.dialect.driver == "psycopg"
    assert engine.pool.size() == POOL_SIZE
    assert engine.pool._max_overflow == POOL_MAX_OVERFLOW
    assert engine.pool._pre_ping is True
    assert not event.contains(engine, "connect", _sqlite_pragmas)


@pytest.mark.parametrize("scheme", ["postgresql", "postgres"])
def test_pg_scheme_normalised(scheme):
    url = URL.replace("postgresql+psycopg", scheme)
    engine = make_engine(Settings(database_url=url))
    assert engine.dialect.driver == "psycopg"


def test_unsupported_scheme_raises_without_password():
    with pytest.raises(ValueError) as exc:
        make_engine(Settings(database_url="mysql://u:s3cretpw@h/db"))
    assert "s3cretpw" not in str(exc.value)


def test_pg_url_logged_masked(caplog):
    with caplog.at_level(logging.INFO, logger="app.db"):
        make_engine(Settings(database_url=URL))
    assert "***" in caplog.text
    assert "s3cretpw" not in caplog.text


def test_empty_url_is_sqlite(tmp_path):
    engine = make_engine(Settings(database_path=tmp_path / "x.db", database_url=""))
    assert engine.dialect.name == "sqlite"
    assert event.contains(engine, "connect", _sqlite_pragmas)
