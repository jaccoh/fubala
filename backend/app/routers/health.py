import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import text

from .. import __version__, worker_tags
from ..models import utcnow
from ..schemas import HealthOut, VersionOut
from ..settings_store import cached_worker_image

router = APIRouter(tags=["system"])

# /health and /health/live are probe endpoints (k8s probes, self-update, the
# menu bar). Two endpoints because startup, liveness AND readiness all probe
# this app; a single endpoint that 503s on a merely stale heartbeat would drop
# the pod off the ingress (and eventually restart it mid-flush) whenever a
# tick legitimately runs long — a merge-train flush doing git fetch/merge/push
# for several members takes tens of seconds:
#
# - /health answers "can the process serve?" (readiness): 200 while HTTP
#   answers AND the DB answers a SELECT 1 within READY_TIMEOUT_S; 503
#   "unhealthy" otherwise (12 Nov incident: an exhausted pool must take the
#   pod off the ingress fast, not after a 30 s pool wait). The SELECT 1 runs
#   on its own engine (app.state.ready_engine, NullPool), never a shared-pool
#   connection, so busy API work cannot slow it; a shared pool full for
#   READY_TIMEOUT_S without a single checkin (stuck, not a momentary burst)
#   is read from memory and answers 503 at once. The check
#   runs on its own thread, single-flight: while one is still stuck, the next
#   probe is 503 at once, so a stuck DB never piles up threads. Probes answer
#   from the last completed result (app.state.ready_last, written only by the
#   check's done-callback on completion, failures included): younger than
#   READY_CACHE_S it is returned with no submit; younger than READY_STALE_S it
#   is returned at once and starts one background refresh; only a missing or
#   older result waits for a SELECT 1 (no thread hop per probe). A timed-out
#   probe stores nothing; the callback records the result when the SELECT
#   finally ends. The scheduler
#   heartbeat rides in the body for the board banner, on a SHORT stall
#   bound: max(SCHEDULER_BANNER_STALL_GRACE_SECONDS, 3x the observed poll
#   interval). A banner-visible stall is a warning, not an outage. The
#   worker-image fields in the body come from memory (the last settings load
#   or save, and the tag cache): the SELECT 1 is a probe's only DB access.
# - /health/live answers "is the scheduler really alive?" from memory only —
#   no DB, so a busy pool never restarts the pod. 503 only when the last
#   COMPLETED tick is older than max(SCHEDULER_LIVE_STALL_GRACE_SECONDS, 10x
#   the poll interval). That bound can never be tripped by a long tick; only
#   a dead loop (the 26 Oct incident: dead for three hours) crosses it.
SCHEDULER_BANNER_STALL_GRACE_SECONDS = 120.0
SCHEDULER_LIVE_STALL_GRACE_SECONDS = 600.0
READY_TIMEOUT_S = 2.0
READY_CACHE_S = 2.0
READY_STALE_S = READY_CACHE_S + READY_TIMEOUT_S
_clock = time.monotonic  # cache logic only, so a test can control time

# one thread: with the single-flight check below at most one readiness
# query exists, even when it outlives its timeout on a stuck pool
_READY_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fubala-ready")


def _select_one(engine) -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))


def _submit_ready_check(state):
    """Submit one SELECT 1 on the ready thread; its done-callback is the only
    writer of state.ready_last."""
    check = _READY_POOL.submit(_select_one, state.ready_engine)
    state.ready_check = check

    def record(done) -> None:
        try:
            if done.cancelled():
                return
            state.ready_last = (done.exception() is None, _clock())
        except Exception:
            pass

    check.add_done_callback(record)
    return check


async def _shared_pool_stuck(engine) -> bool:
    """True when the shared pool has been continuously full for READY_TIMEOUT_S
    (db.py stamps engine.pool_full_since; any checkin clears it). A pool that
    is full only for a moment (a burst) is waited out only until its first
    checkin: the wait follows the stamp it first saw, so a pool that refills
    after a checkin (a new stamp) ends the wait and never stalls readiness.
    Reads memory only; engines without the stamp are never stuck."""
    first = getattr(engine, "pool_full_since", None)
    while first is not None and getattr(engine, "pool_full_since", None) == first:
        age = time.monotonic() - first
        if age >= READY_TIMEOUT_S:
            return True
        await asyncio.sleep(min(0.05, READY_TIMEOUT_S - age))
    return False


async def _db_ready(request: Request) -> bool:
    """Readiness from the last completed SELECT 1 (stale-while-revalidate),
    single-flight per app."""
    state = request.app.state
    if await _shared_pool_stuck(state.engine):
        return False
    last = getattr(state, "ready_last", None)
    pending = getattr(state, "ready_check", None)
    busy = pending is not None and not pending.done()
    if last is not None:
        ok, at = last
        age = _clock() - at
        if age < READY_CACHE_S:
            return ok
        if age < READY_STALE_S:
            if not busy:
                _submit_ready_check(state)
            return ok
    if busy:
        return False
    check = _submit_ready_check(state)
    wrapped = asyncio.wrap_future(check)
    # after a timeout nobody awaits `wrapped`: retrieve its late exception so
    # asyncio does not log "Future exception was never retrieved"
    wrapped.add_done_callback(lambda f: f.cancelled() or f.exception())
    try:
        await asyncio.wait_for(asyncio.shield(wrapped), READY_TIMEOUT_S)
    except Exception:  # timeout, pool timeout, sqlite error: not ready
        return False
    return True


def _scheduler_liveness(request: Request):
    """The runner's in-memory heartbeat stamps, or (None, 0) when no runner
    exists (no lifespan ran) — both probes stay ok in that case."""
    runner = getattr(request.app.state, "story_runner", None)
    if runner is None:
        return None, 0.0
    return runner.tick_liveness()


def _stalled(request: Request, *, multiplier: float, floor: float) -> tuple[str | None, bool]:
    """(last completed tick as ISO UTC or None, stalled?) under the given
    bound — stalled means older than max(floor, multiplier x poll interval)."""
    last_tick, interval = _scheduler_liveness(request)
    stalled = last_tick is not None and (utcnow() - last_tick) > timedelta(
        seconds=max(floor, multiplier * interval)
    )
    return (last_tick.isoformat() if last_tick is not None else None), stalled


def _worker_image_fields(request: Request) -> dict:
    """Worker image tag, age and staleness from the last seen settings value
    and the tag cache (memory only, no DB). Any failure leaves the fields
    out."""
    try:
        current = cached_worker_image(request.app.state.engine)
        if not current:
            return {}
        newest, stale = worker_tags.staleness(current)
        return {
            "worker_image": current,
            "worker_image_age_days": worker_tags.tag_age_days(current),
            "worker_image_newest": newest,
            "worker_image_stale": stale,
            "worker_image_warning": worker_tags.warning(current, newest) if stale else None,
        }
    except Exception:  # noqa: BLE001 - a probe never fails on this
        return {}


@router.get("/health", response_model=HealthOut)
async def health(request: Request) -> HealthOut | Response:
    """Readiness probe: 200 while the process answers and the DB answers
    within READY_TIMEOUT_S, whatever the scheduler is doing (k8s readiness
    keeps the board on the ingress during a long tick); 503 "unhealthy" when
    the DB does not (self-update and the menu bar read that as "down"). The
    banner's stall signal is in the body, never in the status code."""
    last_tick, stalled = _stalled(
        request,
        multiplier=3.0,
        floor=SCHEDULER_BANNER_STALL_GRACE_SECONDS,
    )
    ready = await _db_ready(request)
    body = HealthOut(
        status="ok" if ready else "unhealthy",
        version=__version__,
        scheduler_last_tick=last_tick,
        scheduler_stalled=stalled,
        **(_worker_image_fields(request) if ready else {}),
    )
    if not ready:
        return JSONResponse(status_code=503, content=body.model_dump())
    return body


@router.get("/health/live", response_model=HealthOut)
async def health_live(request: Request) -> HealthOut | Response:
    """Scheduler-liveness probe (the k8s livenessProbe target): 503 only when
    the last COMPLETED tick is older than max(600 s, 10x the poll interval) —
    a really dead loop, never a legitimately long tick."""
    last_tick, stalled = _stalled(
        request,
        multiplier=10.0,
        floor=SCHEDULER_LIVE_STALL_GRACE_SECONDS,
    )
    body = HealthOut(
        status="unhealthy" if stalled else "ok",
        version=__version__,
        scheduler_last_tick=last_tick,
        scheduler_stalled=stalled,
    )
    if stalled:
        # 503, but with the full HealthOut body: the dead scheduler is the
        # payload (it says since WHEN), not an opaque error
        return JSONResponse(status_code=503, content=body.model_dump())
    return body


@router.get("/version", response_model=VersionOut)
async def version() -> VersionOut:
    return VersionOut(version=__version__)
