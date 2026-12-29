"""docs/examples/fubala-session-start.py, run as Claude Code runs it."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "docs" / "examples" / "fubala-session-start.py"
TOKEN = "dummy-hook-token"
PACK = "# Memory: my app\n- [m-1] owner rule: één regel"


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.mode, self.location, self.requests = "ok", "", []
        self.stop = threading.Event()
        self.address = f"http://127.0.0.1:{self.server_port}/api/v1"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.requests.append((self.path, self.headers.get("Authorization")))
        if server.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", server.location)
            self.end_headers()
            return
        self.send_response(501 if server.mode == "501" else 200)
        self.end_headers()
        if server.mode != "endless":
            self.wfile.write(json.dumps({"pack": PACK}).encode())
            return
        try:
            while not server.stop.wait(0.2):  # each byte arrives within any socket timeout
                self.wfile.write(b" ")
                self.wfile.flush()
        except OSError:
            pass


def _serve():
    server = Server()
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    return server


def _close(server):
    server.stop.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def server():
    instance = _serve()
    yield instance
    _close(instance)


def _git(cwd, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "my app&co"
    path.mkdir()
    _git(path, "init", "-q")
    return path


def _run(cwd, address, cache):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cache.parent),
        "XDG_CACHE_HOME": str(cache),
        "FUBALA_API_URL": address,
        "FUBALA_API_TOKEN": TOKEN,
    }
    result = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=cwd, env=env, capture_output=True, timeout=30
    )
    assert result.returncode == 0
    assert TOKEN.encode() not in result.stdout + result.stderr
    for path in cache.rglob("*"):
        assert TOKEN not in path.name
        assert not path.is_file() or TOKEN.encode() not in path.read_bytes()
    assert result.stderr == b""
    return result.stdout.decode("utf-8")


def _saved(cache):
    files = list((cache / "fubala").iterdir())
    assert len(files) == 1
    return files[0]


def test_success_prints_and_saves_the_pack(server, repo, tmp_path):
    cache = tmp_path / "cache"
    assert _run(repo, server.address, cache) == PACK + "\n"
    [(path, authorization)] = server.requests
    assert urlsplit(path).path == "/api/v1/memory/pack"
    assert parse_qs(urlsplit(path).query) == {"budget": ["2000"], "project": ["my app&co"]}
    assert authorization == f"Bearer {TOKEN}"
    saved = _saved(cache)
    assert saved.read_text(encoding="utf-8") == PACK
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved.parent.stat().st_mode) == 0o700


def test_outside_git_sends_no_project(server, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    _run(folder, server.address, tmp_path / "cache")
    assert parse_qs(urlsplit(server.requests[0][0]).query) == {"budget": ["2000"]}


def test_linked_worktree_uses_the_main_checkout_name(server, repo, tmp_path):
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "elsewhere"))
    _run(tmp_path / "elsewhere", server.address, tmp_path / "cache")
    assert parse_qs(urlsplit(server.requests[0][0]).query)["project"] == ["my app&co"]


def test_server_down_without_a_copy(repo, tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{sock.getsockname()[1]}/api/v1"
    out = _run(repo, address, tmp_path / "cache")
    assert out.count("\n") == 1
    assert "unreachable" in out and "no saved copy" in out and "get_start_pack" in out


def test_server_down_prints_the_saved_copy_with_its_date(repo, tmp_path):
    cache = tmp_path / "cache"
    server = _serve()
    try:
        _run(repo, server.address, cache)
    finally:
        _close(server)
    moment = datetime(2026, 1, 2, 3, 4, tzinfo=UTC).timestamp()
    os.utime(_saved(cache), (moment, moment))
    assert _run(repo, server.address, cache) == (
        f"Fubala memory: unreachable. Saved copy of 2026-01-02 03:04 UTC:\n{PACK}\n"
    )


@pytest.mark.parametrize(("mode", "reason"), [("501", "HTTP 501"), ("redirect", "HTTP 302")])
def test_http_failure_keeps_the_copy(server, repo, tmp_path, mode, reason):
    cache = tmp_path / "cache"
    _run(repo, server.address, cache)
    target = _serve()
    try:
        server.mode, server.location = mode, f"{target.address}/memory/pack"
        out = _run(repo, server.address, cache)
    finally:
        _close(target)
    assert out.startswith(f"Fubala memory: {reason}. Saved copy of ")
    assert out.endswith(f"\n{PACK}\n")
    assert _saved(cache).read_text(encoding="utf-8") == PACK
    assert target.requests == []


def test_endless_answer_stops_at_the_deadline(server, repo, tmp_path):
    server.mode = "endless"
    started = time.monotonic()
    out = _run(repo, server.address, tmp_path / "cache")
    assert time.monotonic() - started < 9  # 5 s deadline plus process start-up
    assert out.startswith("Fubala memory: unreachable, no saved copy.")


def test_unwritable_cache_still_prints_the_pack(server, repo, tmp_path):
    cache = tmp_path / "cache"
    cache.write_text("a file, so no directory can be made here, also not by root")
    assert _run(repo, server.address, cache) == PACK + "\n"
