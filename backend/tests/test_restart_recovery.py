"""Boot recovery: start() leaves one `resumed_after_restart` note per
server-run orphan per boot and changes nothing else; `_tick` resumes."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

from conftest import MINIMAL_SPEC, FakeGateway
from headless_helpers import TakeInGW, cli_calls, cli_prompts, use_script_fake
from sqlmodel import Session, select
from test_claude_code import NO_PROMPT_TEXT, install_impatient_claude, stall_after_spawn
from test_execution import phase_of
from test_slots import add_story, coder_settings, drain, make_runner

from app import workspaces
from app.models import Provider, Story, StoryEvent, StoryExecution, StoryNote, StoryStatus
from app.providers import claude_code as cc
from app.providers.gateway import LiteLLMGateway
from app.runner import StoryRunner
from app.settings_store import load_settings, save_settings

CODE_REQUEST = "=== CODE REQUEST ==="
CODE_REVIEW = "=== CODE REVIEW REQUEST ==="
FIX_REQUEST = "=== FIX REQUEST ==="


def assert_no_gateway_coder(gateway) -> None:
    """The coder rounds ran on the fake CLI: no gateway call carried one."""
    for call in gateway.calls:
        text = str(call["messages"][-1]["content"])
        assert CODE_REQUEST not in text and FIX_REQUEST not in text


def make(tmp_path, gateway):
    # a long poll interval keeps the started loop from ticking on its own
    return make_runner(tmp_path, gateway, story_poll_interval=60, **coder_settings(tmp_path))


def second_runner(first: StoryRunner, gateway) -> StoryRunner:
    return StoryRunner(first.engine, gateway, registry=first.registry)


def resumed_events(runner, story_id: str) -> list[dict]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == story_id, StoryEvent.kind == "note")
        ).all()
    found = [json.loads(r.data) for r in rows]
    return [d for d in found if d.get("kind") == "resumed_after_restart"]


def resumed_notes(runner, story_id: str) -> list[StoryNote]:
    with Session(runner.engine) as db:
        return list(
            db.exec(
                select(StoryNote).where(
                    StoryNote.story_id == story_id,
                    StoryNote.body.like("resumed after restart%"),
                )
            ).all()
        )


def make_worktree(runner, story_id: str, *, commit: bool) -> Path:
    """A real worktree for the story; base_ref pinned on the row. With
    `commit`, one real change sits on top of base_ref (so code review sees a
    diff)."""
    root = load_settings(runner.engine)["project_root"]
    path, base, _ = workspaces.create(str(root), story_id)
    if commit:
        (path / "new.txt").write_text("change\n")
        subprocess.run(["git", "add", "-A"], cwd=path, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"],
            cwd=path,
            check=True,
        )
    with Session(runner.engine) as db:
        story = db.get(Story, story_id)
        story.base_ref = base
        db.add(story)
        db.commit()
    return path


def snapshot(runner, story_id: str) -> tuple:
    with Session(runner.engine) as db:
        s = db.get(Story, story_id)
        return (s.status, s.base_ref, s.updated_at)


def test_executing_orphan_gets_one_note_and_is_picked_up(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    use_script_fake(tmp_path, monkeypatch, TakeInGW())

    async def scenario():
        old = make(tmp_path, FakeGateway())
        sid = add_story(
            old,
            "orphan",
            StoryStatus.EXECUTING,
            spec=MINIMAL_SPEC,
            execution=StoryExecution.HEADLESS,
        )
        path = make_worktree(old, sid, commit=False)
        before = snapshot(old, sid)

        gateway = FakeGateway()
        runner = second_runner(old, gateway)
        await runner.start()
        try:
            events = resumed_events(runner, sid)
            assert len(events) == 1
            assert events[0]["stage"] == StoryStatus.EXECUTING
            assert events[0]["boot_id"] == runner._boot_id
            assert events[0]["graceful"] is True
            notes = resumed_notes(runner, sid)
            assert len(notes) == 1
            assert notes[0].author == "fubala"
            assert notes[0].body == "resumed after restart (executing)"
            assert snapshot(runner, sid) == before
            assert path.exists()
            assert sid in runner._resumed
            await runner._tick(1)
            assert sid in runner._running and sid in runner._tasks
            assert snapshot(runner, sid)[0] == StoryStatus.EXECUTING
            assert_no_gateway_coder(gateway)
        finally:
            await runner.stop()

    asyncio.run(scenario())


def test_two_boots_two_notes_never_two_per_boot(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")

    async def scenario():
        base = make(tmp_path, FakeGateway())
        sid = add_story(base, "orphan", StoryStatus.IN_PROGRESS)
        first = second_runner(base, FakeGateway())
        await first.start()
        await first.stop()
        second = second_runner(base, FakeGateway())
        await second.start()
        await second.stop()
        events = resumed_events(base, sid)
        assert len(events) == 2
        assert events[0]["boot_id"] != events[1]["boot_id"]
        assert {e["boot_id"] for e in events} == {first._boot_id, second._boot_id}
        for r in (first, second):
            r._mark_resumed_orphans()
        assert len(resumed_events(base, sid)) == 2
        assert len(resumed_notes(base, sid)) == 2

    asyncio.run(scenario())


def test_external_story_gets_nothing_and_is_not_picked_up(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")

    async def scenario():
        base = make(tmp_path, FakeGateway())
        sid = add_story(base, "ext", StoryStatus.IN_PROGRESS, execution=StoryExecution.EXTERNAL)
        runner = second_runner(base, FakeGateway())
        await runner.start()
        try:
            await runner._tick(1)
            assert resumed_events(runner, sid) == []
            assert resumed_notes(runner, sid) == []
            assert sid not in runner._running
            assert sid not in runner._resumed
        finally:
            await runner.stop()

    asyncio.run(scenario())


def test_ai_review_orphan_resumes_at_code_review_without_the_coder(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")

    async def scenario():
        base = make(tmp_path, FakeGateway())
        sid = add_story(base, "review", StoryStatus.AI_REVIEW, spec=MINIMAL_SPEC)
        make_worktree(base, sid, commit=True)
        gateway = FakeGateway(["looks right\n\nVERDICT: APPROVED"])
        runner = second_runner(base, gateway)
        await runner.start()
        try:
            assert len(resumed_events(runner, sid)) == 1
            await runner._tick(1)
            await drain(runner)
            phases = [phase_of(c["messages"]) for c in gateway.calls]
            assert CODE_REVIEW in phases
            assert CODE_REQUEST not in phases
        finally:
            await runner.stop()

    asyncio.run(scenario())


# drain() runs the story on through ai_review, so it may already sit in human_review
AFTER_CODE = (StoryStatus.AI_REVIEW, StoryStatus.HUMAN_REVIEW)


def seed_stage(runner, sid: str, verifies: int, pickups: int, *, fresh: bool = True) -> None:
    """queued->executing, `verifies` failed verify events, then pickups."""
    with Session(runner.engine) as db:
        db.add(
            StoryEvent(
                story_id=sid,
                kind="status",
                data=json.dumps({"from": "queued", "to": "executing"}),
            )
        )
        for n in range(1, verifies + 1):
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="verify",
                    data=json.dumps({"attempt": n, "passed": False, "exit_code": 1}),
                )
            )
        for _ in range(pickups):
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="status",
                    data=json.dumps({"from": "executing", "to": "executing"}),
                )
            )
        db.commit()


def verify_attempts(runner, sid: str) -> list[int]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent)
            .where(StoryEvent.story_id == sid, StoryEvent.kind == "verify")
            .order_by(StoryEvent.id)
        ).all()
    return [json.loads(r.data)["attempt"] for r in rows]


def resume_verify(tmp_path, monkeypatch, *, verifies: int, pickups: int, stored=None):
    """Seed an executing story mid-stage and resume it with an always-failing
    verify; returns (story row, attempts already seeded, all attempts)."""
    from app import runner as runner_mod

    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (1, "boom"))
    use_script_fake(tmp_path, monkeypatch, TakeInGW())
    gateway = FakeGateway()

    async def scenario():
        base = make_runner(
            tmp_path,
            FakeGateway(),
            story_poll_interval=60,
            **coder_settings(tmp_path, verify_command="false", verify_fix_rounds=2),
        )
        sid = add_story(
            base,
            "verify",
            StoryStatus.EXECUTING,
            spec=MINIMAL_SPEC,
            execution=StoryExecution.HEADLESS,
            verify_result=json.dumps(stored) if stored else None,
        )
        make_worktree(base, sid, commit=True)
        seed_stage(base, sid, verifies, pickups)
        runner = second_runner(base, gateway)
        await runner.start()
        try:
            assert sid in runner._resumed
            await runner._tick(1)
            await drain(runner)
            with Session(runner.engine) as db:
                story = db.get(Story, sid)
                return story.status, json.loads(story.verify_result), verify_attempts(runner, sid)
        finally:
            await runner.stop()

    out = asyncio.run(scenario())
    assert_no_gateway_coder(gateway)
    return out


def test_resume_continues_verify_count(tmp_path, monkeypatch):
    status, result, attempts = resume_verify(tmp_path, monkeypatch, verifies=1, pickups=1)
    assert len(attempts) <= 3
    assert attempts[-1] == 3
    assert status in AFTER_CODE
    assert result["passed"] is False and result["attempts"] == 3


def test_two_restarts_do_not_raise_the_verify_limit(tmp_path, monkeypatch):
    status, result, attempts = resume_verify(tmp_path, monkeypatch, verifies=2, pickups=2)
    assert attempts == [1, 2, 3]

    stored = {"passed": False, "command": "false", "attempts": 3, "exit_code": 1}
    (tmp_path / "b").mkdir()
    status, result, attempts = resume_verify(
        tmp_path / "b", monkeypatch, verifies=3, pickups=2, stored=stored
    )
    assert attempts == [1, 2, 3]
    assert status in AFTER_CODE
    assert result == stored


def test_fresh_stage_entry_starts_verify_count_at_zero(tmp_path, monkeypatch):
    from app import runner as runner_mod

    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (1, "boom"))
    log = use_script_fake(tmp_path, monkeypatch, TakeInGW())
    gateway = FakeGateway()

    async def scenario():
        base = make_runner(
            tmp_path,
            FakeGateway(),
            story_poll_interval=60,
            **coder_settings(tmp_path, verify_command="false", verify_fix_rounds=2),
        )
        sid = add_story(
            base,
            "fresh",
            StoryStatus.EXECUTING,
            spec=MINIMAL_SPEC,
            execution=StoryExecution.HEADLESS,
        )
        make_worktree(base, sid, commit=True)
        with Session(base.engine) as db:
            for n in (1, 2):
                db.add(
                    StoryEvent(
                        story_id=sid,
                        kind="verify",
                        data=json.dumps({"attempt": n, "passed": False}),
                    )
                )
            db.commit()
        # a fresh queued->executing entry after the old verify events
        seed_stage(base, sid, 0, 0)
        runner = second_runner(base, gateway)
        await runner.start()
        try:
            assert sid in runner._resumed
            await runner._tick(1)
            await drain(runner)
            return verify_attempts(runner, sid)
        finally:
            await runner.stop()

    assert asyncio.run(scenario())[2:] == [1, 2, 3]
    assert cli_calls(log, "code")
    assert_no_gateway_coder(gateway)


def git(path: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=path,
        check=check,
        capture_output=True,
        text=True,
    ).stdout.strip()


def seed_round_done(runner, sid: str, head: str) -> None:
    """queued->executing, optionally a coder_round_done note, then a pickup."""
    seed_stage(runner, sid, 0, 0)
    with Session(runner.engine) as db:
        if head:
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="note",
                    data=json.dumps({"kind": "coder_round_done", "head": head}),
                )
            )
        db.add(
            StoryEvent(
                story_id=sid,
                kind="status",
                data=json.dumps({"from": "executing", "to": "executing"}),
            )
        )
        db.commit()


def resume_round(tmp_path, monkeypatch, *, note: bool, conflict: bool = False):
    """Resume an executing story whose worktree holds a committed change.
    Returns (seeded head, head and CLI code rounds at verify time, CLI code
    rounds overall, merge_in_progress after the run, runner, story id)."""
    from app import runner as runner_mod

    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    seen: dict = {}
    log = use_script_fake(tmp_path, monkeypatch, TakeInGW())

    async def scenario():
        base = make_runner(
            tmp_path,
            FakeGateway(),
            story_poll_interval=60,
            **coder_settings(tmp_path, verify_command="true"),
        )
        sid = add_story(
            base,
            "round",
            StoryStatus.EXECUTING,
            spec=MINIMAL_SPEC,
            execution=StoryExecution.HEADLESS,
        )
        path = make_worktree(base, sid, commit=True)
        head = workspaces.worktree_head(path)
        if conflict:
            with Session(base.engine) as db:
                base_ref = db.get(Story, sid).base_ref
            git(path, "checkout", "-q", "--detach", base_ref)
            (path / "new.txt").write_text("other\n")
            git(path, "add", "-A")
            git(path, "commit", "-qm", "other")
            git(path, "branch", "other")
            git(path, "checkout", "-q", "--detach", head)
            git(path, "merge", "other", check=False)
            assert workspaces.merge_in_progress(path)
        seed_round_done(base, sid, head if note else "")
        gateway = FakeGateway()
        runner = second_runner(base, gateway)

        def fake_verify(*a, **k):
            seen["head"] = workspaces.worktree_head(path)
            seen["cli"] = len(cli_calls(log, "code"))
            return 0, "ok"

        monkeypatch.setattr(runner_mod, "_run_verify_command", fake_verify)
        await runner.start()
        try:
            assert sid in runner._resumed
            await runner._tick(1)
            await drain(runner)
            assert_no_gateway_coder(gateway)
            code_rounds = len(cli_calls(log, "code"))
            return head, code_rounds, workspaces.merge_in_progress(path), runner, sid
        finally:
            await runner.stop()

    head, code_rounds, merging, runner, sid = asyncio.run(scenario())
    return head, seen, code_rounds, merging, runner, sid


def test_resume_after_finished_first_round_skips_the_coder(tmp_path, monkeypatch):
    head, seen, code_rounds, _, _, _ = resume_round(tmp_path, monkeypatch, note=True)
    assert seen["head"] == head
    assert seen["cli"] == 0 and code_rounds == 0


def test_resume_without_round_note_reruns_the_round(tmp_path, monkeypatch):
    _, _, code_rounds, _, _, _ = resume_round(tmp_path, monkeypatch, note=False)
    assert code_rounds >= 1


def test_resume_with_merge_in_progress_aborts_and_reruns(tmp_path, monkeypatch):
    _, _, code_rounds, merging, _, _ = resume_round(
        tmp_path, monkeypatch, note=True, conflict=True
    )
    assert not merging
    assert code_rounds >= 1


def test_finished_first_round_records_head(tmp_path, monkeypatch):
    head, seen, _, _, runner, sid = resume_round(tmp_path, monkeypatch, note=False)
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == "note")
        ).all()
    done = [json.loads(r.data) for r in rows if '"coder_round_done"' in r.data]
    assert len(done) == 1
    # the CLI round commits a change: the note records the head after it
    assert done[0]["head"] == seen["head"] != head


def coder_prompt(tmp_path, monkeypatch, *, resumed: bool) -> str:
    """The CLI coder prompt of an executing story whose worktree holds an
    uncommitted change; `resumed` goes through start(), else the story is
    picked up by a runner that never booted."""
    from app import runner as runner_mod

    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (0, "ok"))
    log = use_script_fake(tmp_path, monkeypatch, TakeInGW())

    async def scenario():
        base = make_runner(
            tmp_path,
            FakeGateway(),
            story_poll_interval=60,
            **coder_settings(tmp_path, verify_command="true"),
        )
        sid = add_story(
            base,
            "round",
            StoryStatus.EXECUTING,
            spec=MINIMAL_SPEC,
            execution=StoryExecution.HEADLESS,
        )
        path = make_worktree(base, sid, commit=False)
        (path / "changed.txt").write_text("work in progress\n")
        git(path, "add", "changed.txt")
        seed_round_done(base, sid, "")
        gateway = FakeGateway()
        runner = second_runner(base, gateway)
        if resumed:
            await runner.start()
        try:
            assert (sid in runner._resumed) == resumed
            await runner._tick(1)
            await drain(runner)
        finally:
            await runner.stop()
        assert_no_gateway_coder(gateway)
        return cli_prompts(log, "code")[0]

    return asyncio.run(scenario())


def test_resumed_coder_prompt_has_section_and_diff_stat(tmp_path, monkeypatch):
    prompt = coder_prompt(tmp_path, monkeypatch, resumed=True)
    assert "## Resumed after restart" in prompt
    assert "changed.txt" in prompt.split("## Resumed after restart")[1]


def test_fresh_coder_prompt_is_unchanged(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    fresh = coder_prompt(tmp_path / "a", monkeypatch, resumed=False)
    resumed = coder_prompt(tmp_path / "b", monkeypatch, resumed=True)
    assert "## Resumed after restart" not in fresh
    # the headless prompt appends its tool-neutral "## Rules" after the section
    start = resumed.index("\n\n## Resumed after restart")
    section = resumed[start : resumed.index("\n\n## Rules", start)]
    assert resumed.replace(section, "", 1).strip() == fresh.strip()


def test_headless_resume_section_transcript_tail(tmp_path, monkeypatch):
    from app import runner as runner_mod

    monkeypatch.setattr(runner_mod, "data_dir_for_artifacts", lambda: tmp_path)
    runner = make(tmp_path, FakeGateway())
    sid = add_story(runner, "hl", StoryStatus.EXECUTING)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=worktree, check=True)
    section = asyncio.run(runner._resumed_code_section(sid, worktree, True))
    assert "no transcript kept" in section
    folder = tmp_path / "headless" / sid
    folder.mkdir(parents=True)
    (folder / "20260101T000000-1.jsonl").write_text("old\n")
    (folder / "20260102T000000-1.jsonl").write_text("x" * 5000 + "TAIL-MARK\n")
    section = asyncio.run(runner._resumed_code_section(sid, worktree, True))
    assert "TAIL-MARK" in section and "old" not in section
    assert "no transcript kept" not in section


def _set_status(runner, sid: str, status: StoryStatus) -> None:
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        story.status = status
        db.add(story)
        db.commit()


def _status_events(runner, sid: str) -> list[dict]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent)
            .where(StoryEvent.story_id == sid, StoryEvent.kind == "status")
            .order_by(StoryEvent.id)
        ).all()
    return [json.loads(r.data) for r in rows]


def _requeue_twice_then_restart(tmp_path, classification: str, **settings):
    base = make(tmp_path, FakeGateway())
    if settings:
        save_settings(base.engine, settings)
    sid = add_story(base, "retry", StoryStatus.IN_PROGRESS)
    for _ in range(2):
        _set_status(base, sid, StoryStatus.IN_PROGRESS)
        base._requeue_for_rate_limit(sid, "boom", classification=classification)
    return base, sid, second_runner(base, FakeGateway())


def test_provider_backoff_and_attempt_survive_restart(tmp_path):
    async def scenario():
        base, sid, runner = _requeue_twice_then_restart(tmp_path, "server_error")
        last = _status_events(base, sid)[-1]
        assert last["provider_requeue"] is True and last["attempt"] == 2
        assert datetime.fromisoformat(last["retry_at"]).tzinfo is not None
        await runner._tick(1)
        assert sid not in runner._running
        assert snapshot(runner, sid)[0] == StoryStatus.QUEUED
        with Session(runner.engine) as db:
            ev = db.exec(
                select(StoryEvent)
                .where(StoryEvent.story_id == sid, StoryEvent.kind == "status")
                .order_by(StoryEvent.id.desc())
            ).first()
            data = json.loads(ev.data)
            data["retry_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
            ev.data = json.dumps(data)
            db.add(ev)
            db.commit()
        await runner._tick(1)
        assert sid in runner._running
        await runner.stop()
        _set_status(runner, sid, StoryStatus.IN_PROGRESS)
        third = second_runner(base, FakeGateway())
        third._requeue_for_rate_limit(sid, "boom", classification="server_error")
        assert _status_events(base, sid)[-1]["attempt"] == 3

    asyncio.run(scenario())


def test_server_error_cap_binds_across_restart(tmp_path):
    base, sid, runner = _requeue_twice_then_restart(
        tmp_path, "server_error", max_provider_retries=2
    )
    _set_status(runner, sid, StoryStatus.IN_PROGRESS)
    runner._requeue_for_rate_limit(sid, "boom", classification="server_error")
    assert snapshot(runner, sid)[0] == StoryStatus.FAILED


def test_rate_limit_requeue_stays_unbounded_across_restart(tmp_path):
    base, sid, runner = _requeue_twice_then_restart(
        tmp_path, "rate_limit", max_provider_retries=2
    )
    _set_status(runner, sid, StoryStatus.IN_PROGRESS)
    runner._requeue_for_rate_limit(sid, "429", classification="rate_limit")
    assert snapshot(runner, sid)[0] == StoryStatus.QUEUED
    assert _status_events(base, sid)[-1]["attempt"] == 3


# ---- same-status transitions: no event, no loop ---------------------------


def _executing_rows(runner, sid: str) -> list[StoryEvent]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == "status")
        ).all()
    return [r for r in rows if json.loads(r.data).get("from") == json.loads(r.data).get("to")]


def test_resumed_headless_story_with_no_live_run_fails_once(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    use_script_fake(tmp_path, monkeypatch, TakeInGW())

    async def scenario():
        old = make(tmp_path, FakeGateway())
        sid = add_story(
            old,
            "no live run",
            StoryStatus.EXECUTING,
            spec="",
            execution=StoryExecution.HEADLESS,
        )
        runner = second_runner(old, FakeGateway())
        await runner.start()
        try:
            assert len(resumed_events(runner, sid)) == 1
            for n in range(1, 6):
                await runner._tick(n)
                await drain(runner)
            with Session(runner.engine) as db:
                story = db.get(Story, sid)
                assert story.status == StoryStatus.FAILED
                assert story.error == "no spec: run respec_story"
            assert _executing_rows(runner, sid) == []
            moves = [
                (e["from"], e["to"])
                for e in _status_events(runner, sid)
                if e["from"] == StoryStatus.EXECUTING
            ]
            assert moves == [(StoryStatus.EXECUTING, StoryStatus.FAILED)]
        finally:
            await runner.stop()

    asyncio.run(scenario())


def test_same_status_event_is_dropped_unless_it_carries_a_payload(tmp_path):
    from app.runner import record_event

    runner = make(tmp_path, FakeGateway())
    sid = add_story(runner, "noop", StoryStatus.EXECUTING)
    with Session(runner.engine) as db:
        record_event(db, sid, "status", {"from": "executing", "to": "executing"})
        record_event(
            db,
            sid,
            "status",
            {"from": "executing", "to": "executing", "actor_role": "coordinator"},
        )
        db.commit()
    assert _status_events(runner, sid) == []
    with Session(runner.engine) as db:
        record_event(
            db, sid, "status", {"from": "queued", "to": "queued", "retry_at": "2026-01-01"}
        )
        record_event(db, sid, "status", {"from": "queued", "to": "executing"})
        db.commit()
    assert len(_status_events(runner, sid)) == 2


def test_cleanup_noop_status_events_is_idempotent(tmp_path):
    from app.main import _cleanup_noop_status_events

    runner = make(tmp_path, FakeGateway())
    sid = add_story(runner, "loop", StoryStatus.EXECUTING)
    other = add_story(runner, "clean", StoryStatus.EXECUTING)
    keep = [
        {"from": "queued", "to": "executing"},
        {"from": "executing", "to": "executing", "retry_at": "2026-01-01"},
    ]
    with Session(runner.engine) as db:
        for _ in range(3):
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="status",
                    data=json.dumps({"from": "executing", "to": "executing"}),
                )
            )
        db.add(
            StoryEvent(
                story_id=sid,
                kind="status",
                data=json.dumps(
                    {"from": "executing", "to": "executing", "actor_role": "coordinator"}
                ),
            )
        )
        for data in keep:
            db.add(StoryEvent(story_id=sid, kind="status", data=json.dumps(data)))
        db.commit()

    def cleanup_notes(story_id: str) -> list[dict]:
        with Session(runner.engine) as db:
            rows = db.exec(
                select(StoryEvent).where(
                    StoryEvent.story_id == story_id, StoryEvent.kind == "note"
                )
            ).all()
        return [d for d in (json.loads(r.data) for r in rows) if "cleanup" in d]

    _cleanup_noop_status_events(runner.engine)
    assert _status_events(runner, sid) == keep
    assert cleanup_notes(sid) == [{"cleanup": "noop_status_events", "deleted": 4}]
    assert cleanup_notes(other) == []
    _cleanup_noop_status_events(runner.engine)
    assert _status_events(runner, sid) == keep
    assert len(cleanup_notes(sid)) == 1


# ---- a CLI that started without its prompt ----------------------------------

CLI_MODEL = "claude-max/claude-sonnet-5-5"


def cli_review_stories(tmp_path, count: int, **settings) -> tuple[StoryRunner, list[str]]:
    """`count` ai_review orphans (spec set, no base_ref) whose review runs on
    the Claude Code CLI, and the second runner with the real gateway."""
    base = make(tmp_path, FakeGateway())
    save_settings(base.engine, {"review_model": CLI_MODEL, **settings})
    with Session(base.engine) as db:
        provider = db.get(Provider, "claude-max")
        provider.api_key = "sk-ant-oat01-test-token"
        db.add(provider)
        db.commit()
    ids = [
        add_story(base, f"review {i}", StoryStatus.AI_REVIEW, spec=MINIMAL_SPEC)
        for i in range(count)
    ]
    return second_runner(base, LiteLLMGateway(base.registry)), ids


def story_events(runner, sid: str) -> list[dict]:
    with Session(runner.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
    return [json.loads(r.data) for r in rows]


def run_reviews(runner) -> None:
    async def scenario():
        await runner.start()
        try:
            await runner._tick(8)
            await drain(runner)
        finally:
            await runner.stop()

    asyncio.run(scenario())


def fail_every_spawn(monkeypatch, stderr: str) -> None:
    async def fake_spawn(argv, *, env, cwd, stdin, timeout):
        return 1, b"", stderr.encode()

    monkeypatch.setattr(cc, "_spawn", fake_spawn)


def test_missing_prompt_requeues_until_the_retry_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    fail_every_spawn(monkeypatch, NO_PROMPT_TEXT)
    runner, [sid] = cli_review_stories(tmp_path, 1, max_provider_retries=1)

    run_reviews(runner)
    assert snapshot(runner, sid)[0] == StoryStatus.QUEUED
    assert [e["attempt"] for e in story_events(runner, sid) if e.get("provider_requeue")] == [1]

    _set_status(runner, sid, StoryStatus.AI_REVIEW)
    asyncio.run(runner._run_story(sid))
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        assert story.status == StoryStatus.FAILED
        assert "started without its prompt" in story.error


def test_another_cli_error_fails_at_once(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    fail_every_spawn(monkeypatch, "Error: something else broke")
    runner, [sid] = cli_review_stories(tmp_path, 1)

    run_reviews(runner)
    assert snapshot(runner, sid)[0] == StoryStatus.FAILED
    assert not [e for e in story_events(runner, sid) if e.get("provider_requeue")]


def test_eight_resumed_reviews_survive_a_loop_stall(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    install_impatient_claude(tmp_path, monkeypatch)
    stall_after_spawn(monkeypatch, nth=8)
    runner, ids = cli_review_stories(tmp_path, 8, model_slots=8)

    run_reviews(runner)
    for sid in ids:
        events = story_events(runner, sid)
        assert not [e for e in events if e.get("provider_requeue")]
        assert not [e for e in events if e.get("to") == StoryStatus.FAILED]
        assert snapshot(runner, sid)[0] == StoryStatus.HUMAN_REVIEW
