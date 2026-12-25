from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import pytest
from test_fallback_cap import _setup, _state
from test_fallback_cap import env as pod_env  # noqa: F401
from test_pod_executor import FakeKube, executor

from app import pods
from app.db import session_scope
from app.models import Story, StoryStatus, utcnow
from app.runner import SLOT_WAIT_LIMIT_S


class QuotaKube(FakeKube):
    def __init__(self, quota=None, error=None):
        super().__init__()
        self.quota = quota
        self.error = error
        self.reads: list[str] = []

    def read_resource_quota(self, name):
        self.reads.append(name)
        if self.error:
            raise self.error
        return self.quota


@pytest.fixture(autouse=True)
def reset_warned(monkeypatch):
    monkeypatch.setattr(pods, "_WARNED", set())
    monkeypatch.delenv("FUBALA_QUOTA_NAME", raising=False)


FULL = {
    "hard": {"limits.memory": "50Gi", "pods": "8"},
    "used": {"limits.memory": "48Gi", "pods": "7"},
}


def test_full_quota_creates_no_pod_and_names_the_quota():
    kube = QuotaKube(FULL)
    with pytest.raises(pods.QuotaFull) as ei:
        executor(kube, worker_memory_limit="4Gi")._create(kube)
    assert ei.value.note == "waiting: namespace quota full (limits.memory 48Gi/50Gi, pods 7/8)"
    assert isinstance(ei.value, pods.FallbackCapFull)
    assert kube.created == []
    assert kube.reads == ["fubala"]


def test_requests_memory_only_listed_when_it_refuses():
    quota = {"hard": {"requests.memory": "10Gi"}, "used": {"requests.memory": "10Gi"}}
    kube = QuotaKube(quota)
    with pytest.raises(pods.QuotaFull) as ei:
        executor(kube)._create(kube)
    assert ei.value.note == "waiting: namespace quota full (requests.memory 10Gi/10Gi)"


def test_quota_with_room_creates_one_pod():
    kube = QuotaKube({"hard": {"limits.memory": "50Gi", "pods": "8"},
                      "used": {"limits.memory": "40Gi", "pods": "3"}})  # fmt: skip
    executor(kube, worker_memory_limit="4Gi")._create(kube)
    assert len(kube.created) == 1


def test_quota_name_env(monkeypatch):
    monkeypatch.setenv("FUBALA_QUOTA_NAME", "other")
    kube = QuotaKube(FULL)
    assert pods.quota_preflight(kube, "4Gi", "1Gi")
    assert kube.reads == ["other"]


def test_unreadable_quota_creates_pod_one_warning(caplog):
    caplog.set_level(logging.WARNING, logger="app.pods")
    err = RuntimeError("forbidden")
    err.status = 403
    for _ in range(2):
        kube = QuotaKube(error=err)
        executor(kube)._create(kube)
        assert len(kube.created) == 1
    assert len([r for r in caplog.records if "quota unreadable (403)" in r.message]) == 1


def test_none_and_bad_quantity_degrade():
    assert pods.quota_preflight(QuotaKube(None), "4Gi", "1Gi") is None
    bad = {"hard": {"limits.memory": "5x"}, "used": {"limits.memory": "1Gi"}}
    assert pods.quota_preflight(QuotaKube(bad), "4Gi", "1Gi") is None


def test_runner_requeue_writes_quota_note(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube())
    from test_fallback_cap import _set_in_flight

    _set_in_flight(r)
    r._requeue_fallback_wait("s3", 2, note="waiting: namespace quota full (pods 8/8)")
    status, notes, _ = _state(r)
    assert status == StoryStatus.QUEUED
    assert "waiting: namespace quota full (pods 8/8)" in notes
    assert not [n for n in notes if "dev-node slot" in n]


def test_runner_silent_requeue_writes_quota_note(tmp_path, monkeypatch):
    r = _setup(tmp_path, monkeypatch, FakeKube())
    from test_fallback_cap import _set_in_flight

    _set_in_flight(r)
    r._silent_pickup.add("s3")
    r._requeue_fallback_wait("s3", 2, note="waiting: namespace quota full (pods 8/8)")
    _, notes, _ = _state(r)
    assert "waiting: namespace quota full (pods 8/8)" in notes
    assert not [n for n in notes if "dev-node slot" in n]


@pytest.mark.usefixtures("pod_env")
def test_freed_quota_place_goes_to_the_story_past_the_start_limit(tmp_path, monkeypatch):
    kube = QuotaKube({"hard": {"pods": "8"}, "used": {"pods": "8"}})
    r = _setup(tmp_path, monkeypatch, kube, mode="pod")
    r.registry.seed_if_empty()
    with session_scope(r.engine) as db:
        aged = db.get(Story, "s3")
        aged.status = StoryStatus.QUEUED
        aged.model = "echo/dev"
        aged.startable_since = utcnow() - timedelta(seconds=SLOT_WAIT_LIMIT_S + 1)
        db.add(Story(id="u1", title="u", status=StoryStatus.IN_PROGRESS, priority="urgent"))

    def since():
        with session_scope(r.engine) as db:
            return db.get(Story, "s3").startable_since

    async def gate(story_id):
        r._executors[story_id] = r._make_executor(story_id, asyncio.get_running_loop())
        return await r._fallback_gate(story_id)

    async def scenario():
        before = since()
        for _ in range(2):
            r._silent_pickup.add("s3")
            assert await gate("s3") is False
        assert any("namespace quota full" in n for n in _state(r)[1])
        assert since() == before

        kube.quota = None  # one place comes free; the urgent story asks first
        assert await gate("u1") is False
        r._silent_pickup.add("s3")
        assert await gate("s3") is True
        assert since() is None
        assert _state(r)[0] == StoryStatus.IN_PROGRESS

    asyncio.run(scenario())
