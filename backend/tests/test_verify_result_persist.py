"""Every finished verify lands on the story's verify_result at once: the stage
verify (also in a worker pod, also when _finish is skipped), the headless
in-round suite, and the coder's run_verify tool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC
from sqlmodel import Session
from test_slots import (
    SlotGateway,
    add_story,
    coder_settings,
    drain,
    launch_coders,
    make_runner,
)

from app import headless as headless_exec
from app import runner as runner_mod
from app.models import Story, StoryStatus

pytestmark = pytest.mark.timeout(60)


def verify_result_of(runner, story_id: str) -> dict | None:
    with Session(runner.engine) as db:
        raw = db.get(Story, story_id).verify_result
    return json.loads(raw) if raw else None


class FakePodExecutor:
    """Stands in for a worker-pod executor: _run_verify_command ships the
    command to it instead of running it in-process."""

    is_pod = True
    disabled = False
    settings: dict = {}

    def __init__(self) -> None:
        self.commands: list[str] = []

    def prepare(self) -> None:
        pass

    def sync_workspace(self, workspace_path) -> None:
        pass

    def run(self, command, cwd, env, timeout):
        self.commands.append(command)
        return 0, "....\n173 passed in 4.20s\n"

    def close(self) -> None:
        pass


def test_pod_verify_sets_verify_result_even_when_finish_is_skipped(tmp_path):
    runner = make_runner(tmp_path, SlotGateway(), verify_command="pytest -q")
    # not EXECUTING: _finish(AI_REVIEW, EXECUTING) would return silently
    sid = add_story(runner, "pod verify", StoryStatus.HUMAN_REVIEW)
    pod = FakePodExecutor()
    runner._executors[sid] = pod

    async def no_round(prompt: str) -> None:  # pragma: no cover - verify passes
        raise AssertionError("no fix round expected")

    result = asyncio.run(
        runner._verify_and_fix(sid, str(tmp_path), tmp_path, no_round, "t", MINIMAL_SPEC)
    )
    runner._finish(
        sid, StoryStatus.AI_REVIEW, StoryStatus.EXECUTING,
        verify_result=json.dumps(result),
    )
    assert pod.commands, "the verify did not run in the fake pod"
    stored = verify_result_of(runner, sid)
    assert stored is not None
    assert stored["passed"] is True
    assert stored["exit_code"] == 0
    assert stored["counts"]["totals"] == {"passed": 173}
    assert "173 passed" in stored["output"]


def test_headless_run_suite_sets_verify_result(tmp_path, monkeypatch):
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    seen_mid_round: list[dict | None] = []

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        if resume:
            # the in-round suite already finished: its result is on the story
            seen_mid_round.append(verify_result_of(runner, story_id))
            return headless_exec.HeadlessOutcome(
                outcome="ok", num_turns=1, duration_ms=1
            )
        (tmp_path / "kept").mkdir(exist_ok=True)
        return headless_exec.HeadlessOutcome(
            outcome="run_tests", num_turns=1, duration_ms=1, session_id="sid",
            config_dir=str(tmp_path / "kept"),
        )

    calls: list[str] = []

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None):
        calls.append(command)
        if len(calls) == 1:
            return 1, "1 failed, 172 passed in 3.00s\n"
        return 0, "173 passed in 3.00s\n"

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", verify)

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    assert len(seen_mid_round) == 1
    mid = seen_mid_round[0]
    assert mid is not None
    assert mid["passed"] is False
    assert mid["exit_code"] == 1
    assert mid["counts"]["totals"] == {"failed": 1, "passed": 172}
    assert "1 failed" in mid["output"]


