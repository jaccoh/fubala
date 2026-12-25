"""Worker image staleness: /health and the verify-pod start note."""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import event
from sqlmodel import Session
from test_pod_executor import SETTINGS, Clock, FakeKube

from app import pods, worker_tags
from app.config import Settings
from app.db import init_db, make_engine
from app.models import AppSetting
from app.settings_store import SETTINGS_KEY, cached_worker_image, load_settings, save_settings

OLD, NEW = "20261106-3719", "20261119-5218"
TAGS = [OLD, NEW, f"{OLD}-candidate", "latest"]


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    worker_tags.reset()
    yield
    monkeypatch.setattr(worker_tags, "_fetch", worker_tags.fetch_tags)
    worker_tags.reset()


def prime(monkeypatch, fetch):
    """Run one refresh synchronously through the injected fetch."""
    monkeypatch.setattr(worker_tags, "_fetch", fetch)
    worker_tags.reset()
    worker_tags._refresh()


def boom(repo):
    raise OSError("registry unreachable")


def start_pod(tag):
    events: list = []
    clock = Clock()
    ex = pods.PodExecutor(
        "abc123",
        {**SETTINGS, "worker_image": tag},
        kube_factory=lambda: FakeKube(),
        clock=clock,
        sleep=clock.sleep,
        on_pod_event=lambda kind, data: events.append((kind, data)),
    )
    ex._create(FakeKube())
    return events


def test_health_names_both_tags_when_stale(client, monkeypatch):
    prime(monkeypatch, lambda repo: TAGS)
    client.patch("/api/v1/settings", json={"worker_image": OLD})
    r = client.get("/api/v1/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    body = r.json()
    assert body["worker_image"] == OLD and body["worker_image_newest"] == NEW
    assert body["worker_image_stale"] is True
    assert OLD in body["worker_image_warning"] and NEW in body["worker_image_warning"]
    assert body["worker_image_age_days"] > 0


def test_health_probe_reads_worker_image_from_memory(client, monkeypatch):
    prime(monkeypatch, lambda repo: TAGS)
    client.patch("/api/v1/settings", json={"worker_image": OLD})
    loads: list = []

    def no_load(engine):
        loads.append(engine)
        raise AssertionError("the probe must not load settings")

    # not app.runner.load_settings: the scheduler calls that one on the loop
    monkeypatch.setattr("app.settings_store.load_settings", no_load)
    monkeypatch.setattr("app.routers.health.load_settings", no_load, raising=False)
    statements: list = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = client.app.state.ready_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        client.app.state.ready_last = None  # the probe really runs its check
        r = client.get("/api/v1/health")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert r.status_code == 200 and r.json()["status"] == "ok"
    body = r.json()
    assert body["worker_image"] == OLD and body["worker_image_newest"] == NEW
    assert body["worker_image_stale"] is True
    assert body["worker_image_warning"] == worker_tags.warning(OLD, NEW)
    assert body["worker_image_age_days"] == worker_tags.tag_age_days(OLD)
    assert not loads
    assert statements and set(statements) == {"SELECT 1"}


def test_cached_worker_image_follows_save_and_load(tmp_path):
    engine = make_engine(Settings(database_path=tmp_path / "cache.db"))
    init_db(engine)
    assert cached_worker_image(engine) == ""
    save_settings(engine, {"worker_image": f" {OLD} "})
    assert cached_worker_image(engine) == OLD
    with Session(engine) as db:
        row = db.get(AppSetting, SETTINGS_KEY)
        row.value = f'{{"worker_image": "{NEW}"}}'
        db.add(row)
        db.commit()
    assert cached_worker_image(engine) == OLD
    load_settings(engine)
    assert cached_worker_image(engine) == NEW


def test_health_no_warning_when_equal(client, monkeypatch):
    prime(monkeypatch, lambda repo: TAGS)
    client.patch("/api/v1/settings", json={"worker_image": NEW})
    body = client.get("/api/v1/health").json()
    assert body["worker_image_stale"] is False and body["worker_image_warning"] is None


def test_registry_error_no_warning_and_health_200(client, monkeypatch):
    prime(monkeypatch, boom)
    client.patch("/api/v1/settings", json={"worker_image": OLD})
    r = client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json()["worker_image_stale"] is False
    assert r.json()["worker_image_warning"] is None
    assert r.json()["worker_image_newest"] is None


def test_pod_start_event_names_both_tags(monkeypatch):
    prime(monkeypatch, lambda repo: TAGS)
    events = start_pod(OLD)
    stale = [d for k, d in events if k == "worker_image_stale"]
    assert stale and stale[0]["current"] == OLD and stale[0]["newest"] == NEW


def test_pod_start_no_event_when_equal_or_unknown(monkeypatch):
    prime(monkeypatch, lambda repo: TAGS)
    assert not [k for k, _ in start_pod(NEW) if k == "worker_image_stale"]
    prime(monkeypatch, boom)
    assert not [k for k, _ in start_pod(OLD) if k == "worker_image_stale"]


def test_readers_never_fetch_inline(monkeypatch):
    called = threading.Event()
    monkeypatch.setattr(worker_tags, "_fetch", lambda repo: (called.set(), TAGS)[1])
    worker_tags.reset()
    assert worker_tags.cached_newest() is None  # first read: cache empty
    assert called.wait(2)
