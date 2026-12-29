"""The suite opens no database but its own (conftest.py), run in a child pytest."""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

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
