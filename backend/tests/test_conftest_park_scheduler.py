"""`park_scheduler` returns only after the running tick has ended."""

import asyncio
import threading

import pytest
from conftest import park_scheduler

from app.runner import StoryRunner


def _delay_one_tick(monkeypatch, seconds: float) -> tuple[threading.Event, threading.Event]:
    """Make the next tick await `seconds` first; returns (started, ended)."""
    started, ended = threading.Event(), threading.Event()
    real_tick = StoryRunner._tick

    async def tick(self, model_slots):
        if started.is_set():
            return await real_tick(self, model_slots)
        started.set()
        await asyncio.sleep(seconds)
        await real_tick(self, model_slots)
        ended.set()

    monkeypatch.setattr(StoryRunner, "_tick", tick)
    return started, ended


def test_park_scheduler_waits_for_a_slow_tick(client, monkeypatch):
    started, ended = _delay_one_tick(monkeypatch, 1.0)
    assert started.wait(30), "no tick started"

    park_scheduler(client)

    assert ended.is_set()
    assert client.app.state.story_runner.tick_liveness()[1] == 30


def test_park_scheduler_fails_at_the_deadline(client, monkeypatch):
    started, _ = _delay_one_tick(monkeypatch, 600.0)
    assert started.wait(30), "no tick started"
    last_tick, interval = client.app.state.story_runner.tick_liveness()

    with pytest.raises(pytest.fail.Exception) as failure:
        park_scheduler(client, timeout=0.5)

    assert str(failure.value) == (
        "the scheduler did not park within 0.5s: "
        f"observed interval {interval}, last tick {last_tick}"
    )
