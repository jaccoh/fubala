"""A provider limit recorded as a hold is the whole wait: no per-story
backoff on top of it, and one "stays queued" log line per story per hold."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from headless_helpers import install_fake_claude
from sqlmodel import Session, select
from test_delivery_push import _advance_origin_main, _pushed_story_branch
from test_slots import SlotGateway, coder_settings, make_runner, status_of

from app import headless as hx
from app import workspaces
from app.models import Project, ProjectDelivery, Story, StoryEvent, StoryNote, StoryStatus
from app.providers import GatewayError
from app.providers import claude_code as cc
from app.registry import ProviderRegistry
from app.runner import (
    CONFLICT_ROUND_PREFIX,
    PROBE_HOLD_REASON_PREFIX,
    StoryRunner,
    fair_order_key,
)

FABLE = "claude-max/claude-fable-5-1"


def _runner(tmp_path, monkeypatch) -> tuple[StoryRunner, list[str]]:
    """A runner whose ticks record launches instead of running stories."""
    runner = make_runner(tmp_path, SlotGateway(), spec_model="", review_model="")
    launched: list[str] = []
    monkeypatch.setattr(runner.registry, "resolve_usable", lambda _m: (None, None))
    monkeypatch.setattr(runner, "_launch", lambda payload, _coder: launched.append(payload["id"]))
    runner._next_proc_sweep = float("inf")
    return runner, launched


def _restart(runner: StoryRunner, monkeypatch) -> tuple[StoryRunner, list[str]]:
    """A new runner on the same database, ticks recording launches."""
    fresh = StoryRunner(runner.engine, SlotGateway(), registry=ProviderRegistry(runner.engine))
    launched: list[str] = []
    monkeypatch.setattr(fresh.registry, "resolve_usable", lambda _m: (None, None))
    monkeypatch.setattr(fresh, "_launch", lambda payload, _coder: launched.append(payload["id"]))
    fresh._next_proc_sweep = float("inf")
    return fresh, launched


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

    # restart inside the hold: the hold is still there, nothing launches
    fresh, launched = _restart(runner, monkeypatch)
    assert [h["provider_id"] for h in fresh.provider_holds()] == ["claude-max"]
    with Session(fresh.engine) as db:
        assert fresh._persisted_retry_waits(db, [sid]) == set()
    assert fresh._provider_requeue_attempt(sid) == 1
    asyncio.run(fresh._tick(1))
    assert launched == []
    # cleared: gone after another restart too, and the story starts
    assert fresh.clear_provider_hold("claude-max") is True
    again, launched = _restart(fresh, monkeypatch)
    assert again.provider_holds() == []
    asyncio.run(again._tick(1))
    assert launched == [sid]
    # the run re-detects the limit: held again, still no stacked backoff
    again._handle_gateway_error(sid, _fable_limit())
    assert sid not in again._backoff
    assert _last_status_event(again, sid)["attempt"] == 1
    assert "retry_at" not in _last_status_event(again, sid)


# -- a limit never leaves the branch changed ---------------------------------

CODER_MODEL = "zai-plan/glm-5.3"
HOLD = "zai-plan"


def _git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(cwd, path: str, content: str) -> str:
    (Path(cwd) / path).write_text(content)
    _git(cwd, "add", "-A")
    _git(cwd, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"edit {path}")
    return _git(cwd, "rev-parse", "HEAD")


def _fake_cli(tmp_path, monkeypatch, mode: str, **env: str) -> list[str]:
    """Put the fake CLI on PATH; returns the list of prompts it was run with."""
    bindir = install_fake_claude(tmp_path, mode, env=env)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    calls: list[str] = []
    real = hx.run_code_stage

    def recorded(**kw):
        calls.append(kw["prompt"])
        return real(**kw)

    monkeypatch.setattr(hx, "run_code_stage", recorded)
    return calls


def _coder_story(tmp_path) -> tuple[StoryRunner, str, str, Path]:
    """(runner, story id, project root, worktree) of an executing story."""
    settings = coder_settings(tmp_path)
    runner = make_runner(tmp_path, SlotGateway(), **settings)
    root = settings["project_root"]
    with Session(runner.engine) as db:
        story = Story(
            title="s", status=StoryStatus.EXECUTING, model=CODER_MODEL, spec="do it"
        )
        db.add(story)
        db.commit()
        sid = story.id
    wt, base, _new = workspaces.create(root, sid)
    _set(runner, sid, base_ref=base)
    return runner, sid, root, Path(wt)


def _set(runner: StoryRunner, sid: str, **fields) -> None:
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        for key, value in fields.items():
            setattr(story, key, value)
        db.add(story)
        db.commit()


def _story(runner: StoryRunner, sid: str) -> Story:
    with Session(runner.engine) as db:
        return db.get(Story, sid)


def _bodies(runner: StoryRunner, sid: str) -> list[str]:
    with Session(runner.engine) as db:
        return list(db.exec(select(StoryNote.body).where(StoryNote.story_id == sid)).all())


def _run(runner: StoryRunner, sid: str) -> None:
    async def go() -> None:
        runner._running.add(sid)
        await runner._run_coder(sid)

    asyncio.run(go())


def _history(root: str, sid: str) -> list[str]:
    return _git(root, "rev-list", f"fubala/{sid}").split()


def _diverge(root: str, wt: Path, path: str = "a.txt", main_path: str = "a.txt") -> None:
    _commit(wt, path, "story\n")
    _commit(root, main_path, "main\n")


def test_hold_set_after_the_launch_stops_before_the_cli(tmp_path, monkeypatch):
    calls = _fake_cli(tmp_path, monkeypatch, "ok")
    runner, sid, root, _wt = _coder_story(tmp_path)
    before = _history(root, sid)
    real = runner._model_pool.acquire

    async def acquire(*args, **kwargs):
        runner.set_provider_hold(HOLD, datetime.now(UTC) + timedelta(hours=1), "limit")
        return await real(*args, **kwargs)

    monkeypatch.setattr(runner._model_pool, "acquire", acquire)
    _run(runner, sid)
    assert _story(runner, sid).status == StoryStatus.QUEUED
    assert calls == []
    assert _history(root, sid) == before


def test_retry_at_executing_under_a_hold_is_queued(tmp_path, monkeypatch):
    runner, sid, root, wt = _coder_story(tmp_path)
    _diverge(root, wt)
    before = _history(root, sid)
    launched: list[str] = []
    monkeypatch.setattr(runner.registry, "resolve_usable", lambda _m: (None, None))
    monkeypatch.setattr(runner, "_launch", lambda payload, _coder: launched.append(payload["id"]))
    runner._next_proc_sweep = float("inf")
    runner.set_provider_hold(HOLD, datetime.now(UTC) + timedelta(hours=1), "limit")
    asyncio.run(runner._tick(1))
    assert _story(runner, sid).status == StoryStatus.QUEUED
    assert "waits for hold until" in _last_status_event(runner, sid)["note"]
    assert launched == []
    assert _history(root, sid) == before
    assert not workspaces.merge_in_progress(wt)


def test_limit_after_a_clean_take_in_restores_the_branch(tmp_path, monkeypatch):
    calls = _fake_cli(tmp_path, monkeypatch, "ratelimit")
    runner, sid, root, wt = _coder_story(tmp_path)
    _diverge(root, wt, "mine.txt", "theirs.txt")
    before, base = _history(root, sid), _story(runner, sid).base_ref
    _run(runner, sid)
    assert len(calls) == 1
    assert _story(runner, sid).status == StoryStatus.QUEUED
    assert [h["provider_id"] for h in runner.provider_holds()] == [HOLD]
    assert _history(root, sid) == before
    assert _story(runner, sid).base_ref == base


def test_limit_after_the_coder_changed_files_keeps_the_work(tmp_path, monkeypatch):
    _fake_cli(tmp_path, monkeypatch, "ratelimit", FAKE_CLAUDE_LIMIT_WRITE="half.txt")
    runner, sid, root, wt = _coder_story(tmp_path)
    _diverge(root, wt, "mine.txt", "theirs.txt")
    _run(runner, sid)
    assert _story(runner, sid).status == StoryStatus.QUEUED
    assert (wt / "half.txt").read_text() == "half done\n"


def _push_story(tmp_path) -> tuple[StoryRunner, str, str, str, str]:
    """A push-delivery story whose pushed branch lacks the advanced main:
    (runner, root, pushed sha, main tip, old base_ref)."""
    repo, _bare, pushed = _pushed_story_branch(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    tip = _advance_origin_main(repo)
    runner = make_runner(
        tmp_path, SlotGateway(), project_root=repo, write_tools_enabled=True, verify_command=""
    )
    with Session(runner.engine) as db:
        project = Project(name="p", root=repo, delivery=ProjectDelivery.PUSH)
        db.add(project)
        db.commit()
        db.add(
            Story(
                id="story1",
                title="s",
                status=StoryStatus.EXECUTING,
                model=CODER_MODEL,
                spec="do it",
                project_id=project.id,
                pushed_sha=pushed,
                base_ref=base,
            )
        )
        db.commit()
    return runner, repo, pushed, tip, base


def _next_pickup(runner: StoryRunner, sid: str) -> None:
    assert runner.clear_provider_hold(HOLD) is True
    _set(runner, sid, status=StoryStatus.EXECUTING)
    _run(runner, sid)


def test_limit_after_a_resume_merge_restores_the_pushed_branch(tmp_path, monkeypatch):
    calls = _fake_cli(tmp_path, monkeypatch, "ratelimit")
    runner, root, pushed, tip, base = _push_story(tmp_path)
    before = _git(root, "rev-list", pushed).split()
    _run(runner, "story1")
    assert len(calls) == 1
    assert _story(runner, "story1").status == StoryStatus.QUEUED
    assert _history(root, "story1") == before
    assert _remote_head(root, "story1") == pushed
    assert _story(runner, "story1").base_ref == base

    _next_pickup(runner, "story1")
    assert len(calls) == 2
    assert _story(runner, "story1").status == StoryStatus.QUEUED
    assert _history(root, "story1") == before
    assert _remote_head(root, "story1") == pushed
    notes = [
        json.loads(e.data) for e in _events(runner, "story1") if "pre-round-take-in" in e.data
    ]
    assert notes and notes[-1]["base_ref_to"] == tip


def test_limit_after_a_realign_merge_restores_the_old_head(tmp_path, monkeypatch):
    calls = _fake_cli(tmp_path, monkeypatch, "ratelimit")
    runner, root, pushed, _tip, base = _push_story(tmp_path)
    wt, _base, _new = workspaces.create(root, "story1")
    _git(wt, "reset", "-q", "--hard", base)
    before = _history(root, "story1")
    for expected in (1, 2):  # the next pickup realigns again
        if expected == 1:
            _run(runner, "story1")
        else:
            _next_pickup(runner, "story1")
        assert len(calls) == expected
        assert _story(runner, "story1").status == StoryStatus.QUEUED
        assert _history(root, "story1") == before
        assert _remote_head(root, "story1") == pushed
        assert _story(runner, "story1").base_ref == base
    realigns = [e for e in _events(runner, "story1") if "realigned_from" in e.data]
    assert len(realigns) == 2
    assert pushed not in before


def test_limit_after_a_take_in_merge_leaves_the_remote_branch(tmp_path, monkeypatch):
    calls = _fake_cli(tmp_path, monkeypatch, "ratelimit")
    runner, root, pushed, _tip, base = _push_story(tmp_path)
    # a reused worktree on the pushed head: neither resumed nor realigned
    wt, _base, _new = workspaces.create(root, "story1")
    _git(wt, "reset", "-q", "--hard", pushed)
    before = _history(root, "story1")
    _run(runner, "story1")
    assert len(calls) == 1
    assert _story(runner, "story1").status == StoryStatus.QUEUED
    assert _history(root, "story1") == before
    assert _remote_head(root, "story1") == pushed
    assert _story(runner, "story1").base_ref == base


def _remote_head(root: str, sid: str) -> str:
    return _git(root, "ls-remote", "origin", f"refs/heads/fubala/{sid}").split()[0]


def _events(runner: StoryRunner, sid: str) -> list[StoryEvent]:
    with Session(runner.engine) as db:
        return list(
            db.exec(
                select(StoryEvent).where(StoryEvent.story_id == sid).order_by(StoryEvent.id)
            ).all()
        )


def _break_save(monkeypatch) -> None:
    def fail(*_args):
        raise workspaces.WorkSaveFailed("uncommitted work could not be saved: disk full")

    monkeypatch.setattr(workspaces, "_save_uncommitted", fail)


def test_failed_save_at_the_undo_stays_queued_with_a_note(tmp_path, monkeypatch):
    _fake_cli(tmp_path, monkeypatch, "limit_conflict")
    runner, sid, root, wt = _coder_story(tmp_path)
    _diverge(root, wt)
    _break_save(monkeypatch)
    _run(runner, sid)
    assert _story(runner, sid).status == StoryStatus.QUEUED
    assert runner.provider_holds()
    assert workspaces.merge_in_progress(wt)
    assert any("disk full" in body for body in _bodies(runner, sid))


def test_failed_save_at_the_pickup_parks_the_story(tmp_path, monkeypatch):
    calls = _fake_cli(tmp_path, monkeypatch, "ok")
    runner, sid, root, wt = _coder_story(tmp_path)
    _diverge(root, wt)
    assert workspaces.take_in_main(root, sid)[0] is True
    _break_save(monkeypatch)
    head = _git(wt, "rev-parse", "HEAD")
    merge_head = _git(wt, "rev-parse", "MERGE_HEAD")
    conflicted = (wt / "a.txt").read_text()
    _run(runner, sid)
    story = _story(runner, sid)
    # unmerged work never ends in failed: the story parks
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error == (
        "failed with unmerged work: uncommitted work could not be saved: disk full"
    )
    assert calls == []
    assert _git(wt, "rev-parse", "HEAD") == head
    assert _git(wt, "rev-parse", "MERGE_HEAD") == merge_head
    assert (wt / "a.txt").read_text() == conflicted


def test_failed_save_in_a_land_conflict_round_parks_the_story(tmp_path, monkeypatch):
    runner, sid, root, wt = _coder_story(tmp_path)
    _diverge(root, wt)
    assert workspaces.take_in_main(root, sid)[0] is True
    _set(
        runner,
        sid,
        status=StoryStatus.LANDING,
        land_state=CONFLICT_ROUND_PREFIX,
        approved_sha=_git(wt, "rev-parse", "HEAD"),
    )
    _break_save(monkeypatch)
    asyncio.run(runner._run_conflict_round(sid))
    story = _story(runner, sid)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "uncommitted work could not be saved" in story.error
    assert workspaces.merge_in_progress(wt)
