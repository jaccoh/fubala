"""Turn cap in the first headless coder round: verify the branch once, go to
ai_review on green, fail with today's error otherwise."""

from __future__ import annotations

import asyncio
import json
import os

from conftest import MINIMAL_SPEC, FakeGateway
from fastapi.testclient import TestClient
from headless_helpers import (
    NoOpRetryGW,
    RecoveringRetryGW,
    TakeInGW,
    _takein_story_to_review_gate,
    _takein_wait_status,
    cli_calls,
    install_fake_claude,
    use_script_fake,
)
from sqlmodel import Session, select
from test_execution import init_repo
from test_restart_recovery import make_worktree, second_runner, seed_stage
from test_slots import add_story, coder_settings, drain, make_runner

from app import workspaces
from app.main import create_app
from app.models import Story, StoryEvent, StoryExecution, StoryNote, StoryStatus
from app.runner import TURN_CAP_NOTE, _TurnCapHit

CAP = 7
REASON = f"headless hit the --max-turns cap ({CAP})"


def _events(client, sid) -> list[dict]:
    return client.get(f"/api/v1/stories/{sid}").json()["events"]


def _notes(client, sid) -> list[dict]:
    return [json.loads(e["data"]) for e in _events(client, sid) if e["kind"] == "note"]


def _turn_cap_story_notes(engine, sid) -> list[StoryNote]:
    with Session(engine) as db:
        return list(
            db.exec(
                select(StoryNote).where(
                    StoryNote.story_id == sid, StoryNote.body == TURN_CAP_NOTE
                )
            ).all()
        )


def _run_story(client, repo, title, verify_command) -> dict:
    """Spec -> approve -> the coder stage; returns the story at rest."""
    client.patch("/api/v1/settings", json={
        "story_poll_interval": 0.05,
        "project_root": repo,
        "write_tools_enabled": True,
        "verify_command": verify_command,
        "default_model": "echo/dev",
        "tools_max_calls": CAP,
    })
    sid = client.post(
        "/api/v1/stories", json={"title": title, "execution": "headless"}
    ).json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    cur = _takein_wait_status(client, sid, ("human_review", "failed"))
    assert cur["status"] == "human_review", cur.get("error")
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    return _takein_wait_status(client, sid, ("human_review", "failed", "done"))


def test_turn_cap_hit_is_a_workspace_error():
    assert issubclass(_TurnCapHit, workspaces.WorkspaceError)


def test_turn_cap_green_verify_goes_to_ai_review(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "tc-green.db"))
    gw = TakeInGW(extra_env={"FAKE_CLAUDE_TURN_CAP_ON": "code"})
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        final = _run_story(client, repo, "capped green", "test -f feature.py")
        sid = final["id"]
        assert cli_calls(log, "code")[0]["max_turns"] == CAP
        statuses = [
            json.loads(e["data"]) for e in _events(client, sid) if e["kind"] == "status"
        ]
        assert {"from": "executing", "to": "ai_review"} in [
            {"from": s.get("from"), "to": s.get("to")} for s in statuses
        ]
        assert final["status"] == "human_review", final.get("error")
        assert final["verify_result"]["passed"] is True
        assert final["verify_result"]["attempts"] == 1
        assert not cli_calls(log, "fix")
        assert [n for n in _notes(client, sid) if n.get("kind") == "coder_turn_cap"] == [
            {"kind": "coder_turn_cap", "reason": REASON, "feedback": False}
        ]
        engine = client.app.state.engine
        assert len(_turn_cap_story_notes(engine, sid)) == 1
        reviews = [p for p in gw.prompts if p.startswith("=== CODE REVIEW REQUEST")]
        assert reviews and all("## Turn cap" in p for p in reviews)


def test_turn_cap_red_verify_fails_with_todays_error(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "tc-red.db"))
    gw = TakeInGW()
    bindir = install_fake_claude(tmp_path, "turns_edit")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    with TestClient(create_app(gateway=gw)) as client:
        final = _run_story(client, repo, "capped red", "false")
        assert final["status"] == "human_review"  # holds work: never failed
        assert final["error"] == f"failed with unmerged work: {REASON}"
        assert final["verify_result"]["passed"] is False
        assert not _turn_cap_story_notes(client.app.state.engine, final["id"])
        assert not [p for p in gw.prompts if p.startswith("=== CODE REVIEW REQUEST")]


def test_turn_cap_empty_diff_fails_with_todays_error(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "tc-empty.db"))
    gw = TakeInGW()
    bindir = install_fake_claude(tmp_path, "turns")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    with TestClient(create_app(gateway=gw)) as client:
        final = _run_story(client, repo, "capped empty", "true")
        assert final["status"] == "failed"
        assert final["error"] == REASON
        assert final["verify_result"] is None


def _reject_and_wait(client, sid) -> tuple[dict, list[dict]]:
    pre_events = len(_events(client, sid))
    client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "needs more"})
    final = _takein_wait_status(client, sid, ("human_review", "failed", "done"))
    return final, _events(client, sid)[pre_events:]


def test_turn_cap_in_reject_retry_round_fails_as_today(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "tc-retry.db"))
    gw = NoOpRetryGW()
    gw.extra_env = {"FAKE_CLAUDE_TURN_CAP_ON": "reject_retry"}
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={"tools_max_calls": CAP})
        sid = _takein_story_to_review_gate(client, repo, "capped retry", "true")
        final, events = _reject_and_wait(client, sid)
        assert cli_calls(log, "reject_retry")
        assert final["status"] == "human_review"  # holds work: never failed
        assert final["error"] == f"failed with unmerged work: {REASON}"
        assert not any(e["kind"] == "verify" for e in events)
        assert not any(
            json.loads(e["data"]).get("kind") == "coder_turn_cap"
            for e in events
            if e["kind"] == "note"
        )
        assert not _turn_cap_story_notes(client.app.state.engine, sid)


def test_turn_cap_in_first_round_after_reject_fails_as_today(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "tc-postreject.db"))
    gw = RecoveringRetryGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={"tools_max_calls": CAP})
        sid = _takein_story_to_review_gate(client, repo, "capped rerun", "true")
        assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "human_review"
        # from now on every code round stops on the cap
        gw.extra_env = {"FAKE_CLAUDE_TURN_CAP_ON": "code"}
        use_script_fake(tmp_path, monkeypatch, gw)
        final, events = _reject_and_wait(client, sid)
        assert len(cli_calls(log, "code")) == 2
        assert final["status"] == "human_review"  # holds work: never failed
        assert final["error"] == f"failed with unmerged work: {REASON}"
        assert not any(
            json.loads(e["data"]).get("kind") == "coder_turn_cap"
            for e in events
            if e["kind"] == "note"
        )


LEAKED_KEY = "sk-ant-" + "x" * 24


def _resume_capped(tmp_path, monkeypatch, *, passed: bool, seeded_note: bool):
    """Resume an executing story whose interrupted run recorded the turn cap
    (and, with `seeded_note`, already wrote the turn-cap StoryNote). Returns
    (status, error, CLI code rounds, turn-cap StoryNotes, verify runs)."""
    from app import runner as runner_mod

    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "0")
    log = use_script_fake(tmp_path, monkeypatch, TakeInGW())
    verifies: list[int] = []

    async def scenario():
        base = make_runner(
            tmp_path,
            FakeGateway(),
            story_poll_interval=60,
            **coder_settings(tmp_path, verify_command="true"),
        )
        sid = add_story(
            base,
            "capped",
            StoryStatus.EXECUTING,
            spec=MINIMAL_SPEC,
            execution=StoryExecution.HEADLESS,
        )
        make_worktree(base, sid, commit=True)
        seed_stage(base, sid, 0, 0)
        with Session(base.engine) as db:
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="note",
                    data=json.dumps(
                        {"kind": "coder_turn_cap", "reason": REASON, "feedback": False}
                    ),
                )
            )
            if seeded_note:
                db.add(StoryNote(story_id=sid, body=TURN_CAP_NOTE, author="fubala"))
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="status",
                    data=json.dumps({"from": "executing", "to": "executing"}),
                )
            )
            db.commit()
        runner = second_runner(base, FakeGateway())

        def fake_verify(*a, **k):
            verifies.append(1)
            return (0, f"ok {LEAKED_KEY}") if passed else (1, "boom")

        async def no_review(story_id: str) -> None:
            return None

        monkeypatch.setattr(runner_mod, "_run_verify_command", fake_verify)
        monkeypatch.setattr(runner, "_run_code_review", no_review)
        await runner.start()
        try:
            assert sid in runner._resumed
            await runner._tick(1)
            await drain(runner)
            with Session(runner.engine) as db:
                story = db.get(Story, sid)
                status, error = story.status, story.error
                stored_verify = story.verify_result or ""
            assert LEAKED_KEY not in stored_verify
            return status, error, runner, sid
        finally:
            await runner.stop()

    status, error, runner, sid = asyncio.run(scenario())
    return (
        status,
        error,
        len(cli_calls(log, "code")),
        _turn_cap_story_notes(runner.engine, sid),
        len(verifies),
    )


def test_resume_after_turn_cap_green_goes_to_ai_review(tmp_path, monkeypatch):
    status, error, code_rounds, notes, verifies = _resume_capped(
        tmp_path, monkeypatch, passed=True, seeded_note=False
    )
    assert code_rounds == 0
    assert verifies == 1
    assert status == StoryStatus.AI_REVIEW, error
    assert len(notes) == 1


def test_resume_after_turn_cap_red_fails(tmp_path, monkeypatch):
    status, error, code_rounds, notes, verifies = _resume_capped(
        tmp_path, monkeypatch, passed=False, seeded_note=False
    )
    assert code_rounds == 0
    assert verifies == 1
    assert status == StoryStatus.HUMAN_REVIEW
    assert error == f"failed with unmerged work: {REASON}"
    assert not notes


def test_resume_after_turn_cap_note_keeps_one_story_note(tmp_path, monkeypatch):
    status, error, code_rounds, notes, _ = _resume_capped(
        tmp_path, monkeypatch, passed=True, seeded_note=True
    )
    assert code_rounds == 0
    assert status == StoryStatus.AI_REVIEW, error
    assert len(notes) == 1
