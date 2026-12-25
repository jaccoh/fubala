"""Every finished verify lands on the story's verify_result at once: the stage
verify (also in a worker pod, also when _finish is skipped), the headless
in-round suite, and the coder's run_verify tool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC, git
from sqlmodel import Session
from test_execution import init_repo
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
from app import workspaces
from app.models import Story, StoryStatus
from app.settings_store import load_settings, save_settings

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




FAILING = ["tests/a.py::test_one", "tests/b.py::test_two"]
LONG_RED = "".join(f"FAILED {i} - boom\n" for i in FAILING) + "noise line\n" * 2000
PLAIN_RED = "make: *** [check] Error 1\n"


@pytest.mark.parametrize("output", [LONG_RED, PLAIN_RED], ids=["pytest", "plain"])
def test_in_round_prompt_leads_with_failing_ids(tmp_path, monkeypatch, output):
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    seen: list[tuple[str, dict]] = []

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        if resume:
            seen.append((prompt, verify_result_of(runner, story_id)))
            return headless_exec.HeadlessOutcome(outcome="ok", num_turns=1, duration_ms=1)
        (tmp_path / "kept").mkdir(exist_ok=True)
        return headless_exec.HeadlessOutcome(
            outcome="run_tests", num_turns=1, duration_ms=1, session_id="sid",
            config_dir=str(tmp_path / "kept"),
        )

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (1, output))

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    prompt, stored = seen[0]
    if output == PLAIN_RED:
        assert stored["failed_tests"] == []
        assert prompt == (
            "=== TEST RESULT ===\nCommand: pytest -q\nExit code: 1\nOutput (tail):\n"
            f"{PLAIN_RED}\n\nContinue the story. End your turn with "
            f"{headless_exec.RUN_TESTS_MARKER} as the last line to run the suite again."
        )
        return
    assert stored["failed_tests"] == FAILING
    head, tail = prompt.split("Output (tail):")
    assert head.startswith("=== TEST RESULT ===\n## Failing tests (2)\n" + "\n".join(FAILING))
    assert FAILING[0] not in tail


@pytest.mark.parametrize("output", [LONG_RED, PLAIN_RED], ids=["pytest", "plain"])
def test_fix_prompt_leads_with_failing_ids(tmp_path, monkeypatch, output):
    runner = make_runner(tmp_path, SlotGateway(), verify_command="pytest -q")
    sid = add_story(runner, "fix", StoryStatus.EXECUTING)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (1, output))
    # tmp_path is no git repo: the commit after a fix round would raise
    monkeypatch.setattr(runner_mod.workspaces, "commit", lambda *a, **k: None)
    prompts: list[str] = []

    async def coder_round(prompt: str) -> None:
        prompts.append(prompt)

    result = asyncio.run(
        runner._verify_and_fix(sid, str(tmp_path), tmp_path, coder_round, "t", MINIMAL_SPEC)
    )
    stored = verify_result_of(runner, sid)
    assert stored["failed_tests"] == result["failed_tests"]
    if output == PLAIN_RED:
        assert stored["failed_tests"] == []
        assert prompts[0] == "\n".join(
            [
                "=== FIX REQUEST ===",
                "# Story: t",
                "## Spec to implement",
                MINIMAL_SPEC[:8000],
                "## Verification is failing (exit 1)",
                "$ pytest -q",
                "```",
                PLAIN_RED,
                "```",
                "Fix the code in the workspace so verification passes. "
                "Prefer minimal, targeted changes.",
            ]
        )
        return
    assert stored["failed_tests"] == FAILING
    assert prompts[0].startswith("=== FIX REQUEST ===\n")
    head = prompts[0].split("## Spec to implement")[0]
    assert "## Failing tests (2)\n" + "\n".join(FAILING) in head


GREEN = "173 passed in 3.00s\n"


def run_reuse_story(
    tmp_path,
    monkeypatch,
    *,
    suite=(0, GREEN),
    after_suite=None,
    before_verify=None,
    fix_round_suite=False,
):
    """One headless story: the coder asks for the suite once, then ends.
    `suite` is the first command's (rc, output); every later run is green.
    `after_suite(worktree)` runs in the resumed session, `before_verify`
    (runner, story_id, worktree) right before the verify stage. With
    `fix_round_suite` the first verify run is red and the suite is asked for
    inside the fix round instead."""
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "reuse", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    calls: list[str] = []
    rounds: list[bool] = []
    seen: dict = {}

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        rounds.append(bool(resume))
        seen["worktree"] = Path(worktree)
        (tmp_path / "kept").mkdir(exist_ok=True)
        ask = len(rounds) == (2 if fix_round_suite else 1)
        if not resume:
            (Path(worktree) / f"feature{len(rounds)}.py").write_text("x = 1\n")
        elif after_suite:
            after_suite(Path(worktree))
        return headless_exec.HeadlessOutcome(
            outcome="run_tests" if ask else "ok", num_turns=1, duration_ms=1,
            session_id="sid", config_dir=str(tmp_path / "kept"),
        )

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None):
        calls.append(command)
        if fix_round_suite:
            return (1, "1 failed in 1.00s\n") if len(calls) == 1 else (0, GREEN)
        return suite if len(calls) == 1 else (0, GREEN)

    original = runner._verify_and_fix

    async def verify_and_fix(*args, **kwargs):
        if before_verify and "hooked" not in seen:
            seen["hooked"] = True
            before_verify(runner, sid, seen["worktree"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
    monkeypatch.setattr(runner, "_verify_and_fix", verify_and_fix)

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    return calls, verify_result_of(runner, sid), seen["worktree"]


def test_green_in_round_suite_is_reused_for_the_first_verify(tmp_path, monkeypatch):
    calls, stored, worktree = run_reuse_story(tmp_path, monkeypatch)
    assert calls == ["pytest -q"]
    assert stored["reused"] is True
    assert stored["ran_at"]
    assert stored["attempts"] == 1
    assert stored["counts"]["totals"] == {"passed": 173}
    assert "suite_tree" not in stored
    assert stored["tree"] == workspaces.worktree_tree(worktree)


def change_one_byte(worktree: Path) -> None:
    (worktree / "feature1.py").write_text("x = 2\n")


def advance_main(runner, story_id: str, worktree: Path) -> None:
    root = Path(load_settings(runner.engine)["project_root"])
    (root / "other.py").write_text("y = 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "main moves")
    git(worktree, "merge", "-q", "--no-edit", git(root, "rev-parse", "HEAD").strip())


def change_command(runner, story_id: str, worktree: Path) -> None:
    save_settings(runner.engine, {"verify_command": "pytest -q -x"})


def drop_suite_tree(runner, story_id: str, worktree: Path) -> None:
    stored = verify_result_of(runner, story_id)
    del stored["suite_tree"]
    runner._store_verify_result(story_id, stored)


def pend_merge(runner, story_id: str, worktree: Path) -> None:
    # a merge that leaves the tree as it is: only MERGE_HEAD tells
    side = git(worktree, "commit-tree", "HEAD^{tree}", "-p", "HEAD~1", "-m", "side").strip()
    git(worktree, "merge", "-q", "--no-commit", "--no-ff", side)


@pytest.mark.parametrize(
    "case",
    [
        {"after_suite": change_one_byte},
        {"before_verify": advance_main},
        {"before_verify": change_command},
        {"suite": (1, "1 failed, 172 passed in 3.00s\n")},
        {"suite": (0, "1 failed, 172 passed in 3.00s\n")},
        {"suite": (124, "timed out\n")},
        {"before_verify": drop_suite_tree},
        {"before_verify": pend_merge},
    ],
    ids=[
        "one-byte", "main-merged", "command", "red", "mismatch", "timeout",
        "no-suite-tree", "pending-merge",
    ],
)
def test_verify_runs_again_when_anything_differs(tmp_path, monkeypatch, case):
    calls, stored, _ = run_reuse_story(tmp_path, monkeypatch, **case)
    # a merge still pending after verify also trips the stale-tree check,
    # which verifies once more
    assert len(calls) == (3 if case.get("before_verify") is pend_merge else 2)
    assert "reused" not in stored


def test_green_suite_inside_a_fix_round_is_followed_by_a_real_verify(
    tmp_path, monkeypatch
):
    calls, stored, _ = run_reuse_story(tmp_path, monkeypatch, fix_round_suite=True)
    # red verify, green in-round suite, real verify
    assert len(calls) == 3
    assert stored["attempts"] == 2
    assert "reused" not in stored


def test_working_tree_hash_matches_the_commit_and_leaves_status(tmp_path):
    root = Path(init_repo(tmp_path))
    (root / "new.py").write_text("x = 1\n")
    status = git(root, "status", "--porcelain")
    head = git(root, "rev-parse", "HEAD")
    tree = workspaces.working_tree_hash(root)
    assert git(root, "status", "--porcelain") == status
    assert git(root, "rev-parse", "HEAD") == head
    git(root, "add", "-A")
    git(root, "commit", "-qm", "new")
    assert workspaces.worktree_tree(root) == tree
