"""The suite opens no database but its own (conftest.py), run in a child pytest."""

from __future__ import annotations

import contextlib
import os
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from conftest import _TMP_ROOT, _is_test_database
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND = Path(__file__).resolve().parents[1]
# one fast test that builds the app through the `client` fixture
CLIENT_TEST = "tests/test_blocked_filter.py"
MODES = [(), ("-n", "2")]


def _run(env_extra: dict[str, str], *args: str):
    env = {**os.environ, **env_extra}
    env.pop("FUBALA_TEST_DATABASE_URL", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
        cwd=BACKEND, env=env, capture_output=True, text=True, timeout=240,
    )  # fmt: skip


@contextlib.contextmanager
def _listener():
    """A TCP server that records every connection and closes it."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.1)
    seen: list = []
    stop = threading.Event()

    def accept() -> None:
        while not stop.is_set():
            try:
                conn, addr = server.accept()
            except TimeoutError:
                continue
            seen.append(addr)
            conn.close()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1], seen
    finally:
        stop.set()
        thread.join()
        server.close()


@pytest.mark.parametrize("mode", MODES, ids=["serial", "xdist"])
def test_suite_leaves_the_server_database_untouched(tmp_path, mode):
    live = tmp_path / "live.db"
    live.write_bytes(b"")
    with _listener() as (port, seen):
        r = _run(
            {
                "FUBALA_DATABASE_URL": f"postgresql://fubala:pw@127.0.0.1:{port}/live",
                "FUBALA_DATABASE_PATH": str(live),
            },
            *mode,
            CLIENT_TEST,
        )
    assert r.returncode == 0, r.stdout + r.stderr
    assert seen == []
    assert live.read_bytes() == b""


@pytest.mark.parametrize("mode", MODES, ids=["serial", "xdist"])
def test_foreign_engine_ends_the_session(tmp_path, mode):
    marker = tmp_path / "marker"
    r = _run({"FUBALA_PROBE_MARKER": str(marker)}, *mode, "tests/probe_foreign_engine.py")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "refused an engine for a non-test database" in r.stderr
    assert "127.0.0.1:1/live" in r.stderr
    assert "s3cretpw" not in r.stdout + r.stderr
    if not mode:
        assert r.returncode == 2
        assert not marker.exists()


def test_guard_allows_encoded_file_uri_under_tmp(tmp_path):
    db = tmp_path / "with space" / "src.db"
    db.parent.mkdir()
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE t AS SELECT 7 AS x")
    encoded = str(db).replace(" ", "%20")
    url = make_url(f"sqlite:///file:{encoded}?mode=ro&uri=true")
    assert _is_test_database(url)
    engine = create_engine(url)
    try:
        with engine.connect() as c:
            assert c.execute(text("SELECT x FROM t")).scalar() == 7
    finally:
        engine.dispose()


def test_guard_allows_plain_file_uri_under_tmp(tmp_path):
    db = tmp_path / "src.db"
    assert _is_test_database(make_url(f"sqlite:///file:{db}?mode=ro&uri=true"))


@pytest.mark.parametrize(
    "name",
    [
        "/nonexistent/live.db",
        f"{_TMP_ROOT}/../fubala-live.db",
        f"{_TMP_ROOT}/%2e%2e/fubala-live.db",
        f"//otherhost{_TMP_ROOT}/x.db",
    ],
    ids=["outside", "dotdot", "encoded-dotdot", "authority"],
)
def test_guard_refuses_foreign_file_uri(name):
    # predicate only: a refused engine would end the session
    assert not _is_test_database(make_url(f"sqlite:///file:{name}?mode=ro&uri=true"))


def test_guard_refuses_file_uri_without_uri_flag():
    assert not _is_test_database(make_url(f"sqlite:///file:{_TMP_ROOT}/x.db?mode=ro"))
