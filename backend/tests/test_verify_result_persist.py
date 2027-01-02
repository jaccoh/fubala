"""Every finished verify lands on the story's verify_result at once: the stage
verify (also in a worker pod, also when _finish is skipped), the headless
in-round suite, and the coder's run_verify tool."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC, git
from sqlmodel import Session, select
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
from app.models import Epic, Project, Story, StoryEvent, StoryStatus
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

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None, **kw):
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
    project=None,
):
    """One headless story: the coder asks for the suite once, then ends.
    `suite` is the first command's (rc, output); every later run is green.
    `after_suite(worktree)` runs in the resumed session, `before_verify`
    (runner, story_id, worktree) right before the verify stage. With
    `fix_round_suite` the first verify run is red and the suite is asked for
    inside the fix round instead. `project` (`make_tested_project` arguments) puts
    the story in a project; the runner is left in `LAST`."""
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "reuse", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    if project is not None:
        make_tested_project(runner, sid, tmp_path, **project)
    LAST.update(runner=runner, sid=sid)
    calls: list[str] = []
    rounds: list[bool] = []
    seen: dict = {}

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        rounds.append(bool(resume))
        seen["worktree"] = Path(worktree)
        (tmp_path / "kept").mkdir(exist_ok=True)
        ask = len(rounds) == (2 if fix_round_suite else 1)
        first = Path(worktree) / "feature1.py"
        if first.exists() and "<<<<<<<" in first.read_text():
            LAST["conflict_rounds"] = LAST.get("conflict_rounds", 0) + 1
            first.write_text("x = 3\n")
            git(Path(worktree), "add", "feature1.py")
        elif not resume:
            (Path(worktree) / f"feature{len(rounds)}.py").write_text("x = 1\n")
        elif after_suite:
            after_suite(Path(worktree))
        return headless_exec.HeadlessOutcome(
            outcome="run_tests" if ask else "ok", num_turns=1, duration_ms=1,
            session_id="sid", config_dir=str(tmp_path / "kept"),
        )

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None, **kw):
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


def test_green_suite_inside_a_fix_round_is_reused_for_the_next_verify(
    tmp_path, monkeypatch
):
    calls, stored, _ = run_reuse_story(tmp_path, monkeypatch, fix_round_suite=True)
    # red verify, green in-round suite, no third run
    assert len(calls) == 2
    assert stored["reused"] is True
    assert stored["ran_at"]
    assert stored["attempts"] == 2
    events = events_of("verify")
    assert [e["attempt"] for e in events] == [1, 2]
    assert [e.get("reused", False) for e in events] == [False, True]


def test_change_after_a_fix_round_suite_runs_the_verify_again(tmp_path, monkeypatch):
    calls, stored, _ = run_reuse_story(
        tmp_path, monkeypatch, fix_round_suite=True, after_suite=change_one_byte
    )
    assert len(calls) == 3
    assert stored["attempts"] == 2
    assert "reused" not in stored


RED = (1, "1 failed in 1.00s\n")


def run_script(tmp_path, monkeypatch, segments, results):
    """One headless story following a script. Each of `segments` is (text to
    write to feature.py or None, ask for the suite); each of `results` is one
    command's (rc, output). Past either script: no edit, no request, green.
    Returns the commands run, the session prompts and the test slots taken."""
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "script", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    LAST.clear()
    LAST.update(runner=runner, sid=sid)
    calls: list[str] = []
    prompts: list[str] = []
    slots: list[str] = []

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        step = len(prompts)
        prompts.append(prompt)
        edit, ask = segments[step] if step < len(segments) else (None, False)
        if edit is not None:
            (Path(worktree) / "feature.py").write_text(edit)
        (tmp_path / "kept").mkdir(exist_ok=True)
        return headless_exec.HeadlessOutcome(
            outcome="run_tests" if ask else "ok", num_turns=1, duration_ms=1,
            session_id="sid", config_dir=str(tmp_path / "kept"),
        )

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None, **kw):
        calls.append(command)
        return results[len(calls) - 1] if len(calls) <= len(results) else (0, GREEN)

    original = runner._test_slot

    def test_slot(story_id, **kwargs):
        slots.append(story_id)
        return original(story_id, **kwargs)

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
    monkeypatch.setattr(runner, "_test_slot", test_slot)

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    return calls, prompts, slots


def test_a_later_red_run_on_the_same_tree_is_not_replaced(tmp_path, monkeypatch):
    calls, _, _ = run_script(
        tmp_path,
        monkeypatch,
        [("x = 0\n", False), ("a = 1\n", True), ("b = 1\n", True), ("a = 1\n", True)],
        [RED, (0, GREEN), RED, RED],
    )
    stored = verify_result_of(LAST["runner"], LAST["sid"])
    assert len(calls) == 5
    assert stored["attempts"] == 2
    assert "reused" not in stored


def test_marker_on_an_unchanged_green_tree_is_answered_without_a_run(
    tmp_path, monkeypatch
):
    calls, prompts, slots = run_script(
        tmp_path, monkeypatch, [("x = 1\n", True), (None, True)], []
    )
    assert len(calls) == 1
    assert len(slots) == 1
    ran_at = verify_result_of(LAST["runner"], LAST["sid"])["ran_at"]
    assert prompts[2] == (
        "=== TEST RESULT ===\nCommand: pytest -q\nExit code: 0\nOutput (tail):\n"
        f"{GREEN}\n\nNothing changed since this run of {ran_at}, so it was not run "
        f"again. End your turn without {headless_exec.RUN_TESTS_MARKER} when the "
        "work is done."
    )
    (note,) = [d for d in events_of("note") if "test_requests" in d]
    assert note["test_requests"] == 2


def test_marker_after_a_change_runs_the_suite_again(tmp_path, monkeypatch):
    calls, _, _ = run_script(
        tmp_path, monkeypatch, [("x = 1\n", True), ("x = 2\n", True)], []
    )
    assert len(calls) == 2


def test_an_unchanged_red_tree_gets_one_more_run(tmp_path, monkeypatch):
    calls, prompts, slots = run_script(
        tmp_path,
        monkeypatch,
        [("x = 1\n", True), (None, True), (None, True)],
        [RED, RED],
    )
    # two in-round runs, then the stage verify
    assert len(calls) == 3
    assert len(slots) == 3
    assert "was not run again" not in prompts[2]
    assert "Exit code: 1" in prompts[3]
    assert RED[1] in prompts[3]
    assert "was not run again" in prompts[3]


def test_unchanged_suite_needs_the_same_command_and_no_pending_merge(tmp_path):
    runner = make_runner(tmp_path, SlotGateway())
    sid = add_story(runner, "direct", StoryStatus.EXECUTING)
    root = Path(init_repo(tmp_path))
    (root / "new.py").write_text("x = 1\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "new")
    stored = {
        "passed": True,
        "command": "pytest -q",
        "suite_tree": workspaces.working_tree_hash(root),
        "ran_at": "2026-12-30T00:00:00Z",
    }
    runner._store_verify_result(sid, stored)

    def unchanged(command: str) -> dict | None:
        return asyncio.run(runner._unchanged_suite(sid, root, command))

    assert unchanged("pytest -q") == stored
    assert unchanged("pytest -q -x") is None
    pend_merge(runner, sid, root)
    assert unchanged("pytest -q") is None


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


# ---- the base moves during the suite ---------------------------------------

LAST: dict = {}
PR_FIELDS = {
    "pr_api_base": "http://forge.invalid/api/v1",
    "pr_repo": "o/r",
    "pr_base_branch": "main",
    "pr_token_file": "token",
}


def make_tested_project(runner, sid, tmp_path, *, delivery="push", target=None, fields=PR_FIELDS):
    """Put the story in a project on the test repo; push delivery gets a real
    bare origin."""
    root = Path(load_settings(runner.engine)["project_root"])
    git(root, "branch", "-M", "main")
    if delivery == "push":
        git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
        git(root, "remote", "add", "origin", str(tmp_path / "origin.git"))
        git(root, "push", "-q", "-u", "origin", "main")
    if fields:
        (tmp_path / "token").write_text("t\n")
        fields = {**fields, "pr_token_file": str(tmp_path / "token")}
    with Session(runner.engine) as db:
        project = Project(name="p", root=str(root), delivery=delivery, **fields)
        db.add(project)
        db.commit()
        story = db.get(Story, sid)
        story.project_id = project.id
        if target:
            epic = Epic(title="proto", target_branch=target)
            db.add(epic)
            db.commit()
            story.epic_id = epic.id
        db.add(story)
        db.commit()


def move_base(tmp_path, files: dict[str, str], branch: str = "main") -> str:
    """Another landing: commit `files` on the base branch; returns the commit."""
    origin = tmp_path / "origin.git"
    if origin.exists():
        clone = tmp_path / "mover"
        git(tmp_path, "clone", "-q", "-b", branch, str(origin), str(clone))
    else:
        clone = tmp_path / "project"
    for name, text in files.items():
        (clone / name).write_text(text)
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", "base moves")
    if origin.exists():
        git(clone, "push", "-q", "origin", branch)
    return git(clone, "rev-parse", "HEAD").strip()


def take_in_notes(phase: str = "post-round-take-in") -> list[dict]:
    return [d for d in events_of("note") if d.get("phase") == phase]


def events_of(kind: str) -> list[dict]:
    with Session(LAST["runner"].engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == LAST["sid"])).all()
    return [json.loads(r.data) for r in rows if r.kind == kind]


def run_moved_base(
    tmp_path, monkeypatch, *, files=None, after=None, branch="main", project=None, **kwargs
):
    """`run_reuse_story` in a tested-landing project, with the base moved
    after the suite, in the resumed session."""
    LAST.clear()

    def after_suite(worktree: Path) -> None:
        if "moved" in LAST:
            return
        LAST["fork"] = git(worktree, "merge-base", f"origin/{branch}", "HEAD").strip() if (
            tmp_path / "origin.git"
        ).exists() else git(worktree, "merge-base", "main", "HEAD").strip()
        LAST["moved"] = move_base(tmp_path, files or {"other.py": "y = 1\n"}, branch)
        if after:
            after(worktree)

    return run_reuse_story(
        tmp_path, monkeypatch, after_suite=after_suite,
        project={} if project is None else project, **kwargs,
    )


@pytest.mark.parametrize("target", [None, "proto/x"], ids=["main", "proto"])
def test_green_suite_stands_when_the_base_moved_cleanly(tmp_path, monkeypatch, target):
    calls, stored, worktree = run_moved_base(
        tmp_path, monkeypatch, project={"target": target}, branch=target or "main"
    )
    assert calls == ["pytest -q"]
    assert StoryStatus.AI_REVIEW in [e["to"] for e in events_of("status")]
    assert stored["reused"] is True
    assert stored["base"] == LAST["fork"] != LAST["moved"]
    (event,) = events_of("verify")
    assert event["reused"] is True and event["base"] == LAST["fork"]
    assert not (worktree / "other.py").exists()
    assert take_in_notes() == []


def test_conflicting_base_is_taken_in_and_tested_again(tmp_path, monkeypatch):
    calls, stored, worktree = run_moved_base(
        tmp_path, monkeypatch, files={"feature1.py": "x = 2\n"}
    )
    assert LAST["conflict_rounds"] == 1
    assert len(calls) == 2
    assert "reused" not in stored
    (note,) = take_in_notes()
    assert note["head_from"] != note["head_to"]
    assert note["head_to"] == git(worktree, "rev-parse", "HEAD").strip()
    assert note["base_ref_from"] == LAST["fork"]
    assert note["base_ref_to"] == LAST["moved"]
    assert note["feedback"] is False


@pytest.mark.parametrize(
    "case",
    [
        {"files": {"feature1.py": "x = 1\n", "other.py": "y = 1\n"}},
        {"project": {"delivery": "merge"}},
        {"project": {"fields": {}}},
        {"after": change_one_byte},
        {"after": lambda wt: change_command(LAST["runner"], LAST["sid"], wt)},
        {"suite": (0, "1 failed, 172 passed in 3.00s\n")},
    ],
    ids=["already-in-base", "merge-delivery", "no-pr-fields", "one-byte", "command",
         "mismatch"],
)
def test_base_is_taken_in_as_before(tmp_path, monkeypatch, case):
    calls, stored, worktree = run_moved_base(tmp_path, monkeypatch, **case)
    assert len(calls) == 2
    assert "reused" not in stored
    assert (worktree / "other.py").exists()
    assert len(take_in_notes()) == 1


def test_no_project_takes_the_base_in(tmp_path, monkeypatch):
    LAST.clear()
    calls, stored, worktree = run_reuse_story(
        tmp_path, monkeypatch,
        after_suite=lambda wt: move_base(tmp_path, {"other.py": "y = 1\n"}, branch="HEAD"),
    )
    assert len(calls) == 2
    assert "reused" not in stored
    assert (worktree / "other.py").exists()


def test_unknown_clean_merge_takes_the_base_in(tmp_path, monkeypatch):
    monkeypatch.setattr(workspaces, "merges_cleanly", lambda *a: None)
    calls, stored, _ = run_moved_base(tmp_path, monkeypatch)
    assert len(calls) == 2
    assert "reused" not in stored


def test_pending_merge_after_a_skipped_take_in_runs_again(tmp_path, monkeypatch):
    calls, stored, _ = run_moved_base(tmp_path, monkeypatch, before_verify=pend_merge)
    assert len(calls) > 1
    assert "reused" not in stored


def test_new_round_on_a_behind_branch_takes_the_base_in_first(tmp_path, monkeypatch):
    LAST.clear()
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="")
    )
    sid = add_story(
        runner, "behind", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    make_tested_project(runner, sid, tmp_path)
    LAST.update(runner=runner, sid=sid)
    root = load_settings(runner.engine)["project_root"]
    wt, _base, _new = workspaces.create(root, sid)
    old_head = git(wt, "rev-parse", "HEAD").strip()
    move_base(tmp_path, {"other.py": "y = 1\n"})
    seen: list[bool] = []

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        seen.append((Path(worktree) / "other.py").exists())
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        return headless_exec.HeadlessOutcome(outcome="ok", num_turns=1, duration_ms=1)

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    assert seen == [True]
    (note,) = take_in_notes("pre-round-take-in")
    assert note["head_from"] == old_head != note["head_to"]
    assert take_in_notes() == []


def test_reject_retry_skips_the_take_in_when_the_green_suite_stands(
    tmp_path, monkeypatch
):
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "rejected", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    make_tested_project(runner, sid, tmp_path)
    LAST.clear()
    LAST.update(runner=runner, sid=sid)
    root = load_settings(runner.engine)["project_root"]
    wt, base, _new = workspaces.create(root, sid)
    (wt / "feature.py").write_text("x = 1\n")
    git(wt, "add", "-A")
    git(wt, "commit", "-qm", "rejected work")
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        story.base_ref = base
        story.code_reject_head = git(wt, "rev-parse", "HEAD").strip()
        db.add(story)
        db.commit()
    retries: list[bool] = []  # one per session of the retry: resumed or not

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        if not retries and not prompt.startswith("=== CODE REJECT RETRY ==="):
            return headless_exec.HeadlessOutcome(outcome="ok", num_turns=1, duration_ms=1)
        retries.append(bool(resume))
        if resume:
            move_base(tmp_path, {"other.py": "y = 1\n"})
        else:
            (Path(worktree) / "feature.py").write_text("x = 2\n")
        (tmp_path / "kept").mkdir(exist_ok=True)
        return headless_exec.HeadlessOutcome(
            outcome="ok" if resume else "run_tests", num_turns=1, duration_ms=1,
            session_id="sid", config_dir=str(tmp_path / "kept"),
        )

    calls: list[str] = []

    def verify(ws, command, timeout, project_root=None, story_id=None, executor=None, **kw):
        calls.append(command)
        return 0, GREEN

    logged: list[str] = []
    publish = runner_mod.bus.publish

    def record_log(kind, data):
        if kind == "story_log" and data.get("story_id") == sid:
            logged.append(data["text"])
        publish(kind, data)

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", verify)
    monkeypatch.setattr(runner_mod.bus, "publish", record_log)

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())

    assert retries == [False, True]
    assert calls == ["pytest -q"]
    assert verify_result_of(runner, sid)["reused"] is True
    assert not (wt / "other.py").exists()
    assert take_in_notes() == []
    assert sum("take-in skipped" in text for text in logged) == 1


# ---- the keys of the stored result -----------------------------------------

RESULT_KEYS = {
    "passed", "command", "attempts", "exit_code", "output", "counts", "mismatch",
    "failed_tests", "failed_tests_omitted", "tree",
}


def test_stored_keys_of_a_normal_verify(tmp_path, monkeypatch):
    runner = make_runner(tmp_path, SlotGateway(), verify_command="pytest -q")
    sid = add_story(runner, "keys", StoryStatus.EXECUTING)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (0, GREEN))

    async def no_round(prompt: str) -> None:  # pragma: no cover - verify passes
        raise AssertionError("no fix round expected")

    asyncio.run(
        runner._verify_and_fix(sid, str(tmp_path), tmp_path, no_round, "t", MINIMAL_SPEC)
    )
    assert set(verify_result_of(runner, sid)) == RESULT_KEYS


def test_stored_keys_of_a_reused_verify(tmp_path, monkeypatch):
    _, stored, _ = run_reuse_story(tmp_path, monkeypatch)
    assert set(stored) == RESULT_KEYS | {"reused", "ran_at", "base"}


def test_stored_keys_of_a_turn_cap_verify(tmp_path, monkeypatch):
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(runner, "keys", StoryStatus.EXECUTING)
    root = load_settings(runner.engine)["project_root"]
    wt, base, _new = workspaces.create(root, sid)
    with Session(runner.engine) as db:
        db.get(Story, sid).base_ref = base
        db.commit()
    (wt / "feature.py").write_text("x = 1\n")
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (0, GREEN))
    asyncio.run(runner._turn_cap_verify(sid, root, wt, "cap"))
    assert set(verify_result_of(runner, sid)) == RESULT_KEYS


@pytest.mark.parametrize(
    ("data", "ends"),
    [
        ({}, True),
        ({"from": "queued"}, True),
        ({"to": "queued"}, True),
        ({"from": "queued", "to": "executing"}, True),
        ({"from": "executing", "to": "executing"}, False),
        ({"from": None, "to": None}, False),
    ],
)
def test_ends_stage(data, ends):
    assert runner_mod._ends_stage(data) is ends


# ---- secrets in stored output ------------------------------------------------------

TOKEN = "fubal_" + "a" * 30


def run_red_verify(tmp_path, monkeypatch, output: str) -> tuple[object, str, dict, str]:
    """One red `_verify_and_fix` with a single fix round:
    (runner, story id, stored verify_result, fix prompt)."""
    runner = make_runner(tmp_path, SlotGateway(), verify_command="pytest -q")
    sid = add_story(runner, "secret", StoryStatus.EXECUTING)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (1, output))
    # tmp_path is no git repo: the commit after a fix round would raise
    monkeypatch.setattr(runner_mod.workspaces, "commit", lambda *a, **k: None)
    prompts: list[str] = []

    async def coder_round(prompt: str) -> None:
        prompts.append(prompt)

    asyncio.run(
        runner._verify_and_fix(sid, str(tmp_path), tmp_path, coder_round, "t", MINIMAL_SPEC)
    )
    return runner, sid, verify_result_of(runner, sid), prompts[0]


def test_red_verify_redacts_the_token_everywhere(tmp_path, monkeypatch, client):
    def output(value: str) -> str:
        return f"FAILED tests/a.py::test_one - {value}\n1 failed, 2 passed in 1.00s\n"

    (tmp_path / "plain").mkdir()
    _, _, clean, _ = run_red_verify(tmp_path / "plain", monkeypatch, output("boom"))
    runner, sid, stored, prompt = run_red_verify(tmp_path, monkeypatch, output(TOKEN))

    monkeypatch.setattr(client.app.state, "engine", runner.engine)
    api = client.get(f"/api/v1/stories/{sid}").json()["verify_result"]
    for text in (stored["output"], api["output"], prompt):
        assert "[REDACTED:fubala-token]" in text
        assert TOKEN not in text
    for key in ("failed_tests", "failed_tests_omitted", "counts"):
        assert stored[key] == clean[key]


# the token straddles character 1500, where trim_output cuts a plain run
STRADDLING = "x" * 1480 + " " + TOKEN + "\n" + "y\n" * 3000


def test_trimmed_stage_verify_leaves_no_token_prefix(tmp_path, monkeypatch):
    _, _, stored, prompt = run_red_verify(tmp_path, monkeypatch, STRADDLING)
    assert "fubal_" not in stored["output"]
    assert "fubal_" not in prompt


def test_trimmed_turn_cap_verify_leaves_no_token_prefix(tmp_path, monkeypatch):
    runner = make_runner(tmp_path, SlotGateway(), verify_command="pytest -q")
    sid = add_story(runner, "cap", StoryStatus.EXECUTING)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (0, STRADDLING))
    monkeypatch.setattr(runner_mod.workspaces, "commit", lambda *a, **k: None)
    monkeypatch.setattr(runner_mod.workspaces, "diff", lambda *a, **k: "+x\n")
    asyncio.run(runner._turn_cap_verify(sid, str(tmp_path), tmp_path, "cap"))
    assert "fubal_" not in verify_result_of(runner, sid)["output"]


def test_trimmed_run_suite_leaves_no_token_prefix(tmp_path, monkeypatch):
    runner = make_runner(
        tmp_path, SlotGateway(), **coder_settings(tmp_path, verify_command="pytest -q")
    )
    sid = add_story(
        runner, "headless", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
    )
    seen: list[dict] = []

    def fake_code_stage(*, story_id, worktree, prompt, config, on_event, **resume):
        (Path(worktree) / "feature.py").write_text("x = 1\n")
        if resume:
            seen.append(verify_result_of(runner, story_id))
            return headless_exec.HeadlessOutcome(outcome="ok", num_turns=1, duration_ms=1)
        (tmp_path / "kept").mkdir(exist_ok=True)
        return headless_exec.HeadlessOutcome(
            outcome="run_tests", num_turns=1, duration_ms=1, session_id="sid",
            config_dir=str(tmp_path / "kept"),
        )

    monkeypatch.setattr(headless_exec, "run_code_stage", fake_code_stage)
    monkeypatch.setattr(runner_mod, "_run_verify_command", lambda *a, **k: (1, STRADDLING))

    async def scenario() -> None:
        launch_coders(runner, [sid])
        await drain(runner)

    asyncio.run(scenario())
    assert "fubal_" not in seen[0]["output"]


def test_failed_id_is_redacted_before_it_is_cut(tmp_path, monkeypatch):
    # the token straddles character 300, where a failed id is cut
    head = "tests/a.py::test_one["
    node = head + "x" * (289 - len(head)) + " " + TOKEN + "]"
    output = f"FAILED {node} - boom\n1 failed in 1.00s\n"
    _, _, stored, prompt = run_red_verify(tmp_path, monkeypatch, output)
    assert len(stored["failed_tests"]) == 1
    assert "fubal_" not in stored["failed_tests"][0]
    assert "fubal_" not in prompt


def test_colour_code_before_a_label_does_not_hide_a_password(tmp_path, monkeypatch):
    value = "v" * 24
    output = f"\x1b[31mpassword={value}\x1b[0m\n1 failed in 1.00s\n"
    _, _, stored, prompt = run_red_verify(tmp_path, monkeypatch, output)
    assert value not in stored["output"]
    assert value not in prompt
