"""Server memory after many story list calls, on a temporary SQLite database.

Run from backend/:
    uv run python tools/list_memory.py [--stories N] [--text-kb N] [--calls N]

Three legs, one server each: full list without MALLOC_ARENA_MAX, full list
with it, light list with it. Never touches a configured database (Linux only).
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from sqlmodel import Session  # noqa: E402

from app.config import Settings  # noqa: E402
from app.db import init_db, make_engine  # noqa: E402
from app.models import Story, StoryStatus  # noqa: E402

CONCURRENCY = 4
LEGS = (("full", None), ("full", "2"), ("light", "2"))


def seed(path: Path, stories: int, text_kb: int) -> None:
    engine = make_engine(Settings(database_path=path, database_url=""))
    init_db(engine)
    unit = text_kb * 1024 // 22  # description 3, acceptance 1, spec 6, verify 4, review 8
    with Session(engine) as db:
        for i in range(stories):
            db.add(
                Story(
                    title=f"story {i} with a title of a realistic length",
                    status=StoryStatus.DONE,
                    description="d" * 3 * unit,
                    acceptance="a" * unit,
                    spec="s" * 6 * unit,
                    verify_result=json.dumps(
                        {"passed": True, "command": "pytest", "attempts": 1,
                         "output": "o" * 4 * unit}
                    ),
                    ai_review="r" * 8 * unit,
                )
            )
        db.commit()
    engine.dispose()


def rss_mb(pid: int) -> int:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) // 1024
    raise RuntimeError("no VmRSS")


def leg(database: Path, view: str, arenas: str | None, calls: int) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ)
    env.pop("MALLOC_ARENA_MAX", None)
    if arenas:
        env["MALLOC_ARENA_MAX"] = arenas
    env.pop("FUBALA_DATABASE_URL", None)
    env.pop("FUBALA_API_TOKEN", None)
    env |= {
        # empty also wins over a backend/.env that names a database
        "FUBALA_DATABASE_URL": "",
        "FUBALA_DATABASE_PATH": str(database),
        "FUBALA_HOST": "127.0.0.1",
        "FUBALA_PORT": str(port),
    }
    log = database.with_suffix(".log")
    with log.open("w") as out:
        server = subprocess.Popen(
            [sys.executable, "-m", "app"], cwd=BACKEND, env=env, stdout=out, stderr=out
        )
    try:
        base = f"http://127.0.0.1:{port}/api/v1"
        deadline = time.monotonic() + 60
        while True:
            try:
                httpx.get(f"{base}/health", timeout=5).raise_for_status()
                break
            except httpx.HTTPError:
                if server.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"server did not start:\n{log.read_text()}") from None
                time.sleep(0.2)
        url = f"{base}/stories" + ("?view=light" if view == "light" else "")
        before = rss_mb(server.pid)

        def call(_: int) -> int:
            response = httpx.get(url, timeout=300)
            response.raise_for_status()
            return len(response.content)

        with ThreadPoolExecutor(CONCURRENCY) as pool:
            size = list(pool.map(call, range(calls)))[-1]
        print(
            f"{view} list, MALLOC_ARENA_MAX={arenas or 'unset'}: body {size / 1e6:.2f} MB, "
            f"RSS before {before} MB, after {calls} calls {rss_mb(server.pid)} MB",
            flush=True,
        )
    finally:
        server.terminate()
        try:
            server.wait(30)
        except subprocess.TimeoutExpired:
            server.kill()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stories", type=int, default=500)
    parser.add_argument("--text-kb", type=int, default=22)
    parser.add_argument("--calls", type=int, default=200)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        database = Path(tmp) / "list_memory.db"
        seed(database, args.stories, args.text_kb)
        print(f"{args.stories} stories, about {args.text_kb} KB of text each", flush=True)
        for view, arenas in LEGS:
            leg(database, view, arenas, args.calls)


if __name__ == "__main__":
    main()
