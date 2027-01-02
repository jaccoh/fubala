import asyncio
import atexit
import contextlib
import glob
import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote_to_bytes

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.util import asbool

# The suite opens no database but its own. A run can inherit the server's env
# (26 Dec: a verify inside the server pod wrote into the live database), so
# this runs before any other app import, in the controller and in every xdist
# worker.
os.environ.pop("FUBALA_DATABASE_URL", None)
_db_dir = tempfile.mkdtemp(prefix="fubala-test-db-")
atexit.register(shutil.rmtree, _db_dir, ignore_errors=True)
# the default is the developer's real backend/data/fubala.db
os.environ["FUBALA_DATABASE_PATH"] = os.path.join(_db_dir, "fubala.db")

from app.config import Settings  # noqa: E402

Settings.model_config["env_file"] = None  # .env must not restore the URL

_TMP_ROOT = Path(tempfile.gettempdir()).resolve()
_pytest_config = None
_foreign_engine = False


def _pg_key(url):
    """(host, port, database) as the driver sees it: the query overrides."""
    url = make_url(url)
    return (
        url.query.get("host", url.host),
        int(url.query.get("port", url.port or 5432)),
        url.query.get("dbname", url.database),
    )


_allowed_pg = set()
if os.environ.get("FUBALA_TEST_DATABASE_URL"):
    _allowed_pg.add(_pg_key(os.environ["FUBALA_TEST_DATABASE_URL"]))


def _is_test_database(url) -> bool:
    backend = url.get_backend_name()
    if backend == "sqlite":
        if url.database in (None, "", ":memory:"):
            return True
        name = url.database
        if name.startswith("file:"):
            # without uri=true SQLAlchemy opens this as a plain relative path
            if not asbool(url.query.get("uri", False)):
                return False
            # as SQLite: cut query and fragment first, then decode the path once
            name = name.removeprefix("file:").partition("#")[0].partition("?")[0]
            if name.startswith("//"):
                authority, slash, rest = name[2:].partition("/")
                if authority not in ("", "localhost"):
                    return False
                name = slash + rest
            name = os.fsdecode(unquote_to_bytes(name))
            if "\0" in name:
                return False
        path = Path(name).resolve()
        if path.is_relative_to(_TMP_ROOT):
            return True
        factory = getattr(_pytest_config, "_tmp_path_factory", None)
        return factory is not None and path.is_relative_to(factory.getbasetemp().resolve())
    if backend in ("postgresql", "postgres"):
        key = _pg_key(url)
        # .example hosts never resolve
        return key in _allowed_pg or str(key[0]).endswith(".example")
    return False


_engine_init = Engine.__init__


def _guarded_engine_init(self, *args, **kwargs):
    global _foreign_engine
    _engine_init(self, *args, **kwargs)
    if _is_test_database(self.url):
        return
    _foreign_engine = True
    shown = self.url.difference_update_query(["password"]).render_as_string(hide_password=True)
    message = f"FUBALA TEST GUARD: refused an engine for a non-test database: {shown}"
    # pytest captures fd 2 during a test: suspend that so the line is seen
    capture = _pytest_config and _pytest_config.pluginmanager.getplugin("capturemanager")
    with capture.global_and_fixture_disabled() if capture else contextlib.nullcontext():
        os.write(2, (message + "\n").encode())
    raise RuntimeError(message)


Engine.__init__ = _guarded_engine_init


def _exit_on_foreign_engine() -> None:
    """App code may swallow the guard's raise, so the hooks end the session."""
    if _foreign_engine:
        pytest.exit("FUBALA TEST GUARD: a non-test database was opened", returncode=2)


def pytest_collection_finish(session):
    _exit_on_foreign_engine()


import finish_guard_helpers  # noqa: E402
import local_merge_helpers  # noqa: E402
from local_merge_helpers import BRANCH, HEAD, SID  # noqa: E402

from app import retention, settings_store  # noqa: E402
from app.db import init_db, session_scope  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Project, StoryStatus  # noqa: E402
from app.providers import Delta, Usage  # noqa: E402
from app.routers import stories as stories_router  # noqa: E402
from app.runner import StoryRunner  # noqa: E402

# the shipped defaults, snapshotted before any fixture touches them
PRODUCT_DEFAULTS = dict(settings_store.DEFAULTS)

# Smallest text that passes Runner's REQUIRED_SPEC_SECTIONS validation
# ("## Goal", "## Implementation steps", "## Acceptance checks") — shared by
# the fake gateways so every spec-phase test stays green under the
# deliverable guard.
MINIMAL_SPEC = (
    "## Goal\nAdd the thing.\n\n"
    "## Implementation steps\n1. Do it\n\n"
    "## Acceptance checks\n- [ ] tests pass\n"
)

# prompts the story runner sends for its phases
STORY_PHASE_MARKERS = (
    "=== SPEC REQUEST ===",
    "=== AI REVIEW REQUEST ===",
    "=== CODE REQUEST ===",
    "=== CODE REVIEW REQUEST ===",
)

SPEC_MARKER = STORY_PHASE_MARKERS[0]


def _is_story_phase(content: object) -> bool:
    return isinstance(content, str) and any(
        content.startswith(marker) for marker in STORY_PHASE_MARKERS
    )


TEST_PG_ENV = "FUBALA_TEST_DATABASE_URL"
_log = logging.getLogger(__name__)


def pytest_collection_modifyitems(config, items):
    """Tests marked sqlite_only exercise SQLite specifics; skip them on Postgres."""
    if not os.environ.get(TEST_PG_ENV):
        return
    skip = pytest.mark.skip(reason=f"sqlite_only: {TEST_PG_ENV} is set")
    for item in items:
        if "sqlite_only" in item.keywords:
            item.add_marker(skip)


MEM_LOG_ENV = "FUBALA_TEST_MEM_LOG"
MEM_LIMIT_MB = 2500  # with the mem log on, a worker past this stops the run
TRACEMALLOC_ENV = "FUBALA_TEST_TRACEMALLOC"
TRACEMALLOC_EVERY_ENV = "FUBALA_TEST_TRACEMALLOC_EVERY"
_trace: dict | None = None  # set by pytest_configure in a worker or standalone run only


def _rss_mb() -> float:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576


def _cgroup_mb() -> float:
    """Memory of the whole container (workers, their child processes, page
    cache): the number the OOM killer acts on. -1 when no cgroup v2 file."""
    try:
        with open("/sys/fs/cgroup/memory.current") as f:
            return int(f.read()) / 1048576
    except (OSError, ValueError):
        return -1.0


def pytest_configure(config):
    """Opt-in (FUBALA_TEST_TRACEMALLOC=1): start tracemalloc in each xdist worker
    or in a standalone run. Never in the xdist controller: it runs no tests and
    holds the TestReports, so tracing it costs memory and says nothing."""
    global _trace, _pytest_config
    _pytest_config = config
    if os.environ.get(TRACEMALLOC_ENV) != "1":
        return
    if hasattr(config, "workerinput"):
        name = os.environ.get("PYTEST_XDIST_WORKER", "worker")
    elif config.getoption("numprocesses", None):
        return
    else:
        name = "main"
    import tracemalloc
    tracemalloc.start(25)
    _trace = {
        "name": name,
        "n": 0,
        "seq": 0,
        "snap": tracemalloc.take_snapshot(),
        "types": _gc_types(),
    }


def _gc_types():
    import gc
    from collections import Counter

    return Counter(f"{type(o).__module__}.{type(o).__qualname__}" for o in gc.get_objects())


def _memtrace():
    import tracemalloc

    st = _trace
    st["seq"] += 1
    pfx = f"MEMTRACE {st['name']} seq={st['seq']}"
    snap, types = tracemalloc.take_snapshot(), _gc_types()
    lines = []
    for d in snap.compare_to(st["snap"], "traceback")[:15]:
        frames = " | ".join(f"{f.filename}:{f.lineno}" for f in d.traceback[:3])
        lines.append(f"{pfx} size_kb={d.size_diff / 1024:+.1f} count={d.count_diff:+d} {frames}")
    grown = sorted(((n - st["types"].get(t, 0), t, n) for t, n in types.items()), reverse=True)
    for diff, t, n in grown[:10]:
        lines.append(f"{pfx} gc {t} {diff:+d} total={n}")
    for line in lines:
        os.write(2, (line + "\n").encode())
    st["snap"], st["types"] = snap, types


MODULE_MEM_ENV = "FUBALA_TEST_MODULE_MEM"
_modmem: dict[str, list[float]] = {}  # module -> [start_mb, end_mb, peak_mb]


def pytest_runtest_logstart(nodeid, location):
    if os.environ.get(MODULE_MEM_ENV) == "1":
        rss = _rss_mb()
        _modmem.setdefault(nodeid.split("::")[0], [rss, rss, rss])


def pytest_sessionfinish(session):
    """Opt-in (FUBALA_TEST_MODULE_MEM=1): per worker, one `MODMEM` line per test
    module with RSS at its first and last test, the max within it and the growth."""
    if os.environ.get(MODULE_MEM_ENV) != "1" or not _modmem:
        return
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    for mod, (start, end, peak) in _modmem.items():
        line = f"MODMEM {worker} {mod} {start:.0f} {end:.0f} {peak:.0f} {end - start:.0f}\n"
        os.write(2, line.encode())


def pytest_runtest_logfinish(nodeid, location):
    """Opt-in (FUBALA_TEST_MEM_LOG=1): one `MEMLOG` line per test with the
    worker's RSS and the container's cgroup memory, to find tests or fixtures
    that grow memory. fd 2 is inherited by xdist workers, so the lines reach
    the job log."""
    _exit_on_foreign_engine()
    if os.environ.get(MODULE_MEM_ENV) == "1":
        rec = _modmem.setdefault(nodeid.split("::")[0], [_rss_mb()] * 3)
        rec[1] = _rss_mb()
        rec[2] = max(rec[2], rec[1])
    if os.environ.get(MEM_LOG_ENV) == "1":
        rss, cg = _rss_mb(), _cgroup_mb()
        line = f"MEMLOG rss_mb={rss:.1f} cgroup_mb={cg:.0f} pid={os.getpid()} {nodeid}\n"
        os.write(2, line.encode())
        if rss > MEM_LIMIT_MB:
            pytest.exit(
                f"MEMLOG guard: rss {rss:.0f} MB > {MEM_LIMIT_MB} MB at {nodeid}", returncode=3
            )
    if _trace is None:
        return
    _trace["n"] += 1
    if _trace["n"] % int(os.environ.get(TRACEMALLOC_EVERY_ENV, "200")) == 0:
        _memtrace()


def _pg_admin(url):
    """An AUTOCOMMIT engine for creating and dropping test schemas."""
    return create_engine(
        url.replace("postgresql://", "postgresql+psycopg://", 1),
        isolation_level="AUTOCOMMIT",
    )


@pytest.fixture(scope="session")
def _pg_admin_engine():
    url = os.environ.get(TEST_PG_ENV)
    if not url:
        yield None
        return
    engine = _pg_admin(url)
    yield engine
    engine.dispose()


@contextlib.contextmanager
def _pg_schemas(admin, base, monkeypatch, prefix):
    """Yields `new_schema()`, which creates a fresh schema and points
    FUBALA_DATABASE_URL at it. All of them are dropped on exit."""
    schemas: list[str] = []

    def new_schema():
        schema = f"{prefix}_{uuid.uuid4().hex}"
        with admin.connect() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        schemas.append(schema)
        sep = "&" if "?" in base else "?"
        monkeypatch.setenv(
            "FUBALA_DATABASE_URL", f"{base}{sep}options=-csearch_path%3D{schema}"
        )

    try:
        yield new_schema
    finally:
        for schema in schemas:
            try:
                with admin.connect() as conn:
                    conn.execute(text("SET lock_timeout='5s'"))
                    conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            except Exception as exc:
                _log.warning("could not drop schema %s: %s", schema, exc)


@pytest.fixture(autouse=True)
def _postgres_schema_per_test(monkeypatch, _pg_admin_engine):
    """With FUBALA_TEST_DATABASE_URL set, every test gets its own schema and
    the app reaches it through FUBALA_DATABASE_URL (search_path in the URL).
    Without it this does nothing and tests use tmp SQLite as before.

    Yields `new_schema()`, which gives the test a further fresh schema partway
    through (see `fresh_pg_schema`). All schemas are dropped at teardown, after
    `_dispose_engines` has closed their connections (it is set up later, so it
    is torn down earlier)."""
    if _pg_admin_engine is None:
        yield lambda: None
        return
    base = os.environ[TEST_PG_ENV]
    with _pg_schemas(_pg_admin_engine, base, monkeypatch, "t") as new_schema:
        new_schema()
        yield new_schema


@pytest.fixture
def fresh_pg_schema(_postgres_schema_per_test):
    """Call it before building each further app or DB in a test that treats
    them as independent: on Postgres FUBALA_DATABASE_PATH isolates nothing, so
    without it they all share the test's one schema. A no-op on SQLite."""
    return _postgres_schema_per_test


@pytest.fixture(autouse=True)
def _dispose_engines(monkeypatch, _pg_admin_engine):
    """create_app and several tests build engines (a pool of psycopg
    connections each) and nothing disposes them, so on Postgres every test
    leaves its pools alive until GC. Engines are tracked at the source
    (Engine.__init__), so factories imported by name are covered too, and
    every engine a test made is disposed at teardown, on SQLite too (undisposed
    engines kept memory alive across the run: CI backend OOMKilled at 4Gi)."""
    made = []
    original_init = Engine.__init__

    def tracking_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(Engine, "__init__", tracking_init)
    yield
    for engine in made:
        if engine is not _pg_admin_engine:
            engine.dispose()


_EPHEMERAL_PG = Path(__file__).resolve().parents[1] / "tools" / "ephemeral_pg.sh"


def _has_pg_binaries() -> bool:
    bindirs = glob.glob("/usr/lib/postgresql/*/bin")
    if shutil.which("pg_config"):
        found = subprocess.run(["pg_config", "--bindir"], capture_output=True, text=True)
        bindirs.append(found.stdout.strip())
    return any(os.access(os.path.join(d, "initdb"), os.X_OK) for d in bindirs)


@pytest.fixture(scope="session")
def _memory_pg_server():
    """FUBALA_TEST_DATABASE_URL, else a throwaway server for the session."""
    url = os.environ.get(TEST_PG_ENV)
    if url:
        yield url
        return
    if os.geteuid() == 0:
        pytest.skip("initdb refuses to run as root")
    if not _has_pg_binaries():
        pytest.skip("no Postgres binaries")
    started = subprocess.run(
        ["bash", str(_EPHEMERAL_PG), "start"], capture_output=True, text=True, timeout=120
    )
    if started.returncode != 0:
        raise RuntimeError(f"ephemeral_pg.sh start failed: {started.stderr}")
    datadir = started.stderr.strip().splitlines()[-1]
    try:
        url = started.stdout.strip().splitlines()[-1]
        _allowed_pg.add(_pg_key(url))
        yield url
    finally:
        subprocess.run(["bash", str(_EPHEMERAL_PG), "stop", datadir], check=True, timeout=60)


@pytest.fixture
def memory_pg(monkeypatch, _memory_pg_server):
    """A fresh Postgres schema for one test, reached through FUBALA_DATABASE_URL."""
    base = _memory_pg_server
    admin = _pg_admin(base)
    try:
        with _pg_schemas(admin, base, monkeypatch, "m") as new_schema:
            new_schema()
            yield
    finally:
        admin.dispose()


def pytest_terminal_summary(terminalreporter):
    """One line per memory test file that shows whether it really ran on Postgres."""
    for file in ("test_memory.py", "test_memory_texts.py"):
        counts = {
            outcome: sum(
                1
                for report in terminalreporter.stats.get(outcome, [])
                if report.nodeid.startswith(f"tests/{file}::")
            )
            for outcome in ("passed", "failed", "error", "skipped")
        }
        if any(counts.values()):
            terminalreporter.write_line(
                f"{file} on Postgres: {counts['passed']} passed, "
                f"{counts['failed'] + counts['error']} failed, {counts['skipped']} skipped"
            )


class FakeGateway:
    """Deterministic gateway for tests; records every call.

    Story-phase prompts (=== SPEC REQUEST === etc.) get a spec that satisfies
    the runner's REQUIRED_SPEC_SECTIONS validation; everything else replays
    `chunks`, defaulting to a plain chat reply.
    """

    def __init__(self, chunks: list[str] | None = None):
        self.chunks = chunks or ["Hello", " there", "!"]
        self.calls: list[dict] = []

    async def stream_chat(
        self,
        *,
        model: str,
        messages: list[dict],
        tools: list | None = None,
        max_output_tokens: int | None = None,
    ) -> AsyncIterator[object]:
        self.calls.append({"model": model, "messages": messages})
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str) and last.startswith(SPEC_MARKER):
            # spec phases must satisfy the runner's section validation
            yield Delta(text=MINIMAL_SPEC)
        else:
            for chunk in self.chunks:
                yield Delta(text=chunk)
        yield Usage(prompt_tokens=3, completion_tokens=5)


@pytest.fixture(autouse=True)
def _phase_models_follow_the_story(monkeypatch):
    """The shipped spec_model default names a claude-max model, which test
    installs have no credentials for. Every test runs the spec on the story's
    own model unless it sets spec_model itself; PRODUCT_DEFAULTS has the real
    default for the tests that assert it.

    An ambient Claude Max token (a dev box or a pipeline sandbox exports one)
    would also make claude-max the default model and send story phases to a
    real `claude`; tests that want the provider key it explicitly."""
    monkeypatch.setitem(settings_store.DEFAULTS, "spec_model", "")
    # a story without a model runs on settings default_model; with none set it
    # stays parked, so tests default to the echo model
    monkeypatch.setitem(settings_store.DEFAULTS, "default_model", "echo/dev")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)


# env the app reads to decide it runs inside a cluster
IN_CLUSTER_ENV = (
    "KUBERNETES_SERVICE_HOST",
    "KUBERNETES_SERVICE_PORT",
    "NODE_NAME",
    "POD_NAME",
    "POD_UID",
)


@pytest.fixture(autouse=True)
def _tests_never_reach_a_cluster(monkeypatch, tmp_path_factory):
    """The CI test pod runs in-cluster with a mounted ServiceAccount token and
    the kubernetes env; without isolation the app under test would list pods
    on the real API (a 403 in the log) and take in-cluster paths that a laptop
    never takes. Tests that want the pod path set the env themselves and
    inject a fake KubeApi."""
    from app import pods

    for var in IN_CLUSTER_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(pods, "SA_DIR", tmp_path_factory.mktemp("no-serviceaccount"))


@pytest.fixture(autouse=True)
def _git_identity_is_the_suites_own(monkeypatch, tmp_path_factory):
    """Product merges (train.py, workspaces.merge) run `git merge --no-ff`
    without an identity. A dev laptop has a global gitconfig; a worker pod
    (HOME=/cache/home, UID 10003) has none, so every merge died with
    "Committer identity unknown". Give git a suite-owned global config and
    ignore the host's system config so results do not depend on where the
    suite runs. GIT_CONFIG_GLOBAL, not HOME, so uv/.claude paths stay put.
    An exported GIT_AUTHOR_*/GIT_COMMITTER_* would override every
    `git -c user.name=...` the commit helpers use, so clear them too."""
    cfg = tmp_path_factory.mktemp("gitconfig") / "gitconfig"
    cfg.write_text("[user]\n\tname = fubala-tests\n\temail = tests@fubala.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    from app import workspaces

    for k in workspaces.GIT_IDENT_KEYS:
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def production_identity():
    """Opt-in marker: a test requesting this gets the real new-install seed and
    the real `resolve_caller`."""


@pytest.fixture(autouse=True)
def _test_identity(request):
    """The identity most tests are written against: no new-install seed, and
    every caller is `legacy` while auth is off and no human token exists. Its own
    MonkeyPatch: a test's `monkeypatch.undo()` must not drop it."""
    if "production_identity" in request.fixturenames:
        yield
        return
    from app import main

    real = main.resolve_caller

    def resolve(headers, settings, token_row, human_labels, actor=None):
        if not settings.get("api_auth_enabled", False) and not human_labels:
            return "legacy", True, None
        return real(headers, settings, token_row, human_labels, actor)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(main, "resolve_caller", resolve)
        patch.setattr(main, "seed_new_install", lambda engine: None)
        yield


@pytest.fixture
def real_retention():
    """Opt-in marker: a test requesting this keeps the runner's real
    `_retention_sweep` (still against a tmp home)."""


@pytest.fixture(autouse=True)
def _retention_never_touches_the_host(request, monkeypatch, tmp_path_factory):
    """The retention code walks (and may `uv cache clean`) the user's HOME
    caches. Point it at a tmp home and make the runner's sweep a no-op unless
    the test requests `real_retention`. Replaces `retention._home`, not HOME,
    so uv/.claude paths stay put."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setattr(retention, "_home", lambda: home)
    if "real_retention" not in request.fixturenames:

        async def _no_sweep(self) -> None:
            return None

        monkeypatch.setattr(StoryRunner, "_retention_sweep", _no_sweep)


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def env(tmp_path):
    """The post-merge pause fixture; module-local `env` fixtures override it."""
    root = tmp_path / "project"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "f.txt").write_text("x\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c0")
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pm.db'}", connect_args={"check_same_thread": False}
    )
    init_db(engine)
    with session_scope(engine) as db:
        project = Project(name="p", root=str(root), post_merge_command="exit 1")
        db.add(project)
        db.flush()
        pid = project.id
    runner = StoryRunner(engine, gateway=None, registry=None)  # type: ignore[arg-type]
    return runner, engine, root, pid


@pytest.fixture
def land_calls(monkeypatch):
    calls: list[tuple] = []

    def fake_land(engine, tasks, db, story, prev, by, **kw):
        calls.append((story.id, prev, by))
        story.status = StoryStatus.DONE
        db.add(story)
        db.commit()

    monkeypatch.setattr(stories_router, "_land_executed_story", fake_land)
    return calls


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def client(tmp_path, monkeypatch, gateway) -> TestClient:
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "test.db"))
    app = create_app(gateway=gateway)
    with TestClient(app) as c:
        c.patch("/api/v1/settings", json={"story_poll_interval": 0.05, "default_model": "echo/dev"})
        yield c


def park_scheduler(client, timeout: float = 60.0) -> None:
    """Set `story_poll_interval` to 30 and wait until the scheduler has parked.

    The signal is the observed interval, not the last-tick stamp: the loop reads
    the new value only after the previous tick has ended, while a tick that
    itself runs on the new value ends 30 s later, so waiting for its stamp
    would defeat the parking.

    Limit: if the observed interval is already 30 this returns at once, although
    the current sleep may be nearly over."""
    res = client.patch("/api/v1/settings", json={"story_poll_interval": 30})
    assert res.status_code == 200, res.text
    runner = client.app.state.story_runner
    deadline = time.monotonic() + timeout
    while True:
        last_tick, interval = runner.tick_liveness()
        if interval == 30:
            return
        if time.monotonic() >= deadline:
            pytest.fail(
                f"the scheduler did not park within {timeout}s: "
                f"observed interval {interval}, last tick {last_tick}"
            )
        time.sleep(0.01)


def stop_scheduler(client):
    """Scheduler HARD-off: the loop task is cancelled and awaited, so nothing
    picks up stories or re-stamps the heartbeat afterwards. Returns the runner."""
    runner = client.app.state.story_runner
    client.portal.call(runner.stop)
    return runner


def parse_sse(text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in text.strip().split("\n\n"):
        event, data = None, None
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[len("event: ") :]
            elif line.startswith("data: "):
                import json

                data = json.loads(line[len("data: ") :])
        if event is not None:
            events.append((event, data or {}))
    return events


PUMP_CODER_MARKERS = ("=== CODE REQUEST ===", "=== FIX REQUEST ===")


class _PumpCoderGuard:
    """Records (never raises on) a pump coder prompt, then delegates. A raise
    inside the runner's task would be swallowed into a failed story, so the
    `_no_pump_coder_prompts` fixture fails the test at teardown instead."""

    def __init__(self, inner, violations: list):
        self._inner = inner
        self._violations = violations

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def stream_chat(self, *, messages, **kw):
        last = messages[-1].get("content") if messages else ""
        if isinstance(last, str):
            for marker in PUMP_CODER_MARKERS:
                if last.startswith(marker):
                    self._violations.append(f"{marker}: {last[:80]!r}")
        async for event in self._inner.stream_chat(messages=messages, **kw):
            yield event


@pytest.fixture(autouse=True)
def _no_pump_coder_prompts(monkeypatch):
    """Fail any test whose StoryRunner gateway receives a pump coder prompt.

    Autouse fixtures are set up before requested ones, so `legacy_review` saves
    the guarded `__init__` and the chain is Legacy(Guard(inner))."""
    violations: list[str] = []
    orig_init = StoryRunner.__init__

    def init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.gateway = _PumpCoderGuard(self.gateway, violations)

    monkeypatch.setattr(StoryRunner, "__init__", init)
    yield
    if violations:
        pytest.fail("pump coder prompt reached the gateway: " + "; ".join(violations))


# ---- the code review's three turns, for tests about what surrounds it --------


class _LegacyReviewGateway:
    """Wraps a test gateway that answers the old single code-review prompt.

    The code review is now three turns (inspect with tools, evidence, verdict).
    Tests that are about the verdict handling (reasons, loop guard, gates, red
    verify) keep their single-prompt fakes: the inspect turn is answered here,
    and the verdict / nudge turns are shown to the wrapped gateway as the old
    request (system, review prompt, [assistant reply, retry]). Everything else
    passes straight through."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def stream_chat(self, *, messages, tools=None, **kw):
        last = messages[-1].get("content") if messages else ""
        if not isinstance(last, str):
            last = ""
        if last.startswith(("=== CODE REVIEW REQUEST", "=== CODE REVIEW SUMMARY")):
            from app.review_evidence import CHECKLIST_ITEMS, diff_paths

            yield Delta(
                text="Inspected the change.\n"
                + "".join(f"### {item}\nnone\n" for item in CHECKLIST_ITEMS)
                + "FILES OPENED: "
                + ", ".join(diff_paths(last))
            )
            yield Usage(prompt_tokens=1, completion_tokens=1)
            return
        if last.startswith("=== REVIEW EVIDENCE"):
            messages = messages[:2]
        elif last.startswith("=== CODE REVIEW VERDICT REQUIRED"):
            messages = [*messages[:2], messages[-2], messages[-1]]
        async for event in self._inner.stream_chat(messages=messages, tools=tools, **kw):
            yield event


@pytest.fixture
def legacy_review(monkeypatch):
    """Collapse the review's evidence phase for tests that are not about it: a
    wrapped gateway (see above) and a ledger that always holds a green
    changed-test run and a killed mutation."""
    from app import review_evidence
    from app.runner import StoryRunner

    orig_init = StoryRunner.__init__

    def init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self.gateway = _LegacyReviewGateway(self.gateway)

    async def evidence(self, story_id, ledger, entries, **kw):
        ledger.mutations_block = True
        ledger.test_run = review_evidence.TestRun("tests", 0, ["tests/test_x.py"])
        ledger.mutations = [
            review_evidence.MutationRun(
                review_evidence.Mutation("x.py", 1, "a", "b"), "killed", 1
            )
        ]

    monkeypatch.setattr(StoryRunner, "__init__", init)
    monkeypatch.setattr(StoryRunner, "_review_evidence", evidence)


@pytest.fixture(autouse=True)
def _no_commit_check_waits():
    """The unknown-check counter is process memory: each test starts at zero."""
    from app import finish

    finish._waits.clear()


@pytest.fixture
def stub_proof(monkeypatch):
    """Opt-in, for tests that fake a merge and whose subject is not landing:
    every approval check passes and every proof is True (never autouse)."""
    from app import finish, workspaces

    def proven(db, story, *args):
        sha = story.approved_sha or story.pushed_sha or "stub"
        return finish.Proof(True, sha=sha, branch="main")

    def proven_pr(db, story, merge_sha, head_sha):
        proof = proven(db, story)
        if merge_sha:
            proof = finish.Proof(True, sha=str(merge_sha), branch=proof.branch)
        return proof

    for name in ("prove_sha", "prove_member"):
        monkeypatch.setattr(finish, name, proven)
    monkeypatch.setattr(finish, "prove_pr", proven_pr)
    monkeypatch.setattr(
        finish,
        "confirm_proof",
        lambda ctx, sha: finish.Proof(True, sha=sha, branch="main"),
    )
    monkeypatch.setattr(finish, "check_approval", lambda *args: None)
    monkeypatch.setattr(finish, "check_commits", lambda *args: (True, []))
    monkeypatch.setattr(
        finish, "fetched_head", lambda db, story: story.pushed_sha or "stub"
    )
    monkeypatch.setattr(
        finish, "head_context", lambda db, story: story.pushed_sha or "stub"
    )
    monkeypatch.setattr(finish, "fetch_head", lambda ctx: ctx)
    monkeypatch.setattr(workspaces, "merge_blocker", lambda root, story_id: None)


@pytest.fixture
def guard_world(tmp_path):
    """A project root with a bare origin."""
    root, bare = tmp_path / "root", tmp_path / "origin.git"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    finish_guard_helpers.git(root, "init", "-q", "-b", "main")
    finish_guard_helpers.commit_file(root, "README.md")
    finish_guard_helpers.git(root, "remote", "add", "origin", str(bare))
    finish_guard_helpers.git(root, "push", "-q", "origin", "main")
    return root, bare


@pytest.fixture
def guard_client(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "t.db"))
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def idle_scheduler(monkeypatch):
    """The stories here are in flight without a run: nothing may pick them up."""

    async def idle(self, model_slots):
        pass

    monkeypatch.setattr(StoryRunner, "_tick", idle)


@pytest.fixture
def app_client(tmp_path, monkeypatch, gateway):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mcp.db"))
    with TestClient(create_app(gateway=gateway)) as c:
        c.patch("/api/v1/settings", json={"story_poll_interval": 0.05, "default_model": "echo/dev"})
        yield c


_open_clients: list = []


@pytest.fixture
def _close_clients():
    # an entered TestClient keeps its scheduler ticking in this xdist worker:
    # it drained review_trigger's process-global dirty set behind later tests
    yield
    while _open_clients:
        _open_clients.pop().__exit__(None, None, None)


@pytest.fixture
def no_local_cli(monkeypatch):
    """Any local claude child process fails the test."""
    from app.providers import claude_code as cc

    calls: list[object] = []

    async def spawn(*a, **kw):
        calls.append(a)
        raise AssertionError("claude_code._spawn called")

    async def create_subprocess_exec(*a, **kw):
        calls.append(a)
        raise AssertionError("create_subprocess_exec called")

    monkeypatch.setattr(cc, "_spawn", spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_subprocess_exec)
    return calls


@pytest.fixture
def spec_pod_env(monkeypatch):
    from app import pods

    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    pods._WARNED.clear()
    pods._FALLBACK_HELD.clear()
    yield
    pods.set_kube_factory(None)
    pods._LIVE.clear()
    pods._FALLBACK_HELD.clear()


@pytest.fixture
def world(tmp_path, monkeypatch):
    for k, v in (("NAME", "t"), ("EMAIL", "t@t")):
        monkeypatch.setenv(f"GIT_AUTHOR_{k}", v)
        monkeypatch.setenv(f"GIT_COMMITTER_{k}", v)
    bare = tmp_path / "remote.git"
    local_merge_helpers.git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    root = tmp_path / "project"
    local_merge_helpers.git(tmp_path, "clone", "-q", str(bare), str(root))
    local_merge_helpers.git(root, "checkout", "-q", "-b", "main")
    local_merge_helpers.commit_file(root, "a.txt", "a\n", "main")
    local_merge_helpers.git(root, "branch", "-q", "--set-upstream-to=origin/main")
    other = tmp_path / "other"
    local_merge_helpers.git(tmp_path, "clone", "-q", str(bare), str(other))
    local_merge_helpers.git(other, "checkout", "-q", "-b", BRANCH)
    local_merge_helpers.commit_file(other, "story.txt", "story\n", BRANCH)
    local_merge_helpers.git(other, "checkout", "-q", "main")
    return SimpleNamespace(root=root, bare=bare, other=other)


@pytest.fixture
def site(world, tmp_path, monkeypatch):
    from sqlmodel import Session, SQLModel, create_engine

    from app import runner
    from app.models import Project, ProjectDelivery, Story, StoryStatus

    token = tmp_path / "token"
    token.write_text("tok\n")
    engine = create_engine(f"sqlite:///{tmp_path / 's.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
    monkeypatch.setattr(runner, "_land_behind", lambda *a, **k: (True, "b" * 40))
    monkeypatch.setattr(runner, "_land_race_detected", lambda *a, **k: (True, "b" * 40))
    with Session(engine) as db:
        project = Project(
            name="p", root=str(world.root), delivery=ProjectDelivery.PUSH,
            pr_api_base="http://x", pr_repo="o/r", pr_base_branch="main",
            pr_token_file=str(token),
        )
        db.add(project)
        db.commit()
        story = Story(
            id=SID, title="t", status=StoryStatus.LANDING, project_id=project.id,
            pr_index=3, pr_url="https://x/3",
            pushed_sha=local_merge_helpers.git(world.bare, "rev-parse", BRANCH),
            approved_sha=HEAD,  # the head _SiteForge reports
        )
        db.add(story)
        db.commit()
        yield db, story
