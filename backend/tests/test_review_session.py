"""The AI code review as a read-only, tool-using session with real evidence.

Phase A (inspect, model slot) -> phase B (changed tests + at most 2 mutations,
test slot, run by Fubala) -> phase C (verdict, model slot). The ledger, not the
reviewer, is the evidence; missing evidence or budget is `incomplete`, never
`approved`. In a cluster everything runs in the story's worker pod.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC
from sqlmodel import select
from test_claude_code import stream_of, two_part_stream
from test_pod_executor import FakeKube
from test_proc_groups import _make_runner

from app import code_graph, pods, procs, review_evidence, settings_store, workspaces
from app.db import session_scope
from app.models import Project, Story, StoryEvent, StoryGate, StoryNote, StoryStatus
from app.providers import Delta, OutputLimitError, ToolCall, Usage
from app.providers import claude_code as cc
from app.runner import _HeadlessRequeued, parse_verdict

TOKEN = "sk-ant-oat01-review-test-token-0123456789"
CLAUDE_MODEL = "claude-max/claude-sonnet-5-5"
MUTATION = {
    "path": "calc.py",
    "line": 2,
    "original": "    return a + b",
    "replacement": "    return a - b",
    "tests": ["tests/test_calc.py"],
}


def _block(*entries: dict) -> str:
    return "MUTATIONS\n```json\n" + json.dumps(list(entries)) + "\n```"


CHECKLIST = "".join(f"### {item}\nnone\n" for item in review_evidence.CHECKLIST_ITEMS)
REVIEW_A = (
    "Looks right.\n"
    + CHECKLIST
    + "FILES OPENED: calc.py, check.py, tests/test_calc.py\n\n"
    + _block(MUTATION)
)


# ---- unit: argv, toolbox, parsing, validation, decision --------------------


def _resolved(r):
    from app.registry import ProviderRegistry

    registry = ProviderRegistry(r.engine)
    registry.seed_if_empty()
    return registry.resolve(CLAUDE_MODEL)


def test_cli_session_argv_is_read_only(tmp_path):
    r = _make_runner(tmp_path)
    resolved = _resolved(r)
    argv, env, prompt = cc.build_cli_session(
        resolved, TOKEN, [{"role": "user", "content": "x"}],
        cli_tools=cc.READ_ONLY_CLI_TOOLS, max_turns=40,
    )
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    at = argv.index("--disallowedTools")
    assert argv[at + 1 : at + 9] == [
        "Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "WebFetch", "WebSearch", "Task",
    ]  # fmt: skip
    assert argv[argv.index("--max-turns") + 1] == "40"




def test_max_turns_result_is_reported():
    out = json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": False})
    text, usage = cc.parse_cli_result("p", TOKEN, 0, out, "", allow_turn_cap=True)
    assert text == "" and usage.turn_cap
    with pytest.raises(cc.GatewayError):
        cc.parse_cli_result("p", TOKEN, 0, out, "")
    ok = json.dumps({"type": "result", "subtype": "success", "result": "fine"})
    assert not cc.parse_cli_result("p", TOKEN, 0, ok, "")[1].turn_cap


def _tree(tmp_path: Path) -> Path:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text("def test_x(): pass\n")
    return tmp_path


@pytest.mark.parametrize(
    "change",
    [
        {"path": "/etc/passwd"},
        {"path": "../escape.py"},
        {"path": "tests/test_calc.py", "original": "def test_x(): pass"},
        {"path": ".env"},
        {"original": "    return a * b"},
        {"replacement": "    return a + b"},
        {"replacement": "    x = 1\n    return a - b"},
        {"line": 99},
    ],
)
def test_mutation_refusals(tmp_path, change):
    wt = _tree(tmp_path)
    entry = {**MUTATION, **change}
    mutation, data, why = review_evidence.validate_mutation(entry, wt, ())
    assert mutation is None and data is None and why


def test_valid_mutation_replaces_exactly_one_line(tmp_path):
    wt = _tree(tmp_path)
    mutation, data, why = review_evidence.validate_mutation(MUTATION, wt, ())
    assert why is None and mutation is not None
    assert data == b"def add(a, b):\n    return a - b\n"


def test_mutation_original_is_found_near_the_stated_line(tmp_path):
    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n    x = 1\n    y = 2\n    z = 3\n    return a + b\n"
    )
    entry = {**MUTATION, "line": 2}
    mutation, data, why = review_evidence.validate_mutation(entry, tmp_path, ())
    assert why is None and mutation is not None
    assert (mutation.line, mutation.stated_line) == (5, 2)
    assert data == b"def add(a, b):\n    x = 1\n    y = 2\n    z = 3\n    return a - b\n"
    ledger = _ledger(mutations=[review_evidence.MutationRun(mutation, "killed", 1)])
    assert "(line adjusted 2 -> 5)" in review_evidence.render_section(ledger)


def test_ambiguous_original_is_refused(tmp_path):
    (tmp_path / "calc.py").write_text("def f():\n    x = 1\n    return a + b\n    return a + b\n")
    entry = {**MUTATION, "line": 2}
    mutation, data, why = review_evidence.validate_mutation(entry, tmp_path, ())
    assert mutation is None and data is None and "2 lines" in why


def test_diff_helpers():
    diff = (
        "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@\n+x\n"
        "diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n"
        "+++ b/tests/test_a.py\n@@\n+x\n"
        "diff --git a/tests/test_gone.py b/tests/test_gone.py\n--- a/tests/test_gone.py\n"
        "+++ /dev/null\n@@\n-x\n"
        "diff --git a/web/a.spec.tsx b/web/a.spec.tsx\n--- /dev/null\n+++ b/web/a.spec.tsx\n+x\n"
    )
    assert review_evidence.changed_test_files(diff) == ["tests/test_a.py", "web/a.spec.tsx"]
    assert review_evidence.parse_mutations("no block") == (False, [])
    assert review_evidence.parse_mutations(REVIEW_A) == (True, [MUTATION])
    assert review_evidence.parse_mutations("MUTATIONS\nnone") == (True, [])


def _ledger(**kw) -> review_evidence.Ledger:
    run = review_evidence.TestRun("t", 0, ["tests/test_calc.py"])
    mut = review_evidence.MutationRun(
        review_evidence.Mutation("calc.py", 2, "a", "b"), "killed", 1
    )
    base = {"test_run": run, "mutations": [mut], "mutations_block": True, "files_unopened": []}
    return review_evidence.Ledger(**{**base, **kw})


def test_decide():
    flags = review_evidence.SessionFlags()
    skipped_mut = review_evidence.Mutation("calc.py", 2, "a", "b")
    assert review_evidence.decide(
        "approved",
        _ledger(mutations=[], skipped=[(skipped_mut, "the changed-test baseline failed (rc 5)")]),
        flags,
    ) == ("incomplete", "mutations skipped: the changed-test baseline failed (rc 5)")
    assert review_evidence.decide("approved", _ledger(), flags) == ("approved", None)
    assert review_evidence.decide("rejected", _ledger(test_run=None), flags)[0] == "rejected"
    # no changed test file and every mutation killed: existing tests cover it
    assert review_evidence.decide("approved", _ledger(test_run=None), flags) == (
        "approved", None,
    )
    for ledger in (
        _ledger(test_run=None, changed_tests=["tests/test_calc.py"]),
        _ledger(mutations=[]),
        _ledger(mutations_block=False),
        _ledger(no_test_command=True),
        _ledger(over_budget=True),
        _ledger(pod_unavailable=True),
        _ledger(mutations=[], skipped=[(skipped_mut, "the changed-test baseline failed (rc 5)")]),
    ):
        assert review_evidence.decide("approved", ledger, flags)[0] == "incomplete"
    for bad in (
        review_evidence.SessionFlags(timed_out=True),
        review_evidence.SessionFlags(turn_cap=True),
    ):
        assert review_evidence.decide("approved", _ledger(), bad)[0] == "incomplete"


@pytest.mark.parametrize(
    ("command", "fields", "valid", "expected"),
    [
        ("", {"changed_tests": ["tests/test_calc.py"]}, [], True),
        ("pytest", {}, [], True),
        ("pytest", {"changed_tests": ["tests/test_calc.py"]}, [], False),
        ("pytest", {"frontend_tests": ["frontend/src/x.test.ts"]}, [], False),
        ("pytest", {}, [("mutation", "data")], False),
    ],
)
def test_ledger_no_test_work(command, fields, valid, expected):
    assert review_evidence.Ledger(**fields).no_test_work(command, valid) is expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("VERDICT: APPROVED", ("approved", None)),
        ("VERDICT: CHANGES REQUESTED - off by one", ("rejected", "off by one")),
        ("VERDICT: REJECTED - off by one", ("rejected", "off by one")),
        ("VERDICT: INCOMPLETE - no test run", ("incomplete", "no test run")),
    ],
)
def test_parse_verdict_three_verdicts_and_alias(line, expected):
    assert parse_verdict(f"notes\n\n{line}", allow_incomplete=True) == expected


def test_parse_verdict_ignores_incomplete_by_default():
    assert parse_verdict("VERDICT: INCOMPLETE - no test run") == (None, None)
    text = "VERDICT: APPROVED\nVERDICT: INCOMPLETE - x"
    assert parse_verdict(text) == ("approved", None)
    assert parse_verdict("VERDICT: CHANGES REQUESTED - x") == ("rejected", "x")


def test_verdict_line_round_trip():
    for verdict, reason in (("approved", None), ("rejected", "a\nb"), ("incomplete", "c")):
        line = review_evidence.verdict_line(verdict, reason)
        assert parse_verdict(line, allow_incomplete=True)[0] == verdict
    assert review_evidence.verdict_line("rejected", "a\nb") == "VERDICT: CHANGES REQUESTED - a b"
    text = "VERDICT: REJECTED - old\nmore\nVERDICT: APPROVED\ntail"
    assert review_evidence.set_verdict_line(text, "VERDICT: INCOMPLETE - x") == (
        "VERDICT: REJECTED - old\nmore\nVERDICT: INCOMPLETE - x\ntail"
    )
    assert review_evidence.set_verdict_line("no line", "VERDICT: APPROVED") == (
        "no line\n\nVERDICT: APPROVED"
    )


def test_decide_reviewer_incomplete():
    flags = review_evidence.SessionFlags()
    assert review_evidence.decide("incomplete", _ledger(), flags, "no log") == (
        "incomplete", "no log",
    )  # fmt: skip
    assert review_evidence.decide("incomplete", _ledger(), flags) == (
        "incomplete", "the reviewer reported missing evidence",
    )  # fmt: skip


# ---- integration harness ----------------------------------------------------


class ReviewGW:
    """Tool-loop gateway: phase A offers tools, phase C answers a verdict."""

    def __init__(
        self,
        review_a: str = REVIEW_A,
        verdict: str = "VERDICT: APPROVED",
        checklist: str = CHECKLIST,
    ):
        self.review_a, self.verdict, self.checklist = review_a, verdict, checklist
        self.calls: list[dict] = []
        self.tool_rounds = 0

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None, **kw):
        last = messages[-1]["content"]
        self.calls.append({"last": last, "tools": tools, "model": model})
        if last.startswith("=== REVIEW EVIDENCE"):
            yield Delta(text=self.verdict)
        elif messages[1]["content"].startswith("=== CODE REVIEW REQUEST"):
            if tools and self.tool_rounds:
                self.tool_rounds -= 1
                yield ToolCall(
                    id=f"c{self.tool_rounds}", name="list_files",
                    arguments=json.dumps({"path": f"dir{self.tool_rounds}"}),
                )
            else:
                opened = ", ".join(review_evidence.diff_paths(messages[1]["content"]))
                yield Delta(text=f"{self.checklist}FILES OPENED: {opened}\n{self.review_a}")
        else:
            yield Delta(text=self.verdict)
        yield Usage(prompt_tokens=1, completion_tokens=1)


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)


def _hashes(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def _setup(
    tmp_path, monkeypatch, *, gw=None, test_command=None, with_tests=True,
    gate=StoryGate.AUTO, generated=False, base_files=(), **settings,
):
    """A story in ai_review with a worktree holding a coder diff. Generated
    mutations are off (the project default) unless `generated`: the tests here
    pin the hand-picked runs (test_mutation_scaling.py covers the generated
    ones)."""
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    for name in base_files:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("def test_it(): pass\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    r = _make_runner(tmp_path)
    if gw is not None:
        r.gateway = gw
    settings_store.save_settings(r.engine, {"project_root": str(repo), **settings})
    wt, base, _ = workspaces.create(str(repo), "s1")
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    # the project's test command: fails when the production line is changed
    (wt / "check.py").write_text(
        "import sys\nsys.exit(0 if 'return a + b' in open('calc.py').read() else 1)\n"
    )
    if with_tests:
        (wt / "tests").mkdir()
        (wt / "tests" / "test_calc.py").write_text("def test_add(): pass\n")
    command = test_command if test_command is not None else f"{sys.executable} check.py"
    with session_scope(r.engine) as db:
        db.add(
            Project(
                id="p1", name="demo", root=str(repo), test_command=command or None,
                review_methods=(
                    json.dumps({"mutation": {"enabled": True}}) if generated else None
                ),
            )
        )
        db.add(
            Story(
                id="s1", title="add calc", status=StoryStatus.AI_REVIEW, spec=MINIMAL_SPEC,
                project_id="p1", model="fake/model", base_ref=base,
                gate_code=gate,
            )
        )
    r._running.add("s1")
    return r, wt


def _state(r):
    with session_scope(r.engine) as db:
        story = db.get(Story, "s1")
        notes = [
            json.loads(e.data)
            for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == "s1")).all()
        ]
        return story.status, story.ai_verdict, story.ai_review or "", story.error, notes


def _gate_failed(notes) -> list[str]:
    gate = [n for n in notes if n.get("gate") == "code" and "checks" in n]
    assert gate, notes
    return [c["name"] for c in gate[-1]["checks"] if not c["passed"]]


def _incomplete(r, cause: str):
    status, verdict, review, _err, notes = _state(r)
    assert (status, verdict) == (StoryStatus.HUMAN_REVIEW, "incomplete")
    assert "## Review evidence" in review
    assert any(
        n.get("review_incomplete") and cause in n["reason"] for n in notes
    ), [n.get("reason") for n in notes if n.get("reason")]
    assert "ai_code_review_approved" in _gate_failed(notes)
    with session_scope(r.engine) as db:  # parked, never sent back to the coder
        assert db.get(Story, "s1").status == StoryStatus.HUMAN_REVIEW


def _run(r):
    asyncio.run(r._run_code_review("s1"))


# ---- tool-loop path ---------------------------------------------------------


def test_surviving_mutation_is_reported_and_still_approves(tmp_path, monkeypatch):
    survivor = {
        **MUTATION, "line": 1, "original": "def add(a, b):", "replacement": "def add(b, a):"
    }
    r, wt = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(review_a="ok\n\n" + _block(survivor)),
        gate=StoryGate.HUMAN,
    )
    _run(r)
    status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved" and "Mutation 1: **survived**" in review


def test_no_mutations_block_is_incomplete(tmp_path, monkeypatch):
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(review_a="fine, no block"))
    _run(r)
    _incomplete(r, "no MUTATIONS block")


def test_every_mutation_refused_is_incomplete(tmp_path, monkeypatch):
    bad = {**MUTATION, "path": "../x.py"}
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(review_a=_block(bad)))
    _run(r)
    _incomplete(r, "every mutation entry was refused")
    assert "Mutation refused" in _state(r)[2]


def test_red_baseline_skips_mutations_instead_of_refusing(tmp_path, monkeypatch):
    survivor = {
        **MUTATION, "line": 1, "original": "def add(a, b):", "replacement": "def add(b, a):"
    }
    r, _ = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(review_a=_block(MUTATION, survivor)),
        test_command="exit 5 #",
    )
    _run(r)
    _incomplete(r, "the changed-test baseline failed (rc 5)")
    review = _state(r)[2]
    assert "Mutation refused" not in review and "Mutation skipped" in review


def test_approved_without_changed_tests_stands_when_mutations_are_killed(tmp_path, monkeypatch):
    # no changed test file, but the existing tests kill the mutation
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(), with_tests=False, gate=StoryGate.HUMAN)
    _run(r)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved"
    assert (
        "Basis: approved: no changed tests; 1 of 1 mutations killed by existing tests" in review
    )


def test_approved_without_evidence_is_incomplete(tmp_path, monkeypatch):
    # no changed test file and a mutation survives: nothing shows coverage
    survivor = {
        **MUTATION, "line": 1, "original": "def add(a, b):", "replacement": "def add(b, a):"
    }
    gw = ReviewGW(review_a=_block(MUTATION, survivor))
    r, _ = _setup(tmp_path, monkeypatch, gw=gw, with_tests=False)
    _run(r)
    _incomplete(r, "approved without a completed changed-test run")


def test_no_test_command_is_incomplete(tmp_path, monkeypatch):
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(), test_command="")
    _run(r)
    _incomplete(r, "no test command")


def test_rejection_stands_without_evidence(tmp_path, monkeypatch):
    gw = ReviewGW(review_a="bad", verdict="VERDICT: REJECTED - wrong")
    r, _ = _setup(tmp_path, monkeypatch, gw=gw)
    _run(r)
    status, verdict, _review, _e, _n = _state(r)
    assert verdict == "rejected" and status == StoryStatus.QUEUED


def test_phase_b_over_budget_is_incomplete(tmp_path, monkeypatch):
    r, _ = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(),
        test_command="sleep 0.4; true #", review_test_budget_seconds=0.05,
    )
    _run(r)
    _incomplete(r, "time budget")


def test_a_changed_test_that_times_out_is_incomplete(tmp_path, monkeypatch):
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(), test_command="exit 124 #")
    _run(r)
    _incomplete(r, "timed out")


def _last_verdict_line(review: str) -> str:
    return [ln for ln in review.splitlines() if ln.startswith("VERDICT:")][-1]


@pytest.mark.parametrize(
    ("kw", "said", "stored", "line"),
    [
        ({}, "VERDICT: APPROVED", "approved", "VERDICT: APPROVED"),
        (
            {}, "VERDICT: CHANGES REQUESTED - wrong sign",
            "rejected", "VERDICT: CHANGES REQUESTED - wrong sign",
        ),
        (
            {}, "VERDICT: REJECTED - wrong sign",
            "rejected", "VERDICT: CHANGES REQUESTED - wrong sign",
        ),
        # no changed test file, but the existing tests kill the mutation
        ({"with_tests": False}, "VERDICT: APPROVED", "approved", "VERDICT: APPROVED"),
        (
            {}, "VERDICT: INCOMPLETE - no coverage report",
            "incomplete", "VERDICT: INCOMPLETE - no coverage report",
        ),
        # no verdict at all: stored rejected, shown as changes requested
        (
            {}, "no verdict here", "rejected",
            "VERDICT: CHANGES REQUESTED - code review produced no verdict",
        ),
    ],
)  # fmt: skip
def test_stored_verdict_equals_the_review_text(tmp_path, monkeypatch, kw, said, stored, line):
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(verdict=said), gate=StoryGate.HUMAN, **kw)
    _run(r)
    _status, verdict, review, _e, _n = _state(r)
    assert _last_verdict_line(review) == line
    assert verdict == stored == parse_verdict(review, allow_incomplete=True)[0]


def test_red_verify_rewrites_the_approval_to_changes_requested(tmp_path, monkeypatch):
    r, _ = _setup(tmp_path, monkeypatch, gw=ReviewGW(), gate=StoryGate.HUMAN)
    with session_scope(r.engine) as db:
        db.get(Story, "s1").verify_result = json.dumps(
            {"passed": False, "attempts": 2, "output": "FAILED tests/test_calc.py::test_add"}
        )
    _run(r)
    status, verdict, review, _e, _n = _state(r)
    assert status == StoryStatus.HUMAN_REVIEW
    assert _last_verdict_line(review).startswith("VERDICT: CHANGES REQUESTED - verify failed")
    assert verdict == "rejected" == parse_verdict(review, allow_incomplete=True)[0]


# ---- coder and reviewer on one model ---------------------------------------

SAME = "Same model: this review ran on "
ALTERNATIVE = "echo/dev"


def _reviewed(tmp_path, monkeypatch, *, coder_note=None, **settings):
    """Run the review of a story coded by fake/model (or `coder_note`'s model):
    (review, models called, code_review phase-note models)."""
    gw = ReviewGW()
    r, _ = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN, **settings)
    r.registry.seed_if_empty()
    if coder_note:
        with session_scope(r.engine) as db:
            db.add(
                StoryEvent(
                    story_id="s1", kind="note",
                    data=json.dumps({"executor": "headless", "model": coder_note}),
                )
            )
    _run(r)
    _status, _verdict, review, error, notes = _state(r)
    assert error is None
    phases = {n["model"] for n in notes if n.get("phase") == "code_review"}
    return review, {c["model"] for c in gw.calls}, phases


@pytest.mark.parametrize(
    "alternative,note,used,message",
    [
        ("", None, "fake/model", True),
        (ALTERNATIVE, None, ALTERNATIVE, False),
        # the same model id on another provider is still the coder's model
        ("other/model", None, "other/model", True),
        (ALTERNATIVE, "other/coder", "fake/model", False),
        ("", "other/model", "fake/model", True),
    ],
)
def test_reviewer_that_is_the_coder(
    tmp_path, monkeypatch, alternative, note, used, message
):
    if alternative == "other/model":
        from app.registry import ProviderRegistry

        real = ProviderRegistry.resolve_usable
        monkeypatch.setattr(
            ProviderRegistry,
            "resolve_usable",
            lambda self, ref: (None, None) if ref == alternative else real(self, ref),
        )
    review, called, phases = _reviewed(
        tmp_path, monkeypatch, coder_note=note, review_model_alternative=alternative
    )
    assert called == phases == {used}
    assert review.startswith(SAME) is message
    assert (SAME in review) is message


def test_unusable_alternative_fails_the_story_naming_the_setting(tmp_path, monkeypatch):
    r, _ = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(), review_model_alternative="nope/x"
    )
    r.registry.seed_if_empty()
    _run(r)
    status, _verdict, _review, error, _notes = _state(r)
    # a failed story that already has work parks at the human gate
    assert status == StoryStatus.HUMAN_REVIEW
    assert "failed" in error and "review_model_alternative nope/x is not usable" in error


def test_stage_model_ref_holds_the_alternative_provider():
    from app.runner import _stage_model_ref

    story = Story(title="t", status=StoryStatus.AI_REVIEW, model="a/m", base_ref="x")
    settings = {"review_model": "b/m", "review_model_alternative": "c/n"}
    assert _stage_model_ref(story, settings) == "c/n"
    assert _stage_model_ref(story, {**settings, "review_model": "b/other"}) == "b/other"
    story.base_ref = None  # a spec review
    assert _stage_model_ref(story, settings) == "b/m"


# ---- CLI path in a worker pod ----------------------------------------------


def _result(text: str, subtype: str = "success") -> str:
    return json.dumps(
        {"type": "result", "subtype": subtype, "is_error": False, "result": text,
         "usage": {"input_tokens": 1, "output_tokens": 1}}
    )  # fmt: skip


class ScriptedKube(FakeKube):
    """Answers each exec by its script: CLI sessions from a queue, the changed
    tests and the mutations from `test_rc` / `mutation_rc`."""

    def __init__(self, sessions, *, test_rc=0, mutation_rc=1, **kw):
        super().__init__(**kw)
        self.sessions = list(sessions)
        self.test_rc, self.mutation_rc = test_rc, mutation_rc
        self.log: list[str] = []

    def exec(self, name, argv, stdin_bytes, on_output, timeout):
        script = argv[2] if argv[:2] == ["sh", "-c"] and len(argv) > 2 else ""
        if self.exec_error:
            raise self.exec_error
        self.execs.append((list(argv), stdin_bytes))
        if script == pods.HEADLESS_SCRIPT:
            self.log.append("session")
            rc, out = self.sessions.pop(0)
            return rc, out, ""
        if script == pods._MUTATE_SCRIPT:
            self.log.append("mutation")
            return self.mutation_rc, "tests ran\n", ""
        if "timeout --kill-after" in script:
            self.log.append("tests")
            return self.test_rc, "1 passed\n", ""
        return 0, "", ""


@pytest.fixture
def cluster(monkeypatch):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setattr(pods, "preflight", lambda image: None)
    pods._WARNED.clear()
    pods._FALLBACK_HELD.clear()
    yield
    pods._FALLBACK_HELD.clear()
    pods._LIVE.clear()
    pods.set_kube_factory(None)


def _pod_setup(tmp_path, monkeypatch, kube, gate=StoryGate.AUTO, **kw):
    r, wt = _setup(
        tmp_path, monkeypatch, run_executor="pod", worker_image="t1", gate=gate, **kw
    )
    monkeypatch.setattr(pods, "_kube_factory", lambda: kube)
    resolved = _resolved(r)
    monkeypatch.setattr(type(r), "_claude_code_target", lambda self, model: (resolved, TOKEN))

    async def no_local_cli(*a, **k):
        raise AssertionError("a local claude CLI was spawned")

    def no_local_run(*a, **k):
        raise AssertionError("a local test process was spawned")

    monkeypatch.setattr(cc, "run_cli_agent", no_local_cli)
    monkeypatch.setattr(procs.LocalExecutor, "run", no_local_run)
    with session_scope(r.engine) as db:
        db.get(Story, "s1").model = CLAUDE_MODEL
    return r, wt


def test_pod_review_runs_sessions_tests_and_mutations_in_the_pod(
    tmp_path, monkeypatch, cluster
):
    kube = ScriptedKube([(0, _result(REVIEW_A)), (0, _result("VERDICT: APPROVED"))], node="dev1")
    r, wt = _pod_setup(tmp_path, monkeypatch, kube, gate=StoryGate.HUMAN)
    before = _hashes(wt)
    _run(r)
    status, verdict, review, _e, _n = _state(r)
    assert (status, verdict) == (StoryStatus.HUMAN_REVIEW, "approved"), review
    assert kube.log == ["session", "tests", "mutation", "session"]
    assert kube.created  # the review used the story's worker pod
    session = next(s for a, s in kube.execs if a[2:3] == [pods.HEADLESS_SCRIPT])
    assert b"Read,Grep,Glob" in session and b"--disallowedTools" in session
    test_exec = next(
        a for a, _ in kube.execs
        if "timeout --kill-after" in a[2]
        and a[2] not in (pods._MUTATE_SCRIPT, pods.HEADLESS_SCRIPT)
    )
    assert "tests/test_calc.py" in test_exec[-1]
    mut_exec, mut_stdin = next(
        (a, s) for a, s in kube.execs if a[2:3] == [pods._MUTATE_SCRIPT]
    )
    assert mut_exec[5] == "calc.py" and mut_stdin == b"32\ndef add(a, b):\n    return a - b\n"
    assert "Mutation 1: **killed**" in review and "Changed tests: PASSED" in review
    assert _hashes(wt) == before


def test_slotless_review_runs_write_the_phase_notes_of_one_run(
    tmp_path, monkeypatch, cluster, fresh_pg_schema
):
    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "node-role/dev")

    def phases(r):
        return [n for n in _state(r)[4] if n.get("phase", "").startswith("code_review")]

    sessions = [(0, _result(REVIEW_A)), (0, _result("VERDICT: APPROVED"))]
    (tmp_path / "ref").mkdir()
    fresh_pg_schema()
    ref, _ = _pod_setup(
        tmp_path / "ref", monkeypatch, ScriptedKube(list(sessions), node="dev1")
    )
    _run(ref)
    expected = len(phases(ref))
    assert expected >= 2

    (tmp_path / "wait").mkdir()
    fresh_pg_schema()
    kube = ScriptedKube(list(sessions), phases=("Pending",), node=None)
    r, _ = _pod_setup(
        tmp_path / "wait", monkeypatch, kube,
        worker_fallback_parallel=0, worker_pending_limit_s=0,
    )
    for _ in range(3):
        with pytest.raises(_HeadlessRequeued):
            _run(r)
        assert phases(r) == []
        assert _state(r)[0] == StoryStatus.AI_REVIEW
        r._running.add("s1")
    kube.phases, kube.node = ["Running"], "dev1"
    _run(r)
    assert len(phases(r)) == expected
    with session_scope(r.engine) as db:
        waits = [
            n for n in db.exec(select(StoryNote)).all()
            if n.body.startswith("waiting: dev node full or absent")
        ]
    assert len(waits) == 1


def test_pod_session_timeout_and_max_turns_are_incomplete(tmp_path, monkeypatch, cluster):
    kube = ScriptedKube([(124, "")], node="dev1")
    r, _ = _pod_setup(tmp_path, monkeypatch, kube)
    _run(r)
    _incomplete(r, "timed out")
    assert kube.log == ["session"]  # no evidence phase after a dead session


def test_pod_max_turns_is_incomplete(tmp_path, monkeypatch, cluster):
    kube = ScriptedKube([(0, _result("", "error_max_turns"))], node="dev1")
    r, _ = _pod_setup(tmp_path, monkeypatch, kube)
    _run(r)
    _incomplete(r, "turn / tool-call cap")


def test_pod_mutation_timeout_is_incomplete(tmp_path, monkeypatch, cluster):
    kube = ScriptedKube(
        [(0, _result(REVIEW_A)), (0, _result("VERDICT: APPROVED"))], node="dev1", mutation_rc=124
    )
    r, _ = _pod_setup(tmp_path, monkeypatch, kube)
    _run(r)
    _incomplete(r, "timed out")


def test_pod_unavailable_waits_in_review_and_never_runs_locally(
    tmp_path, monkeypatch, cluster
):
    kube = ScriptedKube([], node="dev1")
    kube.exec_error = RuntimeError("api down")
    r, _ = _pod_setup(tmp_path, monkeypatch, kube)
    for _ in range(3):  # no cap, never incomplete
        with pytest.raises(_HeadlessRequeued):
            _run(r)
        status, verdict, _r, _e, notes = _state(r)
        assert (status, verdict) == (StoryStatus.AI_REVIEW, None)
        assert not any(n.get("review_pod_requeue") for n in notes)
        r._discard_run("s1")
        r._running.add("s1")
    with session_scope(r.engine) as db:
        (note,) = db.exec(
            select(StoryNote).where(
                StoryNote.story_id == "s1", StoryNote.body.startswith("waiting for a worker pod")
            )
        ).all()
        assert "api down" in note.body


# ---- the mutation exec script and the settings --------------------------------


@pytest.mark.skipif(
    not (shutil.which("setsid") and shutil.which("timeout")), reason="needs util-linux/coreutils"
)
@pytest.mark.parametrize(
    ("command", "rc"), [("grep -q 'a = 2' f.py", 0), ("grep -q 'a = 3' f.py", 1), ("sleep 5", 124)]
)
def test_mutation_script_writes_runs_and_restores(tmp_path, command, rc):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f.py").write_text("a = 1\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i")
    res = subprocess.run(
        ["sh", "-c", pods._MUTATE_SCRIPT, "_", str(repo), "f.py", command, "1", "1"],
        input=b"6\na = 2\n", capture_output=True, env={**os.environ, "HOME": str(tmp_path / "h")},
    )  # fmt: skip
    assert res.returncode == rc
    assert (repo / "f.py").read_text() == "a = 1\n"  # restored by the trap


def test_review_settings_ranges(client):
    body = client.get("/api/v1/settings").json()
    assert (
        body["review_max_tool_calls"],
        body["review_session_timeout_seconds"],
        body["review_test_budget_seconds"],
    ) == (40, 900, 600)
    ok = client.patch(
        "/api/v1/settings",
        json={"review_max_tool_calls": 5, "review_session_timeout_seconds": 3600,
              "review_test_budget_seconds": 60},
    )  # fmt: skip
    assert ok.status_code == 200 and ok.json()["review_max_tool_calls"] == 5
    for key, bad in (
        ("review_max_tool_calls", 4), ("review_max_tool_calls", 201),
        ("review_session_timeout_seconds", 59), ("review_session_timeout_seconds", 3601),
        ("review_test_budget_seconds", 59), ("review_test_budget_seconds", 3601),
    ):  # fmt: skip
        assert client.patch("/api/v1/settings", json={key: bad}).status_code == 422


# ---- caps, restore between mutations, runnable tests, missing pod -----------


def test_mixed_diff_never_hands_a_ts_test_to_pytest(tmp_path, monkeypatch):
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(), test_command="pytest")
    (wt / "web").mkdir()
    (wt / "web" / "calc.test.ts").write_text("test('x', () => {})\n")
    seen: list[str] = []

    def fake_run(self, command, stdin, env, timeout):
        seen.append(command)
        return 0, ""

    monkeypatch.setattr(procs.LocalExecutor, "run", fake_run)
    _run(r)
    assert seen and all("calc.test.ts" not in c for c in seen)
    assert "tests/test_calc.py" in seen[0]


def test_only_two_mutations_run_and_the_ledger_lists_two(tmp_path, monkeypatch):
    third = {**MUTATION, "line": 1, "original": "def add(a, b):", "replacement": "def add(b, a):"}
    second = {**MUTATION, "replacement": "    return a * b"}
    gw = ReviewGW(review_a="ok\n\n" + _block(MUTATION, second, third))
    r, _ = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    runs: list[str] = []
    orig = procs.LocalExecutor.run

    def spy(self, command, stdin, env, timeout):
        runs.append(command)
        return orig(self, command, stdin, env, timeout)

    monkeypatch.setattr(procs.LocalExecutor, "run", spy)
    _run(r)
    assert len(runs) == 3  # the changed-test baseline plus exactly two mutations
    review = _state(r)[2]
    assert "Mutation 1:" in review and "Mutation 2:" in review
    assert "Mutation 3:" not in review


def test_in_process_restores_the_scratch_file_between_mutations(tmp_path, monkeypatch):
    second = {**MUTATION, "replacement": "    return a * b"}
    gw = ReviewGW(review_a="ok\n\n" + _block(MUTATION, second))
    r, wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    contents: list[str] = []
    orig = procs.LocalExecutor.run

    def spy(self, command, stdin, env, timeout):
        contents.append((Path(self.cwd) / "calc.py").read_text())
        return orig(self, command, stdin, env, timeout)

    monkeypatch.setattr(procs.LocalExecutor, "run", spy)
    _run(r)
    assert _state(r)[1] == "approved"
    # changed-test baseline, mutation 1, mutation 2: each starts from the snapshot
    assert contents == [
        "def add(a, b):\n    return a + b\n",
        "def add(a, b):\n    return a - b\n",
        "def add(a, b):\n    return a * b\n",
    ]


def test_pod_mode_without_a_usable_executor_never_runs_locally(
    tmp_path, monkeypatch, cluster
):
    kube = ScriptedKube([], node="dev1")
    r, _ = _pod_setup(tmp_path, monkeypatch, kube)
    monkeypatch.delenv("FUBALA_WORKER_IMAGE_REPO")  # preflight fails: no executor
    for _ in range(2):
        with pytest.raises(_HeadlessRequeued):
            _run(r)
        assert _state(r)[0] == StoryStatus.AI_REVIEW
        r._discard_run("s1")
        r._running.add("s1")


def test_collectable_follows_the_runner_globs():
    c = review_evidence.collectable
    assert c("pytest -q", "tests/test_a.py") and c("pytest -q", "a_test.py")
    assert not c("pytest -q", "tests/a.test.ts") and not c("pytest -q", "tests/h.js")
    assert c("npx vitest run", "web/a.spec.jsx") and not c("npx vitest run", "tests/test_a.py")
    assert c("sh tools/test.sh", "tests/test_a.py") and c("sh tools/test.sh", "a.test.js")
    assert not c("sh tools/test.sh", "tests/h.js") and not c("sh tools/test.sh", "conftest.py")


def test_select_tests_maps_helpers_to_their_users(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text("run('drv.js')\n")
    (tmp_path / "tests" / "test_other.py").write_text("pass\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "test_x.py").write_text("drv.js\n")
    files = ["tests/drv.js", "tests/test_other.py"]
    assert review_evidence.select_tests("pytest", files, tmp_path) == [
        "tests/test_other.py", "tests/test_calc.py",
    ]
    assert review_evidence.select_tests("pytest", ["tests/drv.js"], tmp_path / "gone") == []


_SCRIPT = (
    'for a in "$@"; do case "$(basename "$a")" in test_*.py) ;; *) exit 5;; esac; done\n'
    f"exec {sys.executable} check.py\n"
)


def _script_setup(tmp_path, monkeypatch):
    r, wt = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(), test_command="sh tools/test.sh",
        gate=StoryGate.HUMAN,
    )
    (wt / "tools").mkdir()
    (wt / "tools" / "test.sh").write_text(_SCRIPT)
    return r, wt


def test_e3_shape_passes_only_collectable_files(tmp_path, monkeypatch):
    r, wt = _script_setup(tmp_path, monkeypatch)
    (wt / "tests" / "energy_headless.js").write_text("x\n")
    _run(r)
    _s, verdict, review, _e, _n = _state(r)
    # the reviewer's FILES OPENED line names the helper; the evidence must not
    evidence = review.split("## Review evidence", 1)[1]
    assert "Changed tests: PASSED" in review and "energy_headless.js" not in evidence
    assert "tests/test_calc.py" in review
    assert "Mutation 1: **killed**" in review and "Mutation refused" not in review
    assert verdict == "approved"


def test_helper_is_mapped_to_the_test_that_mentions_it(tmp_path, monkeypatch):
    r, wt = _script_setup(tmp_path, monkeypatch)
    (wt / "tests" / "test_calc.py").write_text("# uses drv.js\ndef test_add(): pass\n")
    (wt / "tests" / "drv.js").write_text("x\n")
    seen: list[str] = []
    orig = procs.LocalExecutor.run

    def spy(self, command, stdin, env, timeout):
        seen.append(command)
        return orig(self, command, stdin, env, timeout)

    monkeypatch.setattr(procs.LocalExecutor, "run", spy)
    _run(r)
    assert "tests/test_calc.py" in seen[0] and "drv.js" not in seen[0]
    assert "Changed tests: PASSED" in _state(r)[2]


def test_unreferenced_helper_falls_back_to_the_mutation_tests(tmp_path, monkeypatch):
    r, wt = _script_setup(tmp_path, monkeypatch)
    (wt / "tests" / "drv.js").write_text("x\n")
    monkeypatch.setattr(review_evidence, "changed_test_files", lambda diff: ["tests/drv.js"])
    _run(r)
    _s, verdict, review, _e, _n = _state(r)
    assert "Changed tests: PASSED" in review and "(tests from the MUTATIONS block)" in review
    assert "tests/test_calc.py" in review and "Mutation 1: **killed**" in review
    assert "Mutation refused" not in review


# ---- per-mutation budget, watchdog floor, pod re-sync ---------------------------


class _FakePodExecutor:
    """Stands in for a PodExecutor: counts syncs and can lose its pod on a
    chosen mutation (as `run_mutation` does after an ExecTimeout)."""

    is_pod = True

    def __init__(self, *, lose_pod_on=None, sleep_s=0.0):
        self.pod_name = None
        self.syncs = 0
        self.prepares = 0
        self.log: list[tuple] = []
        self.timeouts: list[float] = []
        self.lose_pod_on = lose_pod_on
        self.sleep_s = sleep_s
        self.mutations = 0

    def prepare(self):
        self.prepares += 1
        self.pod_name = self.pod_name or f"pod-{self.prepares}"

    def sync_workspace(self, worktree):
        self.syncs += 1
        self.log.append(("sync", self.pod_name))

    def run(self, command, cwd, env, timeout):
        self.log.append(("tests", self.pod_name))
        return 0, "ok"

    def run_mutation(self, path, data, command, timeout):
        self.mutations += 1
        self.timeouts.append(timeout)
        self.log.append(("mutation", self.pod_name))
        if self.mutations == self.lose_pod_on:
            self.pod_name = None
            return 124, "timed out"
        return 1, "failed"


def _two_mutations():
    return [
        (review_evidence.Mutation("calc.py", 2, "a + b", "a - b", ["tests/test_calc.py"]), b"x"),
        (review_evidence.Mutation("calc.py", 2, "a + b", "a * b", ["tests/test_calc.py"]), b"y"),
    ]


def _run_commands(r, wt, executor, *, budget=10.0, clock=None):
    ledger = review_evidence.Ledger(changed_tests=["tests/test_calc.py"])
    floors = []
    r._set_watchdog_floor = lambda sid, bound: floors.append(bound)
    r._review_commands(
        "s1", ledger, _two_mutations(), wt, str(wt), "pytest #", budget, executor
    )
    return ledger, floors


@pytest.mark.parametrize(("baseline", "expected"), [(30.0, 60.0), (2.0, 10.0)])
def test_mutation_timeout_is_max_of_budget_and_twice_the_baseline(
    tmp_path, monkeypatch, baseline, expected
):
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW())
    ticks = iter([100.0, 100.0 + baseline] + [1000.0] * 50)
    monkeypatch.setattr("app.runner.time.monotonic", lambda: next(ticks))
    ex = _FakePodExecutor()
    ledger, floors = _run_commands(r, wt, ex)
    assert ex.timeouts == [expected, expected]
    assert (ledger.baseline_s, ledger.mutation_timeout_s) == (baseline, expected)
    from app.runner import REVIEW_WATCHDOG_MARGIN_S

    assert REVIEW_WATCHDOG_MARGIN_S == 120.0
    assert floors == [baseline + len(_two_mutations()) * expected + 120.0]


def test_pod_one_sync_for_baseline_and_two_mutations(tmp_path, monkeypatch):
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW())
    ex = _FakePodExecutor()
    ledger, _ = _run_commands(r, wt, ex)
    assert ex.syncs == 1
    assert [m.status for m in ledger.mutations] == ["killed", "killed"]


def test_pod_deleted_after_mutation_timeout_resyncs_once(tmp_path, monkeypatch):
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW())
    logs = []
    monkeypatch.setattr(
        "app.runner.bus.publish",
        lambda topic, payload: logs.append(payload.get("text", "")),
    )
    ex = _FakePodExecutor(lose_pod_on=1)
    ledger, _ = _run_commands(r, wt, ex)
    assert ex.syncs == 2
    assert [m.status for m in ledger.mutations] == ["timeout", "killed"]
    assert ex.log[-2:] == [("sync", "pod-2"), ("mutation", "pod-2")]
    assert sum("pod replaced after mutation timeout; re-synced" in t for t in logs) == 1
    # one timeout among a killed mutation does not make the review incomplete
    ledger.mutations_block = True
    ledger.files_unopened = []
    verdict, cause = review_evidence.decide("approved", ledger, review_evidence.SessionFlags())
    assert (verdict, cause) == ("approved", None)
    assert "timeout - budget too small (10s per run, baseline" in review_evidence.render_section(
        ledger
    )


def test_all_mutations_timing_out_names_the_budget(tmp_path, monkeypatch):
    ledger = review_evidence.Ledger(
        test_run=review_evidence.TestRun("c", 0, ["t"], ""), mutations_block=True,
        baseline_s=5.0, mutation_timeout_s=10.0, files_unopened=[],
    )
    m = review_evidence.Mutation("a.py", 1, "x", "y")
    ledger.mutations = [review_evidence.MutationRun(m, "timeout", 124, "c", "")]
    verdict, cause = review_evidence.decide("approved", ledger, review_evidence.SessionFlags())
    assert verdict == "incomplete"
    assert "timed out: budget too small (10s per run, baseline 5s)" in cause


@pytest.mark.parametrize(
    ("files", "test", "command", "new", "candidates"),
    [
        (["backend/tests/x.py"], "tests/x.py", "pytest", "backend/tests/x.py", []),
        (["backend/tests/x.py"], "tests/x.py::test_a", "pytest",
         "backend/tests/x.py::test_a", []),
        (["backend/tests/x.py"], "backend/tests/x.py", "pytest", "backend/tests/x.py", []),
        (["backend/tests/x.py"], "tests/x.py", "cd backend && pytest", "tests/x.py", []),
        (["a/tests/x.py", "b/tests/x.py"], "tests/x.py", "pytest", None,
         ["a/tests/x.py", "b/tests/x.py"]),
        (["backend/src/x.py"], "src/x.py", "pytest", None, []),
    ],
    ids=["repaired", "node-id", "exists", "cd", "ambiguous", "not-a-test-file"],
)
def test_resolve_test_paths(tmp_path, files, test, command, new, candidates):
    for name in files:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    assert review_evidence.resolve_test_paths([test], tmp_path, command) == [
        review_evidence.TestPath(test, new, candidates)
    ]


class PathGW(ReviewGW):
    """Answers the test-path correction turn with `fix`."""

    def __init__(self, review_a: str, fix: str):
        super().__init__(review_a=review_a)
        self.fix = fix

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None, **kw):
        if messages[-1]["content"].startswith("=== CODE REVIEW TEST PATHS"):
            self.calls.append({"last": messages[-1]["content"], "tools": tools, "model": model})
            yield Delta(text=self.fix)
            return
        async for item in super().stream_chat(
            model=model, messages=messages, tools=tools, **kw
        ):
            yield item


def _path_review(tmp_path, monkeypatch, tests, base_files, fix="ok"):
    """(review text, correction requests) for two mutations naming `tests`."""
    mutations = [{**MUTATION, "tests": [t]} for t in tests]
    gw = PathGW("ok\n\n" + _block(*mutations), fix)
    r, _ = _setup(
        tmp_path, monkeypatch, gw=gw, with_tests=False, base_files=base_files,
        gate=StoryGate.HUMAN,
    )
    turns: list[tuple[str, bool]] = []
    review_turn = r._review_turn

    async def spy(story_id, messages, **kw):
        turns.append((kw["phase"], kw["tools_on"]))
        return await review_turn(story_id, messages, **kw)

    monkeypatch.setattr(r, "_review_turn", spy)
    _run(r)
    asked = [c for c in gw.calls if c["last"].startswith("=== CODE REVIEW TEST PATHS")]
    # the correction is its own turn, with tools, before the verdict
    assert [t for t in turns if t[0] == "code_review_nudge"] == (
        [("code_review_nudge", True)] if asked else []
    )
    return _state(r)[2], asked


def test_test_paths_without_the_package_folder_run_repaired_the_first_time(
    tmp_path, monkeypatch
):
    names = ["test_delivery_push.py", "test_pod_default_ref.py"]
    review, asked = _path_review(
        tmp_path, monkeypatch, [f"tests/{n}" for n in names],
        [f"backend/tests/{n}" for n in names],
    )
    assert not asked
    for n in names:
        assert f"check.py backend/tests/{n}`" in review
        assert f"Test path repaired: tests/{n} -> backend/tests/{n}" in review


@pytest.mark.parametrize(
    "fix", ["no block here", "MUTATIONS\n[]"], ids=["no-block", "empty-block"]
)
def test_an_ambiguous_test_path_is_asked_once_and_not_guessed(tmp_path, monkeypatch, fix):
    files = ["a/tests/test_x.py", "b/tests/test_x.py"]
    review, asked = _path_review(tmp_path, monkeypatch, ["tests/test_x.py"], files, fix)
    (request,) = asked
    both = "a/tests/test_x.py, b/tests/test_x.py"
    assert f"tests/test_x.py: matches several files: {both}" in request["last"]
    assert f"Test path wrong: tests/test_x.py matches 2 files: {both}" in review
    assert "check.py tests/test_x.py`" in review


def test_a_corrected_test_path_runs(tmp_path, monkeypatch):
    fix = _block({**MUTATION, "tests": ["backend/tests/test_real.py"]})
    review, asked = _path_review(
        tmp_path, monkeypatch, ["tests/test_gone.py"], ["backend/tests/test_real.py"], fix
    )
    (request,) = asked
    assert "tests/test_gone.py: no file matches" in request["last"]
    assert "check.py backend/tests/test_real.py`" in review
    assert "Test path wrong" not in review


# ---- in the cluster nothing of the review runs on the server pod ------------


def _forbid_local(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("ran on the server pod")

    monkeypatch.setattr(procs.LocalExecutor, "run", boom)
    monkeypatch.setattr(code_graph, "_exec", boom)


def _cluster_setup(tmp_path, monkeypatch, mode, **settings):
    monkeypatch.setenv("NODE_NAME", "stor01")
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW(), run_executor=mode, **settings)
    _forbid_local(monkeypatch)
    return r, wt


def _fake_executor(r):
    ex = _FakePodExecutor()
    ex.mode, ex.disabled, ex.settings = "verify", False, {}
    ex.commands = []
    inner = ex.run

    def run(command, cwd, env, timeout):
        ex.commands.append(command)
        return inner(command, cwd, env, timeout)

    ex.run = run
    r._executors["s1"] = ex
    r._gated.add("s1")
    return ex


@pytest.mark.parametrize("mode", ["pod", "verify"])
def test_cluster_review_tests_and_mutations_go_to_the_pod(tmp_path, monkeypatch, mode):
    r, _ = _cluster_setup(tmp_path, monkeypatch, mode)
    ex = _fake_executor(r)
    _run(r)
    assert [e[0] for e in ex.log if e[0] != "sync"] == ["tests", "mutation"]
    assert ex.commands and "tests/test_calc.py" in ex.commands[0]
    assert ex.mutations == 1


@pytest.mark.parametrize("mode", ["pod", "verify"])
def test_cluster_review_graph_build_goes_through_the_pod(tmp_path, monkeypatch, mode):
    r, _ = _cluster_setup(tmp_path, monkeypatch, mode)
    with session_scope(r.engine) as db:
        db.get(Project, "p1").code_graph_enabled = True
    ex = _fake_executor(r)
    _run(r)
    builds = [c for c in ex.commands if "code-review-graph build" in c]
    assert len(builds) == 1 and "--base" in builds[0]


@pytest.mark.parametrize(
    "rc, reason",
    [
        (0, "impact report missing: no report found in 2 characters of pod output"),
        (11, "impact report missing: the build step failed or timed out in the pod"),
    ],
)
def test_cluster_review_missing_impact_report_says_why(tmp_path, monkeypatch, rc, reason):
    r, _ = _cluster_setup(tmp_path, monkeypatch, "pod")
    with session_scope(r.engine) as db:
        db.get(Project, "p1").code_graph_enabled = True
    ex = _fake_executor(r)
    inner = ex.run

    def run(command, cwd, env, timeout):
        if "code-review-graph build" in command:
            return rc, "ok"
        return inner(command, cwd, env, timeout)

    ex.run = run
    prompts: list[str] = []
    stream = r.gateway.stream_chat

    def capture(*, messages, **kw):
        prompts.append(messages[1]["content"])
        return stream(messages=messages, **kw)

    r.gateway.stream_chat = capture
    _run(r)
    status, verdict, _review, _err, notes = _state(r)
    assert status != StoryStatus.AI_REVIEW and verdict
    [note] = [n for n in notes if n.get("impact_report")]
    assert note["reason"] == note["content"] == reason
    assert note["available"] is False and note["feedback"] is False
    prompts = [p for p in prompts if p.startswith("=== CODE REVIEW REQUEST")]
    assert prompts and all(f"## Impact report\n{reason}" in p for p in prompts)


def test_cluster_review_pod_pending_past_the_limit_waits(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DEV_NODE_LABEL", "node-role/dev")
    kube = FakeKube(phases=("Pending",), node=None)
    monkeypatch.setattr(pods, "_kube_factory", lambda: kube)
    monkeypatch.setattr(pods, "preflight", lambda image: None)
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    r, _ = _cluster_setup(
        tmp_path, monkeypatch, "verify", worker_image="t1",
        worker_fallback_parallel=0, worker_pending_limit_s=0,
    )
    with pytest.raises(_HeadlessRequeued):
        _run(r)
    status, _v, _r, _e, notes = _state(r)
    assert status == StoryStatus.AI_REVIEW
    assert any(str(n.get("note", "")).startswith("waiting: ") for n in notes)
    assert not kube.execs


def test_cluster_verify_mode_disabled_executor_requeues(tmp_path, monkeypatch):
    r, _ = _cluster_setup(tmp_path, monkeypatch, "verify")
    ex = _fake_executor(r)
    ex.disabled = True
    with pytest.raises(_HeadlessRequeued):
        _run(r)
    assert _state(r)[0] == StoryStatus.QUEUED
    assert not ex.log


# ---- frontend: vitest for changed frontend tests and .ts/.tsx mutations -----

FRONT_MUTATION = {
    "path": "frontend/src/x.ts",
    "line": 1,
    "original": "export const one = 1",
    "replacement": "export const one = 2",
}


def _frontend_setup(tmp_path, monkeypatch, *, mutations=(FRONT_MUTATION,), test=True, **kw):
    """A review whose diff touches frontend/ (package.json present); the
    executor is faked (no npm): vitest fails when x.ts is mutated."""
    kw.setdefault("with_tests", False)
    r, wt = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(review_a="ok\n\n" + _block(*mutations)),
        test_command="pytest", gate=StoryGate.HUMAN, **kw,
    )
    (wt / "frontend" / "src").mkdir(parents=True)
    (wt / "frontend" / "package.json").write_text("{}\n")
    (wt / "frontend" / "src" / "x.ts").write_text("export const one = 1\n")
    if test:
        (wt / "frontend" / "src" / "x.test.ts").write_text("test('x', () => {})\n")
    seen: list[str] = []
    ledgers: list[review_evidence.Ledger] = []
    decide = review_evidence.decide

    def fake_run(self, command, stdin, env, timeout):
        seen.append(command)
        if "vitest" not in command:
            return 5, "backend red"
        mutated = "one = 2" in (Path(self.cwd) / "frontend" / "src" / "x.ts").read_text()
        return (1 if mutated else 0), "vitest out"

    def spy(verdict, ledger, flags, reason=None):
        ledgers.append(ledger)
        return decide(verdict, ledger, flags, reason)

    monkeypatch.setattr(procs.LocalExecutor, "run", fake_run)
    monkeypatch.setattr(review_evidence, "decide", spy)
    return r, wt, seen, ledgers


def test_frontend_helpers(tmp_path):
    ev = review_evidence
    assert ev.is_frontend_test("frontend/src/x.test.ts")
    assert ev.is_frontend_test("frontend/src/a/B.test.tsx")
    assert not ev.is_frontend_test("web/x.test.ts") and not ev.is_frontend_test("frontend/x.ts")
    assert ev.is_frontend_source("frontend/src/x.ts") and ev.is_frontend_source("frontend/B.tsx")
    assert not ev.is_frontend_source("frontend/src/x.test.ts")
    assert not ev.is_frontend_source("src/x.ts") and not ev.is_frontend_source("frontend/a.py")
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "frontend" / "src" / "B.test.tsx").write_text("x\n")
    changed = ["frontend/src/other.test.ts"]
    assert ev.related_frontend_tests("frontend/src/B.tsx", changed, tmp_path) == [
        "frontend/src/B.test.tsx"
    ]
    assert ev.related_frontend_tests("frontend/src/c.ts", changed, tmp_path) == changed
    assert ev.related_frontend_tests("frontend/src/c.ts", [], tmp_path) == []
    assert ev.frontend_command(["frontend/src/x.test.ts", "frontend/src/a b.test.tsx"]) == (
        "cd frontend && { test -d node_modules || npm ci --prefer-offline; } "
        "&& npx vitest run src/x.test.ts 'src/a b.test.tsx'"
    )
    assert ev.frontend_command(["frontend/src/x.test.ts"], True) == (
        "cd frontend && npm ci --prefer-offline && npx vitest run src/x.test.ts"
    )


def test_decide_and_render_with_a_frontend_run():
    flags = review_evidence.SessionFlags()
    front = lambda rc: review_evidence.TestRun("cd frontend && npx vitest run", rc, [], "out")  # noqa: E731
    decide = review_evidence.decide
    assert decide("approved", _ledger(test_run=None, frontend_test_run=front(0)), flags) == (
        "approved", None,
    )
    assert decide("approved", _ledger(frontend_test_run=front(0)), flags) == ("approved", None)
    assert decide("approved", _ledger(frontend_test_run=front(1)), flags) == (
        "incomplete", "approved while the changed tests fail",
    )
    assert decide("approved", _ledger(frontend_test_run=front(124)), flags) == (
        "incomplete", "a test or mutation run timed out",
    )
    for rc, state in ((0, "PASSED"), (1, "FAILED (rc 1)"), (124, "TIMED OUT")):
        section = review_evidence.render_section(
            _ledger(test_run=None, frontend_test_run=front(rc))
        )
        assert "- Changed tests: not run (no changed test files)" in section
        assert f"- Frontend changed tests: {state} - `cd frontend && npx vitest run`" in section
    assert "Frontend changed tests" not in review_evidence.render_section(_ledger())


def test_changed_frontend_test_runs_vitest_and_the_mutation_is_killed(tmp_path, monkeypatch):
    r, _wt, seen, ledgers = _frontend_setup(tmp_path, monkeypatch)
    _run(r)
    _s, verdict, review, _e, _n = _state(r)
    assert len(seen) == 2 and all("npx vitest run src/x.test.ts" in c for c in seen)
    assert all("pytest" not in c for c in seen)
    assert ledgers[-1].test_run is None and ledgers[-1].frontend_test_run.passed
    assert ledgers[-1].frontend_tests == ["frontend/src/x.test.ts"]
    assert (ledgers[-1].changed_tests, ledgers[-1].raw_changed_tests) == ([], [])
    assert "Frontend changed tests: PASSED" in review and "vitest out" in review
    assert "Changed tests: not run (no changed test files)" in review
    assert "Mutation 1: **killed** (rc 1)" in review
    assert verdict == "approved"


def test_frontend_mutation_that_changes_nothing_survives(tmp_path, monkeypatch):
    survivor = {**FRONT_MUTATION, "replacement": "export const one = 1 "}
    r, _wt, seen, ledgers = _frontend_setup(tmp_path, monkeypatch, mutations=(survivor,))
    _run(r)
    assert "Mutation 1: **survived** (rc 0)" in _state(r)[2]
    assert all("pytest" not in c for c in seen) and ledgers[-1].test_run is None


def test_frontend_mutation_without_a_frontend_test_is_skipped(tmp_path, monkeypatch):
    r, _wt, seen, ledgers = _frontend_setup(tmp_path, monkeypatch, test=False)
    _run(r)
    assert seen == []  # no vitest and no pytest
    assert ledgers[-1].test_run is None and ledgers[-1].frontend_test_run is None
    assert "Mutation skipped: `frontend/src/x.ts:1` no frontend test files to run" in _state(r)[2]
    _s, verdict, _r, _e, notes = _state(r)
    assert verdict == "incomplete" and any(
        n.get("review_incomplete")
        and "mutations skipped: no frontend test files to run" in n["reason"]
        for n in notes
    )


@pytest.mark.parametrize("rc", [2, 3, 4, 5, 127])
def test_frontend_mutation_that_did_not_run_has_no_pytest_wording(tmp_path, monkeypatch, rc):
    r, _wt, _seen, _ledgers = _frontend_setup(tmp_path, monkeypatch)
    vitest = procs.LocalExecutor.run

    def fake_run(self, command, stdin, env, timeout):
        code, out = vitest(self, command, stdin, env, timeout)
        return (rc if code else 0), out  # non-zero only on the mutated file

    monkeypatch.setattr(procs.LocalExecutor, "run", fake_run)
    _run(r)
    _s, verdict, review, _e, notes = _state(r)
    wording = f"the frontend test command stopped with exit code {rc}, which is not a test failure"
    assert f"**not run** ({wording})" in review
    assert verdict == "incomplete" and any(
        n.get("review_incomplete") and f"no mutation ran: {wording}" in n["reason"]
        for n in notes
    )
    for phrase in ("collection error", "internal error", "usage error", "no tests collected"):
        assert phrase not in review and all(phrase not in str(n) for n in notes)


def test_red_backend_baseline_does_not_skip_the_frontend_mutation(tmp_path, monkeypatch):
    r, _wt, seen, ledgers = _frontend_setup(
        tmp_path, monkeypatch, mutations=(MUTATION, FRONT_MUTATION), with_tests=True
    )
    _run(r)
    review = _state(r)[2]
    assert seen[0] == "pytest tests/test_calc.py" and len(seen) == 3
    assert all("vitest" in c and "pytest" not in c for c in seen[1:])
    assert "Mutation skipped: `calc.py:2` the changed-test baseline failed (rc 5)" in review
    assert "Mutation 1: **killed** (rc 1) `frontend/src/x.ts:1`" in review
    assert ledgers[-1].test_run.rc == 5 and ledgers[-1].frontend_test_run.passed


def test_red_frontend_baseline_skips_only_frontend_mutations(tmp_path, monkeypatch):
    r, wt = _setup(tmp_path, monkeypatch, gw=ReviewGW())
    back, front = _two_mutations()[0], (
        review_evidence.Mutation("frontend/src/x.ts", 1, "a", "b"), b"z"
    )
    ex = _FakePodExecutor()
    ex.run = lambda command, cwd, env, timeout: (1 if "vitest" in command else 0, "")
    ledger = review_evidence.Ledger(
        changed_tests=["tests/test_calc.py"], frontend_tests=["frontend/src/x.test.ts"],
        frontend_lock_changed=True,
    )
    r._set_watchdog_floor = lambda sid, bound: None
    r._review_commands("s1", ledger, [back, front], wt, str(wt), "pytest #", 10.0, ex, True)
    assert ledger.test_run.passed and ledger.frontend_test_run.rc == 1
    assert ledger.frontend_test_run.command == (
        "cd frontend && npm ci --prefer-offline && npx vitest run src/x.test.ts"
    )
    assert [m.mutation.path for m in ledger.mutations] == ["calc.py"]
    assert ledger.skipped == [(front[0], "the frontend changed-test baseline failed (rc 1)")]


def _split(text: str) -> str:
    return two_part_stream(text[:7], text[7:])


@pytest.mark.parametrize("in_pod", [False, True], ids=["local", "pod"])
def test_cli_review_over_two_messages_is_joined(tmp_path, monkeypatch, cluster, in_pod):
    outs = [_split(REVIEW_A), _split("Fine.\n\nVERDICT: APPROVED")]
    if in_pod:
        kube = ScriptedKube([(0, o) for o in outs], node="dev1")
        r, _wt = _pod_setup(tmp_path, monkeypatch, kube, gate=StoryGate.HUMAN)
    else:
        r, _wt = _setup(tmp_path, monkeypatch, gate=StoryGate.HUMAN)
        resolved = _resolved(r)
        monkeypatch.setattr(type(r), "_claude_code_target", lambda self, m: (resolved, TOKEN))

        async def spawn(argv, **kw):
            return 0, outs.pop(0).encode(), b""

        monkeypatch.setattr(cc, "_spawn", spawn)
    _run(r)
    status, verdict, review, _e, _n = _state(r)
    assert (status, verdict) == (StoryStatus.HUMAN_REVIEW, "approved"), review
    assert "Looks right." in review and "Fine.\n\nVERDICT: APPROVED" in review


def test_an_incomplete_code_review_fails_and_stores_no_review(tmp_path, monkeypatch, cluster):
    cut = stream_of(result="VERDICT: APPROVED", stop_reason="max_tokens")
    kube = ScriptedKube([(0, cut)], node="dev1")
    r, _wt = _pod_setup(tmp_path, monkeypatch, kube)
    with pytest.raises(OutputLimitError) as e:
        _run(r)
    r._handle_gateway_error("s1", e.value)  # what _run_coder does with it
    status, verdict, review, error, _n = _state(r)
    assert (status, verdict, review) == (StoryStatus.HUMAN_REVIEW, None, "")
    assert error == (
        "failed with unmerged work: answer over the output limit (CLI default, "
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS, no Fubala setting)"
    )


# ---- the changed tests do not fit the budget ----------------------------------


def test_the_review_command_takes_the_verify_commands_xdist_flags(tmp_path, monkeypatch):
    r, _ = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(), test_command="pytest -q",
        verify_command="pytest -q -n auto",
    )
    seen = []

    def spy(story_id, ledger, valid, worktree, project_root, test_command, *args, **kw):
        seen.append(test_command)

    r._review_commands = spy
    _run(r)
    assert seen == ["pytest -q -n auto --maxprocesses=4"]


def test_a_timed_out_full_run_falls_back_to_the_named_files(tmp_path, monkeypatch):
    # exits 124, as a timeout does, whenever the slow file is among the tests
    command = f"{sys.executable} check.py"
    untargeted = {**MUTATION, "line": 1, "original": "def add(a, b):",
                  "replacement": "def add(b, a):", "tests": []}
    gw = ReviewGW(
        review_a=CHECKLIST
        + "FILES OPENED: calc.py, check.py, tests/test_calc.py, tests/test_slow.py\n\n"
        + _block(MUTATION, untargeted)
    )
    r, wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    (wt / "check.py").write_text(
        "import sys\n"
        "if 'tests/test_slow.py' in sys.argv: sys.exit(124)\n"
        "sys.exit(0 if 'return a + b' in open('calc.py').read() else 1)\n"
    )
    (wt / "tests" / "test_slow.py").write_text("def test_slow(): pass\n")
    _run(r)
    _status, verdict, review, _e, _n = _state(r)
    assert verdict == "approved", review
    assert "Only the test files the mutations name ran" in review
    assert "not run: tests/test_slow.py" in review
    basis = next(ln for ln in review.splitlines() if ln.startswith("Basis:"))
    assert "timed out" in basis and "tests/test_slow.py" in basis
    assert f"Changed tests: PASSED - `{command} tests/test_calc.py`" in review
    # the mutation without tests of its own ran the named files, not all
    assert f"tests: `{command} tests/test_calc.py tests/test_slow.py`" not in review
    assert review.count(f"tests: `{command} tests/test_calc.py`") == 2


# ---- short runs in the test pool ---------------------------------------------


@pytest.mark.parametrize(
    ("with_tests", "short"), [(True, True), (False, False)],
    ids=["changed-tests", "full-suite-mutation"],
)
def test_the_evidence_run_asks_for_a_short_slot_only_with_named_files(
    tmp_path, monkeypatch, with_tests, short
):
    mutation = {**MUTATION, "tests": []}
    r, _ = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(review_a="ok\n\n" + _block(mutation)),
        with_tests=with_tests, gate=StoryGate.HUMAN,
    )
    seen: list[bool] = []
    orig = r._test_pool.acquire

    async def spy(story_id, **kw) -> None:
        seen.append(kw["short"])
        await orig(story_id, **kw)

    monkeypatch.setattr(r._test_pool, "acquire", spy)
    _run(r)
    assert seen == [short]
