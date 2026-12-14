"""A provider limit recorded as a hold is the whole wait: no per-story
backoff on top of it, and one "stays queued" log line per story per hold."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from sqlmodel import Session, select
from test_slots import SlotGateway, make_runner, status_of

from app.models import Story, StoryEvent, StoryStatus
from app.providers import GatewayError
from app.providers import claude_code as cc
from app.registry import ProviderRegistry
from app.runner import PROBE_HOLD_REASON_PREFIX, StoryRunner, fair_order_key

FABLE = "claude-max/claude-fable-5-1"


def _runner(tmp_path, monkeypatch) -> tuple[StoryRunner, list[str]]:
    """A runner whose ticks record launches instead of running stories."""
    runner = make_runner(tmp_path, SlotGateway(), spec_model="", review_model="")
    launched: list[str] = []
    monkeypatch.setattr(runner.registry, "resolve_usable", lambda _m: (None, None))
    monkeypatch.setattr(runner, "_launch", lambda payload, _coder: launched.append(payload["id"]))
    runner._next_proc_sweep = float("inf")
    return runner, launched


def _add(runner: StoryRunner, title: str, status: str, **fields) -> str:
    with Session(runner.engine) as db:
        story = Story(title=title, status=status, model=FABLE, **fields)
        db.add(story)
        db.commit()
        return story.id


def _set_status(runner: StoryRunner, sid: str, status: str) -> None:
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        story.status = status
        db.add(story)
        db.commit()


def _last_status_event(runner: StoryRunner, sid: str) -> dict:
    with Session(runner.engine) as db:
        row = db.exec(
            select(StoryEvent)
            .where(StoryEvent.story_id == sid, StoryEvent.kind == "status")
            .order_by(StoryEvent.id.desc())
        ).first()
    return json.loads(row.data)


def _fable_limit() -> GatewayError:
    return cc._fail(
        "claude-max",
        "You've reached your Fable limit. Switch to another model to continue.",
        "tok",
        model=FABLE,
    )


def _stays_queued(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "stays queued" in r.getMessage()]


def test_stays_queued_logs_once_per_story_per_hold(tmp_path, monkeypatch, caplog):
    runner, launched = _runner(tmp_path, monkeypatch)
    ids = [_add(runner, f"s{i}", StoryStatus.QUEUED) for i in range(10)]
    first = datetime.now(UTC) + timedelta(hours=1)
    runner.set_provider_hold(FABLE, first, "rate limit: Fable limit")

    async def ticks(n: int) -> None:
        for _ in range(n):
            await runner._tick(1)

    with caplog.at_level(logging.INFO, logger="app.runner"):
        asyncio.run(ticks(50))
        lines = _stays_queued(caplog)
        assert len(lines) == 10
        assert {line.split()[1] for line in lines} == set(ids)
        assert launched == []

        # a new hold (different end time) logs again, once per story
        runner.set_provider_hold(FABLE, first + timedelta(minutes=30), "rate limit: again")
        asyncio.run(ticks(50))
        assert len(_stays_queued(caplog)) == 20

        # the hold is gone: the entries go with it, and a later hold logs anew
        assert runner.clear_provider_hold("claude-max") is True
        asyncio.run(ticks(1))
        assert sorted(launched) == sorted(ids)
        assert runner._hold_logged == {}


def test_limit_with_a_recorded_hold_waits_for_the_hold_only(tmp_path, monkeypatch, caplog):
    runner, launched = _runner(tmp_path, monkeypatch)
    sid = _add(runner, "limited", StoryStatus.IN_PROGRESS)

    with caplog.at_level(logging.INFO, logger="app.runner"):
        runner._handle_gateway_error(sid, _fable_limit())
    assert status_of(runner, sid) == StoryStatus.QUEUED
    assert sid not in runner._backoff
    assert sid not in runner._attempts
    (hold,) = runner.provider_holds()
    event = _last_status_event(runner, sid)
    assert event["provider_requeue"] is True and event["hold_wait"] is True
    assert event["attempt"] == 0
    assert "retry_at" not in event
    assert event["hold_until"] == hold["until"]
    until = datetime.fromisoformat(hold["until"]).strftime("%Y-%m-%d %H:%M UTC")
    assert event["note"] == f"provider rate limit; waits for hold until {until}"
    assert event["provider"]["classification"] == "rate_limit"
    requeue_logs = [r.getMessage() for r in caplog.records if sid in r.getMessage()]
    assert requeue_logs == [f"story {sid} rate limit; waits for hold until {until}"]

    # a second limit answer inside the same hold: still nothing stacks
    _set_status(runner, sid, StoryStatus.IN_PROGRESS)
    runner._handle_gateway_error(sid, _fable_limit())
    assert sid not in runner._backoff and sid not in runner._attempts
    assert _last_status_event(runner, sid)["attempt"] == 0

    # held together with stories that never backed off
    others = [_add(runner, f"fresh{i}", StoryStatus.QUEUED) for i in range(3)]
    asyncio.run(runner._tick(1))
    assert launched == []

    # the hold ends: the first tick launches all of them, in fair order
    with Session(runner.engine) as db:
        now = datetime.now(UTC)
        expected = [
            s.id
            for s in sorted(
                (db.get(Story, i) for i in [sid, *others]),
                key=lambda s: fair_order_key(s, now),
            )
        ]
    assert runner.clear_provider_hold("claude-max") is True
    asyncio.run(runner._tick(1))
    assert launched == expected


def test_hold_wait_story_starts_on_the_first_tick_after_the_hold_expires(
    tmp_path, monkeypatch
):
    runner, launched = _runner(tmp_path, monkeypatch)
    sid = _add(runner, "limited", StoryStatus.IN_PROGRESS)
    runner._handle_gateway_error(sid, _fable_limit())
    asyncio.run(runner._tick(1))
    assert launched == []
    # the hold's end time passes
    runner._provider_holds[FABLE] = (
        datetime.now(UTC) - timedelta(seconds=1),
        runner._provider_holds[FABLE][1],
    )
    asyncio.run(runner._tick(1))
    assert launched == [sid]


def test_connection_error_keeps_the_backoff(tmp_path, monkeypatch):
    runner, _launched = _runner(tmp_path, monkeypatch)
    sid = _add(runner, "flaky", StoryStatus.IN_PROGRESS)
    # a recorded hold changes nothing for an error that is no limit
    runner.set_provider_hold(FABLE, datetime.now(UTC) + timedelta(hours=1), "rate limit")
    runner._handle_gateway_error(
        sid, GatewayError("[claude-max] APIConnectionError: connection closed")
    )
    assert status_of(runner, sid) == StoryStatus.QUEUED
    assert sid in runner._backoff and runner._attempts[sid] == 1
    event = _last_status_event(runner, sid)
    assert "retry in ~5 min (attempt 1)" in event["note"]
    assert event["attempt"] == 1
    assert datetime.fromisoformat(event["retry_at"]) > datetime.now(UTC)
    assert "hold_wait" not in event


def test_rate_limit_without_a_gating_hold_keeps_the_backoff(tmp_path, monkeypatch):
    runner, _launched = _runner(tmp_path, monkeypatch)
    # no hold at all
    sid = _add(runner, "no hold", StoryStatus.IN_PROGRESS)
    runner._requeue_for_rate_limit(sid, "429", classification="rate_limit")
    assert sid in runner._backoff and runner._attempts[sid] == 1
    assert "retry in ~5 min (attempt 1)" in _last_status_event(runner, sid)["note"]

    # a provider hold does not gate a spec-stage pickup of an internal story:
    # without the backoff the story would relaunch on every tick
    other = _add(runner, "not gated", StoryStatus.IN_PROGRESS)
    runner.set_provider_hold("claude-max", datetime.now(UTC) + timedelta(hours=1), "limit")
    runner._requeue_for_rate_limit(other, "429", classification="rate_limit")
    assert other in runner._backoff and runner._attempts[other] == 1
    assert "retry_at" in _last_status_event(runner, other)

    # the same hold gates a code-stage pickup: that story waits for the hold
    coder = _add(runner, "gated", StoryStatus.EXECUTING, base_ref="main", spec="x")
    runner._requeue_for_rate_limit(coder, "429", classification="rate_limit")
    assert coder not in runner._backoff and coder not in runner._attempts
    assert _last_status_event(runner, coder)["hold_wait"] is True


def test_probe_hold_requeue_still_backs_off(tmp_path, monkeypatch):
    runner, _launched = _runner(tmp_path, monkeypatch)
    sid = _add(runner, "probe", StoryStatus.IN_PROGRESS)
    runner.set_provider_hold(
        FABLE,
        datetime.now(UTC) + timedelta(minutes=15),
        f"{PROBE_HOLD_REASON_PREFIX}: {FABLE}",
    )
    runner._requeue_for_rate_limit(
        sid,
        "boom",
        reason=PROBE_HOLD_REASON_PREFIX,
        classification="rate_limit",
        facts={"unrecognized_model": True, "model": FABLE},
    )
    assert sid in runner._backoff and runner._attempts[sid] == 1
    event = _last_status_event(runner, sid)
    assert "retry in ~5 min (attempt 1)" in event["note"]
    assert "retry_at" in event and "hold_wait" not in event
    assert event["provider"]["unrecognized_model"] is True


def test_hold_wait_does_not_block_or_count_after_a_restart(tmp_path, monkeypatch):
    runner, _launched = _runner(tmp_path, monkeypatch)
    sid = _add(runner, "restart", StoryStatus.IN_PROGRESS)
    # one real backoff first, so the unchanged count is not just zero
    runner._requeue_for_rate_limit(sid, "boom", classification="server_error")
    assert runner._attempts[sid] == 1
    runner._backoff.pop(sid)  # the pickup that leads to the limit answer
    _set_status(runner, sid, StoryStatus.IN_PROGRESS)
    runner._handle_gateway_error(sid, _fable_limit())
    assert sid not in runner._backoff and runner._attempts[sid] == 1
    event = _last_status_event(runner, sid)
    assert event["hold_wait"] is True and event["attempt"] == 1
    assert "retry_at" not in event

    # restart inside the hold: the hold is forgotten, nothing else blocks
    fresh = StoryRunner(runner.engine, SlotGateway(), registry=ProviderRegistry(runner.engine))
    assert fresh.provider_holds() == []
    with Session(fresh.engine) as db:
        assert fresh._persisted_retry_waits(db, [sid]) == set()
    assert fresh._provider_requeue_attempt(sid) == 1
    launched: list[str] = []
    monkeypatch.setattr(fresh.registry, "resolve_usable", lambda _m: (None, None))
    monkeypatch.setattr(fresh, "_launch", lambda payload, _coder: launched.append(payload["id"]))
    fresh._next_proc_sweep = float("inf")
    asyncio.run(fresh._tick(1))
    assert launched == [sid]
    # the run re-detects the limit: held again, still no stacked backoff
    fresh._handle_gateway_error(sid, _fable_limit())
    assert sid not in fresh._backoff
    assert _last_status_event(fresh, sid)["attempt"] == 1
    assert "retry_at" not in _last_status_event(fresh, sid)
