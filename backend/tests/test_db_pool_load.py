"""DB pool under load: the health probes never wait on the pool.

12 Nov 2026 incident: ~4.4 GET /stories/{id} per second exhausted the
QueuePool (5 + 10, timeout 30 s); /health and /health/live timed out on the
kubelet deadline and the pod stayed NotReady. These tests measure the pool
(checkout/checkin listeners: hold time per checkout, peak checked out) and pin
the fix:
- /health/live answers from memory (no checkout at all),
- /health fails within 2 s with the pool exhausted, a guarded API call gets a
  fast 503 instead of a 30 s hang,
- 50 concurrent and 5 req/s GET /stories/{id} keep both probes under 1 s,
- 50 queued stories at boot never check out the whole pool.

FUBALA_LOAD_SECONDS sets the 5 req/s run length (suite default 10).
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import threading
import time
from pathlib import Path

import httpx
from conftest import MINIMAL_SPEC
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.db import POOL_TIMEOUT_S, init_db, session_scope
from app.main import create_app
from app.models import Story, StoryEvent, StoryNote, StoryStatus
from app.providers import Delta, Usage
from app.settings_store import save_settings

LOAD_SECONDS = float(os.environ.get("FUBALA_LOAD_SECONDS", "10"))
PROBE_LIMIT_S = 1.0


class PoolProbe:
    """Checkout/checkin listeners: hold time per checkout and the peak number
    of connections checked out at once."""

    def __init__(self, engine) -> None:
        self.lock = threading.Lock()
        self.out = 0
        self.peak = 0
        self.checkouts = 0
        self.holds: list[float] = []
        self._started: dict[int, float] = {}
        event.listen(engine, "checkout", self._checkout)
        event.listen(engine, "checkin", self._checkin)

    def _checkout(self, _dbapi, record, _proxy) -> None:
        with self.lock:
            self.out += 1
            self.checkouts += 1
            self.peak = max(self.peak, self.out)
            self._started[id(record)] = time.perf_counter()

    def _checkin(self, _dbapi, record) -> None:
        with self.lock:
            self.out -= 1
            started = self._started.pop(id(record), None)
            if started is not None:
                self.holds.append(time.perf_counter() - started)

    def report(self, label: str) -> str:
        holds = sorted(self.holds) or [0.0]
        line = (
            f"[{label}] checkouts={self.checkouts} peak_checked_out={self.peak} "
            f"hold_ms p50={statistics.median(holds) * 1000:.1f} "
            f"p95={holds[int(0.95 * (len(holds) - 1))] * 1000:.1f} "
            f"max={holds[-1] * 1000:.1f}"
        )
        print(line)
        return line


def pool_total(engine) -> int:
    return engine.pool.size() + engine.pool._max_overflow


def seeded_app(tmp_path: Path, monkeypatch):
    """App on a tmp DB (no lifespan, no runner) with one story carrying 2,000
    events and 200 notes: the body GET /stories/{id} embeds."""
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "pool.db"))
    app = create_app()
    engine = app.state.engine
    init_db(engine)
    with session_scope(engine) as db:
        story = Story(title="load", status=StoryStatus.HUMAN_REVIEW, spec="## Goal\nx\n")
        db.add(story)
        db.flush()
        sid = story.id
        for i in range(2000):
            kind = "note" if i % 10 == 0 else "round"
            data = {"text": f"event {i} " + "x" * 200, "by": "fubala"}
            db.add(StoryEvent(story_id=sid, kind=kind, data=json.dumps(data)))
        for i in range(200):
            db.add(StoryNote(story_id=sid, body=f"note {i} " + "y" * 300))
    return app, sid


def client_for(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def timed_get(client: httpx.AsyncClient, path: str) -> tuple[int, float]:
    started = time.perf_counter()
    res = await client.get(path)
    return res.status_code, time.perf_counter() - started


async def probe_health(client, stop: asyncio.Event, out: list[tuple[str, int, float]]) -> None:
    """Both probes every 100 ms until `stop`, as the kubelet would."""
    while not stop.is_set():
        for path in ("/api/v1/health", "/api/v1/health/live"):
            status, elapsed = await timed_get(client, path)
            out.append((path, status, elapsed))
        await asyncio.sleep(0.1)


def assert_probes_fast(probes: list[tuple[str, int, float]]) -> None:
    assert probes, "no health probe ran"
    worst = max(p[2] for p in probes)
    print(f"health probes={len(probes)} max_ms={worst * 1000:.1f}")
    assert all(p[1] == 200 for p in probes), [p for p in probes if p[1] != 200][:5]
    assert worst < PROBE_LIMIT_S, f"slowest probe {worst:.2f}s"


def test_liveness_makes_no_pool_checkout(tmp_path, monkeypatch):
    app, _ = seeded_app(tmp_path, monkeypatch)
    probe = PoolProbe(app.state.engine)

    async def scenario() -> None:
        async with client_for(app) as client:
            for _ in range(5):
                assert (await client.get("/api/v1/health/live")).status_code == 200

    asyncio.run(scenario())
    assert probe.checkouts == 0


def test_readiness_makes_no_shared_pool_checkout(tmp_path, monkeypatch):
    app, _ = seeded_app(tmp_path, monkeypatch)
    probe = PoolProbe(app.state.engine)

    async def scenario() -> None:
        async with client_for(app) as client:
            for _ in range(5):
                assert (await client.get("/api/v1/health")).status_code == 200

    asyncio.run(scenario())
    assert probe.checkouts == 0


def test_readiness_caches_select_one(tmp_path, monkeypatch):
    """Two probes within READY_CACHE_S cause one SELECT 1; one in the stale
    window answers at once and refreshes in the background; an older one waits
    for a new SELECT 1."""
    from app.routers import health

    app, _ = seeded_app(tmp_path, monkeypatch)
    now = [0.0]
    monkeypatch.setattr(health, "_clock", lambda: now[0])
    gate = threading.Event()
    gate.set()
    count = [0]

    def on_execute(_conn, _cursor, statement, *_rest) -> None:
        if statement.strip() == "SELECT 1":
            count[0] += 1
            assert gate.wait(10)

    event.listen(app.state.ready_engine, "before_cursor_execute", on_execute)

    async def scenario() -> None:
        async with client_for(app) as client:
            now[0] = 0.0
            assert (await client.get("/api/v1/health")).status_code == 200
            now[0] = 1.0
            assert (await client.get("/api/v1/health")).status_code == 200
            # without the cache a refresh would start here; give it time to run
            await asyncio.sleep(0.3)
            assert app.state.ready_check.done()
            assert count[0] == 1

            gate.clear()
            now[0] = 3.0
            status, elapsed = await timed_get(client, "/api/v1/health")
            assert status == 200 and elapsed < PROBE_LIMIT_S, (status, elapsed)
            gate.set()
            deadline = time.monotonic() + 5
            while not app.state.ready_check.done():
                assert time.monotonic() < deadline, "refresh never finished"
                await asyncio.sleep(0.01)
            assert count[0] == 2

            now[0] = 10.0
            assert (await client.get("/api/v1/health")).status_code == 200
            assert count[0] == 3

    asyncio.run(scenario())


class SelectOneCounter:
    """Counts bare `SELECT 1` statements on an engine (only /health issues one)."""

    def __init__(self, engine) -> None:
        self.count = 0
        event.listen(engine, "before_cursor_execute", self._execute)

    def _execute(self, _conn, _cursor, statement, *_rest) -> None:
        if statement.strip() == "SELECT 1":
            self.count += 1


def test_50_concurrent_story_gets_keep_health_fast(tmp_path, monkeypatch):
    """/health answers from its cached result while 50 GETs hold the pool: no
    shared-pool checkout, no SELECT 1, and before any GET completes. Asserts
    the mechanism, not a wall-clock bound."""
    import anyio.to_thread

    from app.routers import health

    app, sid = seeded_app(tmp_path, monkeypatch)
    monkeypatch.setattr(health, "_clock", lambda: 0.0)
    engine = app.state.engine
    probe = PoolProbe(engine)
    selects = [SelectOneCounter(engine), SelectOneCounter(app.state.ready_engine)]
    gate = threading.Event()
    arrivals = [0]
    target = [0]
    enough = asyncio.Event()

    async def scenario() -> list[httpx.Response]:
        loop = asyncio.get_running_loop()

        def arrive() -> None:
            arrivals[0] += 1
            if arrivals[0] >= target[0]:
                enough.set()

        def on_execute(_conn, _cursor, statement, *_rest) -> None:
            if "story_events" in statement:
                loop.call_soon_threadsafe(arrive)
                assert gate.wait(120)

        event.listen(engine, "before_cursor_execute", on_execute)
        async with client_for(app) as client:
            assert (await client.get("/api/v1/health")).status_code == 200  # prime
            # get_story (sync endpoint) and the auth middleware share anyio's
            # default thread limiter: at most N GETs hold a connection at once,
            # and N < pool_total, so the pool is never full
            select_counts = [s.count for s in selects]
            n = anyio.to_thread.current_default_thread_limiter().total_tokens
            target[0] = min(50, n)
            tasks = [
                asyncio.create_task(client.get(f"/api/v1/stories/{sid}")) for _ in range(50)
            ]
            try:
                # exact: blocked threads cannot move on
                await asyncio.wait_for(enough.wait(), 60)
                checkouts = probe.checkouts
                for path in ("/api/v1/health", "/api/v1/health/live"):
                    for _ in range(5):
                        res = await asyncio.wait_for(client.get(path), 30)
                        assert res.status_code == 200, (path, res.status_code)
                assert not any(t.done() for t in tasks), "a GET finished before the probes"
                assert probe.checkouts == checkouts
                assert [s.count for s in selects] == select_counts
            finally:
                gate.set()
            results = await asyncio.gather(*tasks)
            assert n < pool_total(engine)
            return results

    results = asyncio.run(scenario())
    probe.report("50 concurrent")
    assert [r.status_code for r in results] == [200] * 50
    assert probe.peak <= target[0] < pool_total(engine)


def test_5_rps_story_gets_keep_health_fast(tmp_path, monkeypatch):
    """The incident load (~4.4/s, rounded up), open loop: a request is fired
    every 200 ms whether or not the earlier ones answered."""
    app, sid = seeded_app(tmp_path, monkeypatch)
    probe = PoolProbe(app.state.engine)
    probes: list[tuple[str, int, float]] = []

    async def scenario() -> list[tuple[int, float]]:
        async with client_for(app) as client:
            stop = asyncio.Event()
            prober = asyncio.create_task(probe_health(client, stop, probes))
            tasks = []
            started = time.perf_counter()
            while time.perf_counter() - started < LOAD_SECONDS:
                tasks.append(asyncio.create_task(timed_get(client, f"/api/v1/stories/{sid}")))
                await asyncio.sleep(0.2)
            results = await asyncio.gather(*tasks)
            stop.set()
            await prober
            return results

    results = asyncio.run(scenario())
    probe.report(f"5 req/s for {LOAD_SECONDS:.0f}s")
    latencies = sorted(r[1] for r in results)
    print(
        f"story gets n={len(results)} p50_ms={statistics.median(latencies) * 1000:.1f} "
        f"max_ms={latencies[-1] * 1000:.1f}"
    )
    # a QueuePool TimeoutError would surface as a 503 (or a 500 before the fix)
    assert [r[0] for r in results] == [200] * len(results)
    assert_probes_fast(probes)


def test_exhausted_pool_fails_fast(tmp_path, monkeypatch):
    """Every pool connection checked out by the test: readiness 503 within
    2 s, liveness 200 from memory, a guarded GET a 503 after pool_timeout
    instead of a 30 s hang."""
    app, sid = seeded_app(tmp_path, monkeypatch)
    engine = app.state.engine
    held = [engine.pool.connect() for _ in range(pool_total(engine))]

    async def scenario() -> None:
        async with client_for(app) as client:
            status, elapsed = await timed_get(client, "/api/v1/health")
            assert status == 503 and elapsed <= 2.5, (status, elapsed)
            res = await client.get("/api/v1/health")  # single-flight: at once
            assert res.status_code == 503
            assert res.json()["status"] == "unhealthy"
            status, elapsed = await timed_get(client, "/api/v1/health/live")
            assert status == 200 and elapsed < PROBE_LIMIT_S, (status, elapsed)
            started = time.perf_counter()
            res = await client.get(f"/api/v1/stories/{sid}")
            elapsed = time.perf_counter() - started
            assert res.status_code == 503, res.text
            assert res.json() == {"detail": "database busy"}
            assert res.headers["retry-after"] == "1"
            assert elapsed <= POOL_TIMEOUT_S + 1, elapsed

    try:
        asyncio.run(scenario())
    finally:
        for conn in held:
            conn.close()
    # the pool is back: readiness recovers once the stuck check has drained
    with TestClient(app) as client:
        deadline = time.monotonic() + POOL_TIMEOUT_S + 2
        while client.get("/api/v1/health").status_code != 200:
            assert time.monotonic() < deadline, "readiness never recovered"
            time.sleep(0.1)


class BlockingGateway:
    """Every model call blocks until `release` is set."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.active = 0

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None, **kw):
        self.active += 1
        try:
            while not self.release.is_set():
                await asyncio.sleep(0.05)
        finally:
            self.active -= 1
        yield Delta(text=MINIMAL_SPEC)
        yield Usage(prompt_tokens=1, completion_tokens=1)


def test_boot_with_50_queued_stories_keeps_health_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "boot.db"))
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    with TestClient(create_app()) as client:
        client.patch("/api/v1/settings", json={"story_poll_interval": 0.05, "model_slots": 2})
        ids = [
            client.post("/api/v1/stories", json={"title": f"boot {i}"}).json()["id"]
            for i in range(50)
        ]
        engine = client.app.state.engine
        save_settings(engine, {"story_poll_interval": 0.05, "model_slots": 2})
        with session_scope(engine) as db:
            for sid in ids:
                story = db.get(Story, sid)
                story.status = StoryStatus.QUEUED
                db.add(story)

    from app.routers import health

    monkeypatch.setattr(health, "_clock", lambda: 0.0)
    gateway = BlockingGateway()
    app = create_app(gateway=gateway)
    probe = PoolProbe(app.state.engine)
    selects = [SelectOneCounter(app.state.engine), SelectOneCounter(app.state.ready_engine)]
    try:
        with TestClient(app) as client:
            runner = client.app.state.story_runner
            pool = runner._model_pool
            booted = time.monotonic()
            statuses: list[int] = [client.get("/api/v1/health").status_code]  # prime
            select_counts = [s.count for s in selects]
            # every story reaches its slot wait (2 generating, 48 parked)
            while not (len(pool.holders()) == 2 and len(pool.waiting()) == 48):
                assert time.monotonic() - booted < 120, (pool.holders(), pool.waiting())
                for path in ("/api/v1/health", "/api/v1/health/live"):
                    statuses.append(client.get(path).status_code)
                time.sleep(0.1)
            for _ in range(10):
                for path in ("/api/v1/health", "/api/v1/health/live"):
                    statuses.append(client.get(path).status_code)
                time.sleep(0.1)
            probe.report("boot with 50 queued")
            assert statuses == [200] * len(statuses)
            assert [s.count for s in selects] == select_counts
            # model_slots=2 caps it: parked stories hold no connection
            assert probe.peak < pool_total(app.state.engine)
    finally:
        gateway.release.set()
