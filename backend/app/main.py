"""FastAPI application factory."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from contextlib import asynccontextmanager, contextmanager, nullcontext
from pathlib import Path

import anyio
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from sqlalchemy.engine import Connection
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlmodel import Session, select
from starlette.routing import Route

from . import __version__, migrations
from .auth import (
    ACTOR_SCOPE_KEY,
    bearer_from_headers,
    resolve_caller,
    token_hash,
    verify_builds_token,
)
from .config import Settings, get_settings
from .db import make_engine, make_ready_engine
from .looplag import watch_loop_lag
from .maintenance_epic import get_or_create_maintenance_epic
from .mcp_tools import build_mcp_server, streamable_http_asgi
from .memwatch import watch_memory
from .models import AppSetting, HumanToken, utcnow
from .providers import LiteLLMGateway, ProviderGateway
from .registry import ProviderRegistry
from .routers import auth as auth_router
from .routers import builds as builds_router
from .routers import epics as epics_router
from .routers import health, models, ping, providers, repos, stories
from .routers import memory as memory_router
from .routers import my_work as my_work_router
from .routers import projects as projects_router
from .routers import schedules as schedules_router
from .routers import settings as settings_router
from .routers import status as status_router
from .routers.auth import OWNER_BOOTSTRAP_USED_KEY
from .runner import StoryRunner, is_noop_status
from .settings_store import (
    get_api_token,
    get_builds_token_hash,
    load_settings,
    seed_new_install,
    unrevoked_human_labels,
)

logger = logging.getLogger(__name__)

# the CLI-host mismatch warning must fire once per process, even if
# create_app() runs twice
_HOST_MISMATCH_WARNED = False


def _cli_host_flag(argv: list[str]) -> str | None:
    """The value of `--host X` / `--host=X` in argv, if any."""
    for i, arg in enumerate(argv[1:]):
        if arg == "--host" and i + 2 < len(argv):
            return argv[i + 2]
        if arg.startswith("--host="):
            return arg.split("=", 1)[1]
    return None


def _warn_cli_host_mismatch() -> None:
    """One WARNING when a plain uvicorn start binds a host that differs from
    Settings.host — a self-update restart lands on Settings.host/port, so the
    operator should know the two diverge before relying on a bookmark."""
    global _HOST_MISMATCH_WARNED
    if _HOST_MISMATCH_WARNED:
        return
    cli_host = _cli_host_flag(sys.argv)
    if cli_host is None:
        return
    settings_host = get_settings().host
    if cli_host == settings_host:
        _HOST_MISMATCH_WARNED = True
        return
    _HOST_MISMATCH_WARNED = True
    settings = get_settings()
    logger.warning(
        "uvicorn is binding --host %s but FUBALA_HOST (Settings.host) is %s: "
        "a self-update restart will come back on %s:%s, not on this CLI host "
        "— FUBALA_HOST/FUBALA_PORT in backend/.env are the single source for "
        "both `python -m app` and every self-update restart. Anything "
        "bookmarked on %s will break after a self-update restart; start with "
        "`cd backend && uv run python -m app` to keep the two in sync.",
        cli_host,
        settings_host,
        settings_host,
        settings.port,
        cli_host,
    )


DATABASE_BUSY_BODY = b'{"detail": "database busy"}'


def _auth_state(engine) -> tuple[dict, str | None, dict[str, str], str | None]:
    """The settings, the API token, the unrevoked human token hashes with
    their labels and the builds-token hash, read
    in one worker call: one
    connection at a time, released before the request runs. Not cached, so a
    token rotation takes effect on the next request."""
    return (
        load_settings(engine),
        get_api_token(engine),
        unrevoked_human_labels(engine),
        get_builds_token_hash(engine),
    )


class ApiAuthMiddleware:
    """Token wall for `/api/v1/*` and the MCP endpoint `/mcp` — pure ASGI, on
    purpose.

    `BaseHTTPMiddleware` buffers the response body, which breaks the SSE
    streams (the story-progress stream): those endpoints
    need the app's own `send` handed to them untouched. So this class wraps
    the app the old-fashioned way and only ever reads the scope, never the
    body — and it never logs headers, because a rejected `Authorization`
    header is itself a secret.
    """

    # exact-match: /health/live is a distinct path and must be listed too, or
    # the kubelet's liveness probe (no cookie) would 401 and restart the pod.
    # bootstrap checks its own secret: a new install has no token to present
    EXEMPT = ("/api/v1/health", "/api/v1/health/live", "/api/v1/auth/bootstrap")

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        guarded = path.startswith("/api/v1/") or path == "/mcp" or path.startswith("/mcp/")
        if not guarded or path in self.EXEMPT:
            await self.app(scope, receive, send)
            return
        engine = scope.get("app").state.engine if scope.get("app") else None
        if engine is None:  # not one of our requests; nothing to enforce with
            await self.app(scope, receive, send)
            return
        try:
            # off the loop: a busy pool must never stall the probes
            settings, token, labels, builds_hash = await anyio.to_thread.run_sync(
                _auth_state, engine
            )
        except PoolTimeoutError:
            # outside the app's exception handlers, so answered here
            await self._busy(send)
            return
        role, bootstrap, name = resolve_caller(
            scope.get("headers") or [],
            settings,
            token,
            labels,
            # the in-process MCP client's scope key, never a header
            actor=scope.get(ACTOR_SCOPE_KEY),
        )
        if (
            role is None
            and scope.get("method") == "POST"
            and path == "/api/v1/builds"
            and verify_builds_token(
                bearer_from_headers(scope.get("headers") or []), builds_hash
            )
        ):
            # the builds-only token opens this one route and nothing else
            role = "builds"
        if role is not None:
            # the role lives on the request scope only: no contextvar, so
            # work spawned from a request cannot inherit it
            state = scope.setdefault("state", {})
            state["caller_role"] = role
            state["bootstrap"] = bootstrap
            if name is not None:
                state["caller_name"] = name
            await self.app(scope, receive, send)
            return
        await self._deny(send)

    @staticmethod
    async def _busy(send) -> None:
        body = DATABASE_BUSY_BODY
        await send(
            {
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"retry-after", b"1"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _deny(send) -> None:
        body = b'{"detail": "authentication required"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def _apply_owner_bootstrap(app: FastAPI) -> None:
    """Keep only the sha256 of FUBALA_OWNER_BOOTSTRAP (the env var is popped so
    coder subprocesses never inherit it). A secret not yet used revokes every
    human token (recovery), which reopens bootstrap."""
    secret = os.environ.pop("FUBALA_OWNER_BOOTSTRAP", "")
    digest = token_hash(secret) if secret else None
    app.state.owner_bootstrap_hash = digest
    if digest is None:
        return
    with Session(app.state.engine) as db:
        row = db.get(AppSetting, OWNER_BOOTSTRAP_USED_KEY)
        if digest in (json.loads(row.value) if row else []):
            return
        for tok in db.exec(select(HumanToken).where(HumanToken.revoked_at.is_(None))):
            tok.revoked_at = utcnow()
            db.add(tok)
        db.commit()


def create_app(
    *,
    gateway: ProviderGateway | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    engine = make_engine(settings)
    ready_engine = make_ready_engine(settings)
    registry = ProviderRegistry(engine)
    _warn_cli_host_mismatch()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        seed_new_install(engine)  # before the tables: it reads which exist
        migrations.run(engine)
        _apply_owner_bootstrap(app)
        _backfill_primary_repos(engine)
        _backfill_review_baselines(engine)
        _fk_cleanup(engine)
        registry.seed_if_empty()
        runner = StoryRunner(engine, app.state.gateway, registry=registry)
        app.state.story_runner = runner
        await runner.start()
        lag_task = asyncio.create_task(watch_loop_lag())
        memory_task = asyncio.create_task(watch_memory())
        try:
            # the MCP session manager must stay open for the whole app lifespan
            async with app.state.mcp_session_manager.run():
                yield
        finally:
            lag_task.cancel()
            memory_task.cancel()
            await runner.stop()

    app = FastAPI(title="Fubala", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.ready_engine = ready_engine
    app.state.registry = registry
    app.state.gateway = gateway or LiteLLMGateway(
        registry,
        max_output_tokens=settings.max_output_tokens,
        stream_idle_timeout=settings.stream_idle_timeout_seconds,
    )

    @app.exception_handler(PoolTimeoutError)
    async def database_busy(_request: Request, _exc: PoolTimeoutError) -> Response:
        # no pool connection within pool_timeout: a fast, retryable 503
        # instead of a 500 (or a hang); the request carries no detail here
        return Response(
            DATABASE_BUSY_BODY,
            status_code=503,
            media_type="application/json",
            headers={"Retry-After": "1"},
        )

    app.add_middleware(ApiAuthMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    for r in (
        health.router,
        ping.router,
        models.router,
        providers.router,
        repos.router,
        epics_router.router,
        projects_router.router,
        schedules_router.router,
        settings_router.router,
        auth_router.router,
        builds_router.router,
        stories.router,
        my_work_router.router,
        status_router.router,
        memory_router.router,
    ):
        app.include_router(r, prefix="/api/v1")

    # MCP over streamable HTTP at exactly /mcp (a Starlette Route, not a Mount,
    # so there is no 307 to /mcp/); registered before the SPA catch-all and
    # behind ApiAuthMiddleware. One server per app, tools bound in-process.
    mcp_server = build_mcp_server(app)
    app.state.mcp_session_manager = streamable_http_asgi(mcp_server)
    app.router.routes.append(
        Route("/mcp", endpoint=StreamableHTTPASGIApp(app.state.mcp_session_manager))
    )

    # serve the built UI when present: one process, one port — no dev server
    # to babysit (vite remains the hot-reload loop during development)
    dist = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
    if dist.is_dir() and (dist / "index.html").is_file():
        from fastapi.responses import FileResponse

        @app.get("/{full_path:path}", include_in_schema=False)
        def spa(full_path: str) -> FileResponse:
            file = (dist / full_path).resolve()
            if full_path and file.is_file() and dist in file.parents:
                return FileResponse(file)
            return FileResponse(dist / "index.html")

    return app


app = create_app()


def _fk_cleanup(engine) -> None:
    """Startup pass before foreign keys bite. Deletes violating rows only from
    story_notes and story_events; every other violation is logged and kept.
    stories.epic_id has no declared foreign key (the check never reports it),
    so dangling epic ids are nulled by a separate query. stories.project_id
    is only logged: nulling it would move a story to the global root."""
    from collections import Counter

    from sqlalchemy import text

    with engine.connect() as conn:
        # Postgres enforces foreign keys on every write: nothing to clean.
        if engine.dialect.name == "sqlite":
            rows = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
            # (child table, rowid, parent table, fk index)
            pairs = Counter((r[0], r[2]) for r in rows)
            for (child, parent), n in pairs.items():
                logger.warning("foreign key violations: %d in %s -> %s", n, child, parent)
            for table in ("story_notes", "story_events"):
                ids = [r[1] for r in rows if r[0] == table and r[1] is not None]
                for rowid in ids:
                    conn.execute(text(f"DELETE FROM {table} WHERE rowid = :r"), {"r": rowid})
                if ids:
                    logger.warning("foreign key cleanup: deleted %d rows from %s", len(ids), table)
            for table in {r[0] for r in rows} - {"story_notes", "story_events"}:
                ids = [r[1] for r in rows if r[0] == table]
                logger.warning("foreign key violations kept in %s, rowids: %s", table, ids)
        dangling = conn.execute(
            text(
                "SELECT id FROM stories WHERE epic_id IS NOT NULL "
                "AND epic_id NOT IN (SELECT id FROM epics)"
            )
        ).fetchall()
        for (sid,) in dangling:
            pid = conn.execute(
                text("SELECT project_id FROM stories WHERE id = :i"), {"i": sid}
            ).scalar()
            if pid is None:
                logger.warning("story %s: dangling epic_id set to NULL (no project)", sid)
                conn.execute(text("UPDATE stories SET epic_id = NULL WHERE id = :i"), {"i": sid})
                continue
            new_epic, _ = get_or_create_maintenance_epic(conn, pid)
            logger.warning("story %s: dangling epic_id moved to maintenance epic %s", sid, new_epic)
            conn.execute(
                text("UPDATE stories SET epic_id = :e WHERE id = :i"), {"e": new_epic, "i": sid}
            )
        orphaned = conn.execute(
            text(
                "SELECT id FROM stories WHERE project_id IS NOT NULL "
                "AND project_id NOT IN (SELECT id FROM projects)"
            )
        ).fetchall()
        if orphaned:
            logger.warning(
                "stories with a missing project (left as is): %s", [r[0] for r in orphaned]
            )
        conn.commit()


@contextmanager
def _begin(bind):
    """A transaction on an Engine. A Connection is used as it is: its caller
    owns the transaction, so nothing commits here."""
    if isinstance(bind, Connection):
        yield bind
    else:
        with bind.begin() as conn:
            yield conn


def _savepoint(bind):
    """For work that may fail and be ignored: on a Connection, Postgres would
    otherwise abort the caller's whole transaction."""
    return bind.begin_nested() if isinstance(bind, Connection) else nullcontext()


def _migrate(engine) -> None:
    """The baseline step's data migrations, on an Engine or a Connection."""
    from sqlalchemy import inspect, text

    # Inside the migration transaction the schema must be read through THAT
    # transaction's connection: a second pooled connection blocks on the lock
    # the transaction holds once it has run an ALTER/UPDATE ("database is
    # locked" on the live DB, image 3077, 24 Oct). Fresh test databases never
    # hit it -- create_all makes every column, so no ALTER runs in here.
    schema_conn = None

    def columns(table: str) -> dict[str, dict]:
        return {c["name"]: c for c in inspect(schema_conn or engine).get_columns(table)}

    # SQLite spells the type DATETIME, Postgres TIMESTAMP.
    dt = "DATETIME" if engine.dialect.name == "sqlite" else "TIMESTAMP"

    story_cols = columns("stories")

    # v0.2: AI reviewer fields + review split
    with _begin(engine) as conn:
        schema_conn = conn
        if "ai_review" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN ai_review TEXT"))
        if "ai_verdict" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN ai_verdict TEXT"))
        conn.execute(text("UPDATE stories SET status='human_review' WHERE status='review'"))
        if "skill" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN skill TEXT"))
        # slot fairness: when the story last entered the queue (NULL on
        # legacy rows — the comparator falls back to updated_at)
        if "queued_at" not in story_cols:
            conn.execute(text(f"ALTER TABLE stories ADD COLUMN queued_at {dt}"))
        if "startable_since" not in story_cols:
            conn.execute(text(f"ALTER TABLE stories ADD COLUMN startable_since {dt}"))
        if "resumed_turn" not in story_cols:
            conn.execute(text(f"ALTER TABLE stories ADD COLUMN resumed_turn {dt}"))
        # queue priority (normal|urgent); legacy rows read the default
        if "priority" not in story_cols:
            conn.execute(
                text("ALTER TABLE stories ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
            )
        # change type (normal|move_only|refactor); legacy rows read the default
        if "change_type" not in story_cols:
            conn.execute(
                text("ALTER TABLE stories ADD COLUMN change_type TEXT NOT NULL DEFAULT 'normal'")
            )
        # v0.4: execution stage — worktree base commit
        if "base_ref" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN base_ref TEXT"))
        # code-gate reject marker: branch head at the moment a human rejected
        # reviewed code, so the rerun can tell a no-op coder round from a real
        # one (same additive pattern as spec_rejects above)
        if "code_reject_head" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN code_reject_head TEXT"))
        # v0.6: self-improvement — verify stage result
        if "verify_result" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN verify_result TEXT"))
        # v0.8: external executors attach outcome evidence to a story
        if "evidence" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN evidence TEXT"))
        if "filed_by" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN filed_by TEXT"))
        # scheduled stories: the schedule that filed the story (NULL = none)
        if "schedule_id" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN schedule_id TEXT"))
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_stories_schedule_id ON stories (schedule_id)")
            )
        # v0.5: project support
        if "project_id" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN project_id TEXT"))
        if "epic_id" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN epic_id TEXT"))
        if "promote_of_epic" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN promote_of_epic TEXT"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_stories_promote_of_epic "
                    "ON stories (promote_of_epic)"
                )
            )
        epic_cols = columns("epics")
        for col in ("goal", "in_scope", "out_of_scope", "done_criterion"):
            if col not in epic_cols:
                conn.execute(text(f"ALTER TABLE epics ADD COLUMN {col} TEXT NOT NULL DEFAULT ''"))
        if "depends_on" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN depends_on TEXT"))
        # legacy rows keep NULL here, the model says NOT NULL (Postgres copy fails on it)
        conn.execute(text("UPDATE stories SET depends_on='[]' WHERE depends_on IS NULL"))
        if "refs" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN refs TEXT"))
        if "repo_pins" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN repo_pins TEXT"))
        if "verify_command" not in columns("projects"):
            conn.execute(text("ALTER TABLE projects ADD COLUMN verify_command TEXT"))
        # per-project test command for the coder's run_tests tool (NULL = the
        # tool is not exposed for that project; no backfill needed)
        if "test_command" not in columns("projects"):
            conn.execute(text("ALTER TABLE projects ADD COLUMN test_command TEXT"))
        # post-merge check settings (NULL = off / "alert"; no backfill)
        if "post_merge_command" not in columns("projects"):
            conn.execute(text("ALTER TABLE projects ADD COLUMN post_merge_command TEXT"))
        if "post_merge_on_red" not in columns("projects"):
            conn.execute(text("ALTER TABLE projects ADD COLUMN post_merge_on_red TEXT"))
        # landing pause after a red post-merge run (NULL = not paused)
        for col, typ in (
            ("landing_paused", "BOOLEAN"),
            ("landing_pause_reason", "TEXT"),
            ("landing_paused_at", dt),
            ("landing_pause_head", "TEXT"),
        ):
            if col not in columns("projects"):
                conn.execute(text(f"ALTER TABLE projects ADD COLUMN {col} {typ}"))
        # post-merge check mark on landed stories (NULL = unmarked; no backfill)
        if "post_merge_state" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN post_merge_state TEXT"))
        # v0.7: external execution — stories runnable by outside agents
        if "execution" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN execution TEXT"))
            # pre-existing rows are internal by definition: never NULL, so
            # the scheduler's NULL-safe filter can't strand an upgraded
            # story. v0.10 note: this stamp runs only when the column is
            # brand new — afterwards NULL means "inherit the project's
            # executor" and must survive restarts.
            conn.execute(
                text("UPDATE stories SET execution='internal' WHERE execution IS NULL")
            )
        if "claimed_by" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN claimed_by VARCHAR(100)"))
        if "claimed_at" not in story_cols:
            conn.execute(text(f"ALTER TABLE stories ADD COLUMN claimed_at {dt}"))
        # pre-existing rows are internal by definition: never NULL, so the
        # scheduler's NULL-safe filter can't strand an upgraded story.
        # v0.10: execution moved to the project — new stories inherit
        # (execution IS NULL); legacy rows keep their concrete value, which
        # reads as an explicit override and preserves current behavior.
        if "executor" not in columns("projects"):
            conn.execute(text("ALTER TABLE projects ADD COLUMN executor TEXT"))
        # provider usage-limit reset zone (NULL = the zone default:
        # Asia/Shanghai for zai*, else UTC — registry.limit_reset_zone)
        if "limit_reset_tz" not in columns("providers"):
            conn.execute(text("ALTER TABLE providers ADD COLUMN limit_reset_tz TEXT"))
        # read by the SELECT below, before the generic column pass runs
        for col in ("litellm_prefix", "base_url"):
            if col not in columns("providers"):
                conn.execute(text(f"ALTER TABLE providers ADD COLUMN {col} TEXT"))
        # headless-only: disable (never delete) providers the gateway can no
        # longer reach. is_cli_provider is the single source of truth; read
        # through this transaction's conn, never a second pooled one.
        from .providers.claude_code import is_cli_provider

        for row in conn.execute(
            text("SELECT id, kind, litellm_prefix, base_url, enabled FROM providers")
        ).all():
            if row.enabled and row.kind != "echo" and not is_cli_provider(row):
                conn.execute(
                    text("UPDATE providers SET enabled=:off WHERE id=:id"),
                    {"off": False, "id": row.id},
                )
        conn.execute(text("UPDATE projects SET executor='internal' WHERE executor IS NULL"))
        # v0.9: story kinds — code | info | prep decide the approval gate
        if "kind" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN kind TEXT"))
        conn.execute(text("UPDATE stories SET kind='code' WHERE kind IS NULL"))
        # bounded reject loop: consecutive AI-review rejections of the spec,
        # plus a per-version verdict history. Both additive.
        if "spec_rejects" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN spec_rejects INTEGER"))
        conn.execute(text("UPDATE stories SET spec_rejects=0 WHERE spec_rejects IS NULL"))
        if "spec_history" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN spec_history TEXT"))
        for tier_col, tier_type in (
            ("tier", "INTEGER"), ("tier_reason", "TEXT"), ("tier_decided_by", "TEXT"),
            ("proposal_grows", "TEXT"), ("proposal_why", "TEXT"), ("proposal_unlocks", "TEXT"),
            ("scope_verdict", "TEXT"), ("scope_verdict_reason", "TEXT"),
            ("scope_verdict_at", dt),
        ):
            if tier_col not in story_cols:
                conn.execute(text(f"ALTER TABLE stories ADD COLUMN {tier_col} {tier_type}"))
        # v0.11: per-project delivery — push the branch (optional PR) instead
        # of merging into the root checkout. Same nullable + backfill pattern
        # as executor above.
        project_cols = columns("projects")
        if "delivery" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN delivery TEXT"))
        if "pr_api_base" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN pr_api_base TEXT"))
        if "pr_web_base" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN pr_web_base TEXT"))
        if "pr_repo" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN pr_repo TEXT"))
        if "pr_base_branch" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN pr_base_branch TEXT"))
        for target_table in ("epics", "train_batches"):
            if "target_branch" not in columns(target_table):
                conn.execute(text(f"ALTER TABLE {target_table} ADD COLUMN target_branch TEXT"))
        if "verify_command" not in columns("epics"):
            conn.execute(text("ALTER TABLE epics ADD COLUMN verify_command TEXT"))
        if "pr_token_file" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN pr_token_file TEXT"))
        conn.execute(text("UPDATE projects SET delivery='merge' WHERE delivery IS NULL"))
        # v0.12: push+PR delivery — landing state with a PR to watch. All
        # additive and nullable; `landing` is never inferred from NULL, only
        # ever written by _approve_push after a successful PR create.
        if "pr_url" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN pr_url TEXT"))
        if "fail_kind" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN fail_kind TEXT"))
        for waiting_col, waiting_type in (
            ("waiting_on", "TEXT"),
            ("waiting_question", "TEXT"),
            ("waiting_since", dt),
            ("wait_reason", "TEXT"),
            ("wait_until", dt),
            ("wait_then", "TEXT"),
        ):
            if waiting_col not in story_cols:
                conn.execute(
                    text(f"ALTER TABLE stories ADD COLUMN {waiting_col} {waiting_type}")
                )
        for ask_col, ask_type in ASK_COLUMNS:
            if ask_col not in story_cols:
                ask_ddl = ask_type.replace("DATETIME", dt)
                conn.execute(text(f"ALTER TABLE stories ADD COLUMN {ask_col} {ask_ddl}"))
        if "deliberate_fail_count" not in story_cols:
            conn.execute(
                text("ALTER TABLE stories ADD COLUMN deliberate_fail_count INTEGER")
            )
        conn.execute(
            text(
                "UPDATE stories SET deliberate_fail_count=0 "
                "WHERE deliberate_fail_count IS NULL"
            )
        )
        if "last_fail_tokens" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN last_fail_tokens INTEGER"))
        if "pr_index" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN pr_index INTEGER"))
        if "pushed_sha" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN pushed_sha TEXT"))
        if "land_state" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN land_state TEXT"))
        # v0.13: per-story tool budget for the coder (None = app default).
        # Additive and nullable like the landing columns above.
        if "max_tool_calls" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN max_tool_calls INTEGER"))
        # the spec writer's proposed budget (nullable, no backfill)
        if "proposed_max_tool_calls" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN proposed_max_tool_calls INTEGER"))
        if "proposed_max_tool_calls_reason" not in story_cols:
            conn.execute(
                text("ALTER TABLE stories ADD COLUMN proposed_max_tool_calls_reason TEXT")
            )
        # v0.15: per-story gates (human | auto) + the project-level defaults
        # and check inputs. Stories are nullable but backfilled to 'human' —
        # an upgraded story behaves exactly as it did before the gates
        # existed, and the API stamps every new story with a concrete value.
        if "gate_spec" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN gate_spec TEXT"))
        if "gate_code" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN gate_code TEXT"))
        if "human_rejected" not in story_cols:
            conn.execute(
                text("ALTER TABLE stories ADD COLUMN human_rejected BOOLEAN")
            )
        conn.execute(text("UPDATE stories SET gate_spec='human' WHERE gate_spec IS NULL"))
        conn.execute(text("UPDATE stories SET gate_code='human' WHERE gate_code IS NULL"))
        conn.execute(
            text("UPDATE stories SET human_rejected=:v WHERE human_rejected IS NULL"), {"v": False}
        )
        project_cols = columns("projects")
        if "default_gate_spec" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN default_gate_spec TEXT")
            )
        if "default_gate_code" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN default_gate_code TEXT")
            )
        if "protected_globs" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN protected_globs TEXT"))
        if "frozen_globs" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN frozen_globs TEXT"))
        if "regenerate_on_conflict" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN regenerate_on_conflict TEXT")
            )
        if "auto_max_diff_lines" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN auto_max_diff_lines INTEGER")
            )
        conn.execute(
            text("UPDATE projects SET default_gate_spec='human' WHERE default_gate_spec IS NULL")
        )
        conn.execute(
            text("UPDATE projects SET default_gate_code='human' WHERE default_gate_code IS NULL")
        )
        conn.execute(
            text("UPDATE projects SET protected_globs='' WHERE protected_globs IS NULL")
        )
        conn.execute(text("UPDATE projects SET frozen_globs='' WHERE frozen_globs IS NULL"))
        conn.execute(
            text(
                "UPDATE projects SET regenerate_on_conflict='[]' "
                "WHERE regenerate_on_conflict IS NULL"
            )
        )
        conn.execute(
            text(
                "UPDATE projects SET auto_max_diff_lines=400 "
                "WHERE auto_max_diff_lines IS NULL"
            )
        )
        # v0.16: merge train — one batch PR per window for a project's
        # gate-approved stories. New table + additive nullable columns, with
        # the off/300/6 backfill for legacy rows. A story column too: the
        # poller needs to know which batch judges it. `train_batches` itself
        # is created by SQLModel.metadata.create_all (new table, no ALTER).
        if "train_batch_id" not in story_cols:
            conn.execute(
                text("ALTER TABLE stories ADD COLUMN train_batch_id TEXT")
            )
        if "merge_train" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN merge_train BOOLEAN")
            )
        if "land_job" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN land_job BOOLEAN"))
        conn.execute(
            text("UPDATE projects SET land_job=:v WHERE land_job IS NULL"), {"v": True}
        )
        if "train_window_s" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN train_window_s INTEGER")
            )
        if "train_max" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN train_max INTEGER"))
        for col in ("weight", "max_slots"):
            if col not in project_cols:
                conn.execute(text(f"ALTER TABLE projects ADD COLUMN {col} INTEGER"))
        conn.execute(
            text("UPDATE projects SET merge_train=:v WHERE merge_train IS NULL"), {"v": False}
        )
        conn.execute(
            text("UPDATE projects SET train_window_s=300 WHERE train_window_s IS NULL")
        )
        conn.execute(text("UPDATE projects SET train_max=6 WHERE train_max IS NULL"))
        for col, ddl in (
            ("train_paused", "BOOLEAN"),
            ("train_paused_by", "TEXT"),
            ("train_pause_reason", "TEXT"),
            ("train_paused_at", dt),
        ):
            if col not in project_cols:
                conn.execute(text(f"ALTER TABLE projects ADD COLUMN {col} {ddl}"))
        conn.execute(
            text("UPDATE projects SET train_paused=:v WHERE train_paused IS NULL"), {"v": False}
        )
        # project brief: budget + spec-prompt opt-in. Additive and nullable;
        # read paths resolve NULL as 8000 / off. The version table itself is
        # created by create_all.
        if "brief_token_budget" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN brief_token_budget INTEGER")
            )
        if "brief_in_spec_prompt" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN brief_in_spec_prompt BOOLEAN")
            )
        if "memory_in_prompts" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN memory_in_prompts BOOLEAN"))
        # review methods (move check): additive, NULL = the defaults
        if "review_methods" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN review_methods TEXT"))
        # code graph (MCP + impact report): additive, NULL = off
        if "code_graph_enabled" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN code_graph_enabled BOOLEAN")
            )
        # read-only extra repos staged for every story: additive, NULL = none
        if "extra_repo_ids" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN extra_repo_ids TEXT"))
        # primary repo (backfilled at startup): additive, NULL = not yet backfilled
        if "primary_repo_id" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN primary_repo_id TEXT REFERENCES repos(id)")
            )
        if "local_path" not in columns("repos"):
            conn.execute(text("ALTER TABLE repos ADD COLUMN local_path TEXT"))
        # review cadence: additive; existing projects get 15, baseline NULL
        # until the boot backfill stamps it
        if "review_every" not in project_cols:
            conn.execute(
                text("ALTER TABLE projects ADD COLUMN review_every INTEGER NOT NULL DEFAULT 15")
            )
        if "review_baseline_sha" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN review_baseline_sha TEXT"))
        # one open cycle per project (same SQL on SQLite and Postgres)
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_review_cycles_one_open "
                "ON review_cycles (project_id) WHERE status = 'open'"
            )
        )
        # review postpone: additive, NULL = never postponed
        cycle_cols = columns("review_cycles")
        if "postponed_at" not in cycle_cols:
            conn.execute(text(f"ALTER TABLE review_cycles ADD COLUMN postponed_at {dt}"))
        if "postponed_by" not in cycle_cols:
            conn.execute(text("ALTER TABLE review_cycles ADD COLUMN postponed_by TEXT"))
        if "postpone_reason" not in cycle_cols:
            conn.execute(text("ALTER TABLE review_cycles ADD COLUMN postpone_reason TEXT"))
        # who coordinates the project (free text): additive, NULL = not set
        if "coordinator" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN coordinator TEXT"))
        # which forge hosts the PRs: additive, NULL = gitea, no backfill
        if "forge" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN forge TEXT"))
        # land ordering: the per-project land lock and the per-story budget
        # evidence. Additive and nullable, no backfill.
        if "land_lock_story_id" not in project_cols:
            conn.execute(text("ALTER TABLE projects ADD COLUMN land_lock_story_id TEXT"))
        if "land_lock_at" not in project_cols:
            conn.execute(text(f"ALTER TABLE projects ADD COLUMN land_lock_at {dt}"))
        if "land_base_sha" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN land_base_sha TEXT"))
        if "land_other_merges" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN land_other_merges INTEGER"))
        if "consumer_story_id" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN consumer_story_id TEXT"))
        if "no_consumer_reason" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN no_consumer_reason TEXT"))
        # coordinator tasks: additive and nullable, no backfill
        if "assignee" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN assignee TEXT"))
        if "due" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN due DATE"))
        if "parent_story_id" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN parent_story_id TEXT"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_stories_parent_story_id "
                    "ON stories (parent_story_id)"
                )
            )
        # v0.17: the flush-time base of a batch. The done gate compares each
        # member's pushed_sha against it to tell "the member's own commit is
        # in main" from "the branch added nothing" (the empty-land incident).
        # Nullable: legacy rows keep NULL and the gate falls back to the old
        # member-ref check, so nothing already landing is stranded.
        if "base_sha" not in columns("train_batches"):
            conn.execute(
                text("ALTER TABLE train_batches ADD COLUMN base_sha TEXT")
            )
        if "ci_status" not in columns("train_batches"):
            conn.execute(
                text("ALTER TABLE train_batches ADD COLUMN ci_status TEXT")
            )
        if "not_before" not in columns("train_batches"):
            conn.execute(
                text(f"ALTER TABLE train_batches ADD COLUMN not_before {dt}")
            )
        if "state_changed_at" not in columns("train_batches"):
            conn.execute(
                text(f"ALTER TABLE train_batches ADD COLUMN state_changed_at {dt}")
            )
        if "infra_retries" not in columns("train_batches"):
            conn.execute(
                text(
                    "ALTER TABLE train_batches "
                    "ADD COLUMN infra_retries INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "failed_tests" not in columns("train_batches"):
            conn.execute(
                text("ALTER TABLE train_batches ADD COLUMN failed_tests TEXT")
            )
        if "error" not in columns("train_batches"):
            conn.execute(text("ALTER TABLE train_batches ADD COLUMN error TEXT"))
        # per-schedule gates: legacy schedules file human-gated stories
        schedule_cols = columns("schedules")
        for gate in ("gate_spec", "gate_code"):
            if gate not in schedule_cols:
                conn.execute(
                    text(f"ALTER TABLE schedules ADD COLUMN {gate} TEXT NOT NULL DEFAULT 'human'")
                )
        # headless-only: drop dead tables. Existence checks, not IF EXISTS, so
        # the same SQL runs on SQLite and Postgres; safe to run at every boot.
        tables = set(inspect(conn).get_table_names())
        for dead in ("chat_messages", "chat_sessions", "permission_requests"):
            if dead in tables:
                conn.execute(text(f"DROP TABLE {dead}"))
        if "ab_headless_share" in columns("projects"):
            conn.execute(text("ALTER TABLE projects DROP COLUMN ab_headless_share"))
        schema_conn = None

    # require_epic is superseded: every story gets an epic
    if "require_epic" in columns("projects"):
        if _sqlite_supports_drop_column(engine):
            with _begin(engine) as conn:
                conn.execute(text("ALTER TABLE projects DROP COLUMN require_epic"))
        else:
            _rebuild_projects_without(engine, "require_epic")

    # v0.3: stories.model became nullable (skill routing stamps it at pickup).
    # SQLite cannot drop NOT NULL, so rebuild the table when needed.
    if engine.dialect.name == "sqlite" and story_cols.get("model", {}).get("nullable") is False:
        _rebuild_stories(engine)

    # every ADD COLUMN must run before the first ORM query (the cascade selects Story)
    _add_missing_columns(engine)
    _migrate_cascade_failed_to_blocked(engine)
    _cleanup_noop_status_events(engine)
    _migrate_epic_priority(engine)


ASK_COLUMNS = (
    ("asked_by", "TEXT"),
    ("asked_at", "DATE"),
    ("asked_words", "TEXT"),
    ("done_when", "TEXT"),
    ("fulfilled_at", "DATETIME"),
    ("fulfilled_note", "TEXT"),
)


def _add_missing_columns(engine) -> None:
    """Add every missing column of an existing table; idempotent.

    Columns with a default keep their explicit DDL here; the generic pass adds
    any other missing nullable, non-PK column without a server default."""
    from sqlalchemy import inspect, text
    from sqlmodel import SQLModel

    dt = "DATETIME" if engine.dialect.name == "sqlite" else "TIMESTAMP"
    with _begin(engine) as conn:
        def cols(table: str) -> set[str]:
            return {c["name"] for c in inspect(conn).get_columns(table)}

        epic_cols, project_cols = cols("epics"), cols("projects")
        story_cols = cols("stories")
        for table, have, col, ddl in (
            ("epics", epic_cols, "state", "TEXT"),
            ("epics", epic_cols, "is_maintenance", "BOOLEAN"),
            *(("epics", epic_cols, c, t.replace("DATETIME", dt)) for c, t in ASK_COLUMNS),
            ("projects", project_cols, "active_limit", "INTEGER"),
            ("projects", project_cols, "maintenance_rank", "INTEGER"),
            ("projects", project_cols, "live_namespaces", "TEXT"),
            ("projects", project_cols, "live_grace_h", "INTEGER NOT NULL DEFAULT 24"),
            ("projects", project_cols, "live_check", "TEXT"),
            ("stories", story_cols, "landed_sha", "TEXT"),
            ("stories", story_cols, "live_at", dt),
            ("stories", story_cols, "merged", "BOOLEAN"),
            ("stories", story_cols, "merged_sha", "TEXT"),
            ("stories", story_cols, "merged_branch", "TEXT"),
            ("stories", story_cols, "no_code_reason", "TEXT"),
            ("stories", story_cols, "discard_reason", "TEXT"),
        ):
            if col not in have:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))

        if "approved_sha" not in story_cols:
            conn.execute(text("ALTER TABLE stories ADD COLUMN approved_sha TEXT"))
            # stories in flight survive the deploy (unconfirmed: no approval note)
            if {"pushed_sha", "status", "error", "kind"} <= cols("stories"):
                conn.execute(
                    text(
                        "UPDATE stories SET approved_sha = pushed_sha "
                        "WHERE (kind IS NULL OR kind = 'code') AND (status = 'landing' "
                        "OR (status = 'human_review' AND error LIKE 'land failed:%'))"
                    )
                )

        tables = set(inspect(conn).get_table_names())
        if "discard_reason" not in story_cols and "discard_records" in tables:
            conn.execute(
                text(
                    "UPDATE stories SET discard_reason = (SELECT d.reason "
                    "FROM discard_records d WHERE d.story_id = stories.id "
                    "ORDER BY d.created_at DESC, d.id DESC LIMIT 1)"
                )
            )
        for table in SQLModel.metadata.sorted_tables:
            if table.name not in tables:
                continue
            have = cols(table.name)
            for column in table.columns:
                if (
                    column.name in have
                    or not column.nullable
                    or column.primary_key
                    or column.server_default is not None
                ):
                    continue
                ddl = column.type.compile(dialect=engine.dialect)
                conn.execute(text(f"ALTER TABLE {table.name} ADD COLUMN {column.name} {ddl}"))


def _migrate_epic_priority(engine) -> None:
    """Epic state, maintenance flag, per-project rank links and project settings.

    One transaction; idempotent: links are only inserted when missing and state
    is only set where it is NULL. The active_limit cap is not applied here."""
    from sqlalchemy import bindparam, text

    from .models import EpicProject

    active_statuses = [
        "queued", "in_progress", "ai_review", "executing", "landing", "human_review", "failed",
    ]
    with _begin(engine) as conn:
        conn.execute(
            text("UPDATE epics SET is_maintenance=:v WHERE is_maintenance IS NULL"), {"v": False}
        )
        EpicProject.__table__.create(conn, checkfirst=True)

        pairs = conn.execute(
            text(
                "SELECT DISTINCT s.epic_id, s.project_id FROM stories s "
                "JOIN epics e ON e.id = s.epic_id "
                "WHERE s.epic_id IS NOT NULL AND s.project_id IS NOT NULL"
            )
        ).all()
        existing = {
            (r[0], r[1])
            for r in conn.execute(text("SELECT epic_id, project_id FROM epic_projects"))
        }
        new_pairs = {(e, p) for e, p in pairs if (e, p) not in existing}
        # rank order: created_at, then id
        rankable = [
            r[0]
            for r in conn.execute(
                text(
                    "SELECT id FROM epics WHERE status = 'open' AND is_maintenance = :f "
                    "ORDER BY created_at, id"
                ),
                {"f": False},
            )
        ]
        ranks: dict[tuple[str, str], int] = {}
        next_rank: dict[str, int] = {}
        for e in rankable:
            for p in sorted(p for pe, p in new_pairs if pe == e):
                if p not in next_rank:
                    top = conn.execute(
                        text("SELECT MAX(rank) FROM epic_projects WHERE project_id = :p"),
                        {"p": p},
                    ).scalar()
                    next_rank[p] = (top or 0) + 1
                ranks[(e, p)] = next_rank[p]
                next_rank[p] += 1
        for e, p in sorted(new_pairs):
            conn.execute(
                text("INSERT INTO epic_projects (epic_id, project_id, rank) VALUES (:e, :p, :r)"),
                {"e": e, "p": p, "r": ranks.get((e, p))},
            )

        active_ids = {
            r[0]
            for r in conn.execute(
                text("SELECT DISTINCT epic_id FROM stories WHERE status IN :st").bindparams(
                    bindparam("st", expanding=True)
                ),
                {"st": active_statuses},
            )
        }
        for (eid,) in conn.execute(
            text("SELECT id FROM epics WHERE state IS NULL AND status = 'open'")
        ).all():
            conn.execute(
                text("UPDATE epics SET state=:s WHERE id=:i"),
                {"s": "active" if eid in active_ids else "planned", "i": eid},
            )

        moved = 0
        for (pid,) in conn.execute(
            text(
                "SELECT DISTINCT project_id FROM stories "
                "WHERE epic_id IS NULL AND project_id IS NOT NULL ORDER BY project_id"
            )
        ).all():
            maint_id, _ = get_or_create_maintenance_epic(conn, pid)
            moved += conn.execute(
                text(
                    "UPDATE stories SET epic_id = :e WHERE epic_id IS NULL AND project_id = :p"
                ),
                {"e": maint_id, "p": pid},
            ).rowcount
        no_project = conn.execute(
            text("SELECT COUNT(*) FROM stories WHERE epic_id IS NULL AND project_id IS NULL")
        ).scalar()
        logger.info("maintenance epic: moved %d epic-less stories", moved)
        logger.info("maintenance epic: %d stories have no project (left without epic)", no_project)

        unlinked = [
            r[0]
            for r in conn.execute(
                text(
                    "SELECT id FROM epics WHERE status = 'open' AND id NOT IN "
                    "(SELECT epic_id FROM epic_projects) ORDER BY id"
                )
            )
        ]
        if unlinked:
            logger.info(
                "epic priority: %d open epics have no project link: %s",
                len(unlinked),
                ", ".join(unlinked),
            )


def _migrate_cascade_failed_to_blocked(engine) -> None:
    """Park stories that failed only because a dependency failed as `blocked`.

    Idempotent: migrated stories are no longer `failed`, resumed ones have no
    error, so a re-run selects nothing.
    """
    import json

    from sqlmodel import select

    from . import unblock
    from .db import session_scope
    from .event_data import read_event_data
    from .models import Story, StoryEvent, StoryStatus, utcnow

    prefix = stories.CASCADE_ERROR_PREFIX
    with session_scope(engine) as db:
        failed = db.exec(select(Story).where(Story.status == StoryStatus.FAILED)).all()
        for story in failed:
            if not (story.error or "").startswith(prefix):
                continue
            deps = [(d, db.get(Story, d)) for d in unblock.depends_on(story)]
            title = story.error[len(prefix) :]
            blocked_on = next((d for d, s in deps if s and s.status == StoryStatus.FAILED), None)
            if blocked_on is None:
                blocked_on = next((d for d, s in deps if s and s.title == title), None)
            if blocked_on is None and deps:
                blocked_on = deps[0][0]
            resume_to = StoryStatus.BACKLOG
            events = db.exec(
                select(StoryEvent)
                .where(StoryEvent.story_id == story.id, StoryEvent.kind == "status")
                .order_by(StoryEvent.id.desc())
            ).all()
            for event in events:
                data = read_event_data(event.data)
                if data.get("to") == StoryStatus.FAILED:
                    if data.get("from") in unblock.RESUMABLE_FROM:
                        resume_to = data["from"]
                    break
            story.status = StoryStatus.BLOCKED
            story.updated_at = utcnow()
            db.add(story)
            db.add(
                StoryEvent(
                    story_id=story.id,
                    kind="status",
                    data=json.dumps(
                        {
                            "from": StoryStatus.FAILED,
                            "to": StoryStatus.BLOCKED,
                            "migrated": True,
                            "blocked_on": blocked_on,
                            "block_kind": "failed",
                            "resume_to": resume_to,
                        }
                    ),
                )
            )
    try:
        with _savepoint(engine):
            unblock.sweep_resumable(engine)
    except Exception:  # noqa: BLE001 - a failed sweep must not stop boot
        logger.exception("migration unblock sweep failed")


def _cleanup_noop_status_events(engine) -> None:
    """Delete the executing -> executing status rows (no information) and note
    the count per story; idempotent (a re-run finds nothing, writes nothing).
    A failure logs and never stops boot. No VACUUM."""
    import json

    from sqlmodel import select

    from .db import session_scope
    from .models import StoryEvent, StoryStatus

    try:
        with _savepoint(engine), session_scope(engine) as db:
            counts: dict[str, int] = {}
            executing = StoryStatus.EXECUTING
            rows = db.exec(
                select(StoryEvent).where(
                    StoryEvent.kind == "status",
                    StoryEvent.data.contains(f'"from": "{executing}"'),
                    StoryEvent.data.contains(f'"to": "{executing}"'),
                )
            ).all()
            for event in rows:
                try:
                    data = json.loads(event.data)
                except (TypeError, ValueError):
                    continue
                if is_noop_status(data) and data.get("from") == StoryStatus.EXECUTING:
                    counts[event.story_id] = counts.get(event.story_id, 0) + 1
                    db.delete(event)
            for story_id, n in counts.items():
                db.add(
                    StoryEvent(
                        story_id=story_id,
                        kind="note",
                        data=json.dumps({"cleanup": "noop_status_events", "deleted": n}),
                    )
                )
        if counts:
            logger.info("deleted %d no-op executing status events", sum(counts.values()))
    except Exception:  # noqa: BLE001 - a failed cleanup must not stop boot
        logger.exception("no-op status event cleanup failed")


def _backfill_primary_repos(engine) -> None:
    """Give every project without a primary repo a Repo row (idempotent).

    One transaction per project, so a crash never leaves an orphan repo. Never
    fetches; one bad project is logged and falls back to defaults, never blocks boot."""
    from sqlmodel import select

    from .db import session_scope
    from .models import Project, Repo
    from .workspaces import _git, _remote_default_ref

    with session_scope(engine) as db:
        todo = [(p.id, p.root) for p in db.exec(select(Project)).all() if not p.primary_repo_id]
    for pid, root in todo:
        try:
            clone_url = ""
            try:
                clone_url = _git(Path(root), "remote", "get-url", "origin").strip()
            except Exception:
                clone_url = ""
            branch = "main"
            if clone_url:
                try:
                    ref = _remote_default_ref(Path(root), "origin")
                    if ref.endswith("/HEAD"):
                        ref = _git(Path(root), "symbolic-ref", ref).strip()
                    ref = ref.removeprefix("refs/remotes/origin/")
                    branch = ref or "main"
                except Exception:
                    logger.exception("primary repo backfill: default branch of %s", root)
            with session_scope(engine) as db:
                project = db.get(Project, pid)
                if project is None or project.primary_repo_id:
                    continue
                base = Path(root).name or "project"
                taken = set(db.exec(select(Repo.name)).all())
                name, n = base, 1
                while name in taken:
                    n += 1
                    name = f"{base}-{n}"
                repo = Repo(
                    name=name,
                    clone_url=clone_url,
                    default_branch=branch,
                    write_allowed=True,
                    local_path=root,
                )
                db.add(repo)
                db.flush()
                project.primary_repo_id = repo.id
                db.add(project)
        except Exception:
            logger.exception("primary repo backfill failed for project %s", pid)


def _backfill_review_baselines(engine) -> None:
    """Stamp today's origin head as the review baseline of projects without one.

    Idempotent, never fetches, creates no cycle; a failure is logged and never
    blocks boot."""
    from sqlmodel import select

    from .db import session_scope
    from .models import Project
    from .review_cadence import resolve_head

    try:
        with session_scope(engine) as db:
            for project in db.exec(
                select(Project).where(Project.review_baseline_sha.is_(None))  # type: ignore[union-attr]
            ).all():
                head = resolve_head(db, project)
                if head:
                    project.review_baseline_sha = head
                    db.add(project)
    except Exception:
        logger.exception("review baseline backfill failed")


def _sqlite_supports_drop_column(engine) -> bool:
    """ALTER TABLE ... DROP COLUMN needs SQLite 3.35; other dialects have it."""
    from sqlalchemy import text

    if engine.dialect.name != "sqlite":
        return True
    with _begin(engine) as conn:
        version = conn.execute(text("select sqlite_version()")).scalar_one()
    return tuple(int(p) for p in version.split(".")[:2]) >= (3, 35)


def _rebuild_projects_without(engine, column: str) -> None:
    """Drop a projects column on SQLite < 3.35 by rebuilding the table.

    Runs with foreign keys off (the pragma is a no-op inside a transaction):
    with them on, DROP TABLE projects fires FK actions on stories, epics and
    links. A leftover projects_new from a crashed run is dropped first."""
    from sqlalchemy import inspect, text
    from sqlalchemy.schema import CreateTable

    from .models import Project

    table = Project.__table__
    existing = {c["name"] for c in inspect(engine).get_columns("projects")}
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        try:
            cols = [c.name for c in table.columns if c.name in existing and c.name != column]
            col_list = ", ".join(f'"{c}"' for c in cols)
            with conn.begin():
                conn.execute(text("DROP TABLE IF EXISTS projects_new"))
                ddl = str(CreateTable(table).compile(dialect=engine.dialect))
                ddl = ddl.replace("CREATE TABLE projects ", "CREATE TABLE projects_new ", 1)
                conn.execute(text(ddl))
                conn.execute(
                    text(f"INSERT INTO projects_new ({col_list}) SELECT {col_list} FROM projects")
                )
                conn.execute(text("DROP TABLE projects"))
                conn.execute(text("ALTER TABLE projects_new RENAME TO projects"))
                for index in table.indexes:
                    index_cols = ", ".join(f'"{c.name}"' for c in index.columns)
                    unique = "UNIQUE " if index.unique else ""
                    conn.execute(
                        text(
                            f'CREATE {unique}INDEX IF NOT EXISTS "{index.name}" '
                            f"ON projects ({index_cols})"
                        )
                    )
                broken = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if broken:
                    raise RuntimeError(f"projects rebuild broke foreign keys: {broken[:5]}")
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.commit()


def _rebuild_stories(engine) -> None:
    """SQLite cannot DROP a NOT NULL constraint, so the table is rebuilt.

    This runs *after* the ALTER TABLE block above has added every missing
    column, so the rebuilt table must carry all of them over — a hardcoded
    pre-v0.4 column list would silently drop execution/claimed_by/
    claimed_at (and project/depends_on/base_ref/verify_result) from an
    upgraded DB right after they were added."""
    from sqlalchemy import inspect, text

    # everything the model declares; a legacy DB lacking one of these will
    # have just received it via ALTER above, so it is always present here
    wanted = [
        "id", "title", "description", "acceptance", "status", "model", "skill",
        "queued_at", "startable_since", "resumed_turn", "priority", "change_type", "created_by",
        "filed_by", "schedule_id", "tier",
        "tier_reason",
        "tier_decided_by", "proposal_grows", "proposal_why", "proposal_unlocks",
        "execution", "gate_spec", "gate_code",
        "human_rejected", "kind", "claimed_by", "claimed_at", "spec",
        "spec_version", "spec_rejects", "spec_history", "base_ref", "post_merge_state",
        "code_reject_head",
        "verify_result", "evidence", "max_tool_calls", "proposed_max_tool_calls",
        "proposed_max_tool_calls_reason", "ai_review",
        "ai_verdict", "scope_verdict", "scope_verdict_reason", "scope_verdict_at",
        "approved_by", "error", "fail_kind", "waiting_on", "waiting_question", "waiting_since",
        "wait_reason", "wait_until", "wait_then",
        "asked_by", "asked_at", "asked_words", "done_when", "fulfilled_at", "fulfilled_note",
        "deliberate_fail_count",
        "last_fail_tokens", "pr_url", "pr_index", "pushed_sha",
        "land_state", "train_batch_id", "land_base_sha", "land_other_merges",
        "landed_sha", "live_at", "live_version", "live_when", "live_when_state",
        "live_when_since", "live_when_by", "ask_dropped_at", "ask_dropped_reason",
        "merged", "merged_sha", "merged_branch", "approved_sha", "no_code_reason",
        "discard_reason",
        "consumer_story_id", "no_consumer_reason", "assignee", "due", "parent_story_id",
        "project_id", "epic_id", "promote_of_epic",
        "depends_on", "refs", "repo_pins", "created_at", "updated_at",
    ]
    existing = {c["name"] for c in inspect(engine).get_columns("stories")}
    cols = [name for name in wanted if name in existing]

    new_schema = """
        CREATE TABLE stories_new (
            id VARCHAR NOT NULL PRIMARY KEY,
            title VARCHAR(200) NOT NULL,
            description TEXT NOT NULL,
            acceptance TEXT NOT NULL,
            status VARCHAR NOT NULL,
            model VARCHAR,
            skill VARCHAR,
            queued_at DATETIME,
            startable_since DATETIME,
            resumed_turn DATETIME,
            priority VARCHAR NOT NULL DEFAULT 'normal',
            change_type VARCHAR NOT NULL DEFAULT 'normal',
            created_by VARCHAR NOT NULL,
            filed_by TEXT,
            schedule_id TEXT,
            tier INTEGER,
            tier_reason TEXT,
            tier_decided_by TEXT,
            proposal_grows TEXT,
            proposal_why TEXT,
            proposal_unlocks TEXT,
            execution VARCHAR,
            gate_spec VARCHAR,
            gate_code VARCHAR,
            human_rejected BOOLEAN,
            kind VARCHAR,
            claimed_by VARCHAR(100),
            claimed_at DATETIME,
            spec TEXT,
            spec_version INTEGER NOT NULL,
            spec_rejects INTEGER NOT NULL DEFAULT 0,
            spec_history TEXT,
            base_ref TEXT,
            post_merge_state TEXT,
            code_reject_head TEXT,
            verify_result TEXT,
            max_tool_calls INTEGER,
            proposed_max_tool_calls INTEGER,
            proposed_max_tool_calls_reason TEXT,
            evidence TEXT,
            ai_review TEXT,
            ai_verdict VARCHAR,
            scope_verdict TEXT,
            scope_verdict_reason TEXT,
            scope_verdict_at DATETIME,
            approved_by VARCHAR,
            error VARCHAR,
            fail_kind TEXT,
            waiting_on TEXT,
            waiting_question TEXT,
            waiting_since DATETIME,
            wait_reason TEXT,
            wait_until DATETIME,
            wait_then TEXT,
            asked_by TEXT,
            asked_at DATE,
            asked_words TEXT,
            done_when TEXT,
            fulfilled_at DATETIME,
            fulfilled_note TEXT,
            deliberate_fail_count INTEGER DEFAULT 0,
            last_fail_tokens INTEGER,
            pr_url TEXT,
            pr_index INTEGER,
            pushed_sha TEXT,
            land_state TEXT,
            train_batch_id TEXT,
            land_base_sha TEXT,
            land_other_merges INTEGER,
            landed_sha TEXT,
            live_at DATETIME,
            live_version TEXT,
            live_when TEXT,
            live_when_state TEXT,
            live_when_since DATETIME,
            live_when_by DATE,
            ask_dropped_at DATETIME,
            ask_dropped_reason TEXT,
            merged BOOLEAN,
            merged_sha TEXT,
            merged_branch TEXT,
            approved_sha TEXT,
            no_code_reason TEXT,
            discard_reason TEXT,
            consumer_story_id TEXT,
            no_consumer_reason TEXT,
            assignee TEXT,
            due DATE,
            parent_story_id TEXT,
            project_id TEXT,
            epic_id TEXT,
            promote_of_epic TEXT,
            depends_on TEXT,
            refs TEXT,
            repo_pins TEXT,
            created_at DATETIME NOT NULL,
            updated_at DATETIME NOT NULL
        )
    """
    col_list = ", ".join(cols)
    with _begin(engine) as conn:
        conn.execute(text(new_schema))
        conn.execute(
            text(f"INSERT INTO stories_new ({col_list}) SELECT {col_list} FROM stories")
        )
        conn.execute(text("DROP TABLE stories"))
        conn.execute(text("ALTER TABLE stories_new RENAME TO stories"))
        conn.execute(text("CREATE INDEX ix_stories_status ON stories (status)"))
        # the model indexes these; recreate whichever ones the rename lost
        for col in ("project_id", "epic_id", "promote_of_epic", "execution", "schedule_id"):
            if col in cols:
                conn.execute(
                    text(f"CREATE INDEX IF NOT EXISTS ix_stories_{col} ON stories ({col})")
                )
