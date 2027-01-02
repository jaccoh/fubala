"""Notes Fubala writes about its own work are never read as reject reasons."""

import ast
import functools
import json
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app import runner, train, unblock
from app.models import Story, StoryEvent, StoryStatus

APP = Path(__file__).resolve().parent.parent / "app"

# sink name -> position of the note argument
_SINKS = {"_record_note": 2, "_bounce": 3, "_note_members": 2, "_conflict_marker": 1}


def _called(node: ast.Call) -> str:
    return getattr(node.func, "id", getattr(node.func, "attr", ""))


def _is_note(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == "note"


def _payload(call: ast.Call) -> ast.AST | None:
    name = _called(call)
    if name in _SINKS:
        index = _SINKS[name]
        return call.args[index] if len(call.args) > index else None
    if name == "StoryEvent":
        kwargs = {k.arg: k.value for k in call.keywords}
        return kwargs.get("data") if _is_note(kwargs.get("kind")) else None
    if name in ("record_event", "_commit_and_publish"):
        for i, arg in enumerate(call.args[:-1]):
            if _is_note(arg):
                return call.args[i + 1]
    return None


def _items(node: ast.Dict, scope: ast.AST) -> dict[str, ast.AST]:
    items: dict[str, ast.AST] = {}
    for key, value in zip(node.keys, node.values, strict=True):
        if key is None:  # a ** splat
            for inner in _dicts(value, scope):
                items.update(inner)
        elif isinstance(key, ast.Constant):
            items[key.value] = value
    return items


def _dicts(node: ast.AST, scope: ast.AST) -> list[dict[str, ast.AST]]:
    """The note shapes an expression can stand for, each as key -> value."""
    if isinstance(node, ast.Dict):
        return [_items(node, scope)]
    if isinstance(node, ast.Call):  # json.dumps(x), with_actor_role(x, request)
        return [d for arg in node.args for d in _dicts(arg, scope)]
    if isinstance(node, ast.IfExp):
        return _dicts(node.body, scope) + _dicts(node.orelse, scope)
    if not isinstance(node, ast.Name):
        return []
    shapes: list[dict[str, ast.AST]] = []
    added: dict[str, ast.AST] = {}
    for stmt in ast.walk(scope):
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == node.id:
                    shapes += _dicts(stmt.value, scope)
                elif (
                    isinstance(target, ast.Subscript)
                    and getattr(target.value, "id", None) == node.id
                    and isinstance(target.slice, ast.Constant)
                ):
                    added[target.slice.value] = stmt.value
        elif (
            isinstance(stmt, ast.Call)
            and _called(stmt) == "update"
            and getattr(getattr(stmt.func, "value", None), "id", None) == node.id
        ):
            for arg in stmt.args:
                if isinstance(arg, ast.Dict):
                    added.update(_items(arg, scope))
            added.update({k.arg: k.value for k in stmt.keywords if k.arg})
    return [{**shape, **added} for shape in shapes or ([{}] if added else [])]


def scan(source: str, name: str) -> list[tuple[tuple[str, str, str], dict]]:
    """Every note with a `reason`: ((file, function, reason source), keys)."""
    found = []

    def visit(node: ast.AST, func: str, scope: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func, scope = node.name, node
        if isinstance(node, ast.Call):
            payload = _payload(node)
            for items in _dicts(payload, scope) if payload is not None else []:
                if "reason" in items:
                    reason = ast.get_source_segment(source, items["reason"])
                    found.append(((name, func, " ".join(reason.split())), items))
        for child in ast.iter_child_nodes(node):
            visit(child, func, scope)

    tree = ast.parse(source)
    visit(tree, "", tree)
    return found


@functools.cache
def _scan_app() -> list[tuple[tuple[str, str, str], dict]]:
    return [
        hit
        for path in sorted(APP.rglob("*.py"))
        for hit in scan(path.read_text(), path.relative_to(APP).as_posix())
    ]


def _unmarked(items: dict) -> bool:
    by = items.get("by")
    human = by is not None and not (
        isinstance(by, ast.Constant) and isinstance(by.value, str)
    )
    return "feedback" not in items and "kind" not in items and not human



# ---- the guard ---------------------------------------------------------------

_BUDGET = "written before spec_approved, which cuts it off"
_REJECT = "a reason the coder must act on"
_CI = "a real CI failure of this member"
# (file, function, reason source): why this unmarked note is no bookkeeping
_ALLOWED = {
    ("runner.py", "_apply_spec_budget", '"budget already set"'): _BUDGET,
    ("runner.py", "_apply_spec_budget", "story.proposed_max_tool_calls_reason"): _BUDGET,
    (
        "runner.py",
        "_apply_budget_proposal",
        'f"budget proposal ignored (needs {_BUDGET_MIN}..{_BUDGET_MAX} " '
        'f"and a reason): {reason}"',
    ): _BUDGET,
    (
        "runner.py",
        "_apply_tier_assessment",
        '"tier assessment missing or malformed; tier unchanged"',
    ): _BUDGET,
    (
        "runner.py",
        "_apply_tier_assessment",
        'f"spec assessed tier {assessed} (claimed {old}): {reason}; " "tier unchanged"',
    ): _BUDGET,
    (
        "runner.py",
        "_apply_tier_assessment",
        'f"spec raise to tier {assessed} not applied: {missing}; " '
        'f"model reason: {reason}; tier unchanged"',
    ): _BUDGET,
    (
        "runner.py",
        "_park_conflict_round",
        "_conflict_note_text(files, landed_ids, mode, error)",
    ): "a parked conflict the coder may need",
    ("runner.py", "_execute_story", "violation"): "vendored guard violation",
    ("runner.py", "_run_code_review", '"coder produced no changes; requeued"'): _REJECT,
    ("runner.py", "_run_code_review", "park_text"): _REJECT,
    ("runner.py", "_run_code_review", 'reason or "rejected by code reviewer"'): _REJECT,
    ("runner.py", "_run_code_review", "reason_text"): _REJECT,
    (
        "runner.py",
        "_run_ai_review",
        'f"spec rejected {rejects} times by AI review: " f"{note_reason}"',
    ): "the spec writer reads it",
    ("runner.py", "_run_ai_review", "note_reason"): "the spec writer reads it",
    ("train.py", "_bounce_code_member", '"CI code failure"'): _CI,
    ("train.py", "_flush", "detail"): "a merge conflict of this member",
    ("train.py", "_split", '"tests failed in CI"'): _CI,
    (
        "train.py",
        "_split",
        'f"merge train batch {batch.id} failed CI twice: {failure}"',
    ): _CI,
}


def _unmarked_app_notes() -> set[tuple[str, str, str]]:
    return {key for key, items in _scan_app() if _unmarked(items)}


def test_every_note_with_a_reason_is_marked_or_listed():
    found = _unmarked_app_notes()
    assert sorted(found - set(_ALLOWED)) == []
    assert sorted(set(_ALLOWED) - found) == [], "stale allow list entries"


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    record_event(db, s, 'note', {'reason': 'r'})",
        "def f():\n    data = {'reason': 'r'}\n    _record_note(db, s, data)",
        "def f():\n    data = {}\n    data['reason'] = 'r'\n    _bounce(db, s, m, data)",
        "def f():\n    data = {'a': 1}\n    data.update(reason='r')\n"
        "    self._conflict_marker(s, data)",
        "def f():\n    record_event(db, s, 'note', {'reason': 'r', 'by': 'fubala'})",
        "def f():\n    db.add(StoryEvent(kind='note', data=json.dumps({'reason': 'r'})))",
        "def f():\n    _commit_and_publish(db, s, 'note', with_actor_role({'reason': 'r'}, q))",
        "def f():\n    _note_members(db, b, {'reason': 'r'})",
    ],
)
def test_the_note_scan_catches(source):
    assert [key for key, items in scan(source, "x.py") if _unmarked(items)]


# ---- the writers -------------------------------------------------------------

_TRAIN = {"merge_train": True, "train_batch_id": "b1"}
_PUSH = {"delivery": "push", **_TRAIN}


def _site(file, func, text, old, *, nth=0, of=1):
    return pytest.param(file, func, text, nth, of, old, id=f"{func}-{text[:30]}-{nth}")


_R = "runner.py"
_S = "routers/stories.py"
_T = "train.py"
_WRITERS = [
    _site(_R, "_note_update_branch_unsupported", "update_branch is not supported",
          {"unsupported_op": "update_branch", "reason": "r"}),
    _site(_R, "_land_infra_retry", "CI pod timeout", {"infra_retry": True, "reason": "r"}),
    _site(_R, "_land_paused", "landing_pause_reason", {"land_paused": True, "reason": "r"}),
    _site(_R, "start_conflict_round", "no more automatic",
          {"reason": "no more automatic conflict rounds (3 used)", "by": "fubala"}),
    _site(_R, "_watch_one_landing", "moved during land",
          {"delivery": "push", "re_land_race": True, "reason": "r"}),
    _site(_R, "_watch_one_landing", "_CI_PR_NOTE", {"ci_pr_green": True, "reason": "r"}),
    _site(_R, "_watch_one_landing", "land run green",
          {"re_land_race": True, "re_land_green": True, "reason": "r"}),
    _site(_R, "_resume_approving", "approve resume skipped", {"reason": "r"}),
    _site(_R, "_resume_approving", "msg", {"reason": "resumed approve failed"}),
    _site(_R, "_give_up_approve", "gave up after", {"reason": "r"}),
    _site(_R, "_tick", "reason", {"routed": "m", "replaced": "n", "reason": "r"}, of=2),
    _site(_R, "_tick", "reason", {"routing_error": "e", "model": "m", "reason": "r"},
          nth=1, of=2),
    _site(_R, "_park_landing_orphans", "reason", {"reason": "r", "by": "fubala"}),
    _site(_R, "_hold_conflict_round", "reason",
          {"conflict_round_pod_wait": "r", "reason": "r", "by": "fubala"}),
    _site(_R, "_wait_for_old_run", "did not end", {"reason": "r", "by": "fubala"}),
    _site(_R, "_conflict_round", "mode, None",
          {"reason": "c -> re-landing", "conflict_round": True, "outcome": "re-landing",
           "by": "fubala"}),
    _site(_R, "_conflict_round", "land failed",
          {"reason": "conflict round land failed: x", "by": "fubala"}),
    _site(_R, "_run_code_review", "worktree HEAD is on",
          {"branch_off_story_branch": True, "reason": "r", "by": "code-reviewer"}),
    _site(_R, "_run_code_review", "scope pass produced",
          {"reason": "scope pass produced no verdict", "by": "code-reviewer"}),
    _site(_R, "_run_code_review", "code review produced",
          {"reason": "code review produced no verdict", "by": "code-reviewer"}),
    _site(_R, "_run_code_review", "code review incomplete",
          {"review_incomplete": True, "reason": "r", "by": "code-reviewer"}),
    _site(_R, "_maybe_auto_code_gate", "auto code gate land failed",
          {"reason": "auto code gate land failed: x"}),
    _site(_S, "_land_executed_story", "verify override approved",
          {"reason": "verify override approved: flaky", "by": "coordinator"}),
    _site(_S, "_deliver_push_inner", "adopted the worktree HEAD",
          {"adopted_worktree_head": True, "reason": "r"}),
    _site(_S, "_update_branch_and_reland", "retry_land: ",
          {"retry_land": True, "reason": "r"}),
    _site(_S, "unland_story", "no pull request",
          {"unland": True, "by": "u", "reason": "no pull request"}),
    _site("routers/projects.py", "resume_landing", "payload.reason",
          {"land_pause_cleared": True, "by": "u", "reason": "r"}),
    _site("schedules.py", "_fire", "firing.reason", {"schedule": "s", "reason": "r"}),
    _site("unblock.py", "_resume", "note", {"reason": "resumed: dependency d done"}),
    _site(_T, "_retire", "retiring batch", {**_TRAIN, "reason": "r"}),
    _site(_T, "_fail_batch", "reason", {**_PUSH, "reason": "r"}),
    _site(_T, "_heal_orphans", "reason", {**_PUSH, "reason": "r"}),
    _site(_T, "_flush", "left landing before", {**_PUSH, "dropped": True, "reason": "r"}),
    _site(_T, "_flush", "error", {**_PUSH, "reason": "r"}),
    _site(_T, "_flush", "joined batch", {**_TRAIN, "moved_from": "b0", "reason": "r"}),
    _site(_T, "_flush", "opened {pr_url}", {**_PUSH, "pr_url": "u", "reason": "r"}),
    _site(_T, "_land_batch", "in_base", {**_PUSH, "pr_url": "u", "reason": "r"}),
    _site(_T, "_land_batch", "merged: ", {**_PUSH, "merged": True, "reason": "r"}),
    _site(_T, "_split", "merge train bisect",
          {**_PUSH, "parent_batch_id": "b0", "failed_tests": [], "reason": "r"}),
    _site(_T, "_re_run", "_RE_RUN_NOTE",
          {**_PUSH, "re_run": True, "ci_failure": "f", "reason": "r"}),
    _site(_T, "_infra_retry", "infra retry cap (",
          {**_PUSH, "infra_retry_cap": 3, "ci_failure": "f", "reason": "r"}),
    _site(_T, "_infra_retry", "retrying as",
          {**_PUSH, "infra_retry": 1, "infra_retry_cap": 3, "reason": "r"}),
    _site(_T, "_judge", "closed without merging", {**_PUSH, "reason": "r"}),
    _site(_T, "unland", "land cancelled",
          {**_PUSH, "unland": True, "by": "u", "reason": "r"}, of=2),
    _site(_T, "unland", "land cancelled",
          {**_PUSH, "pr_url": "u", "unland": True, "by": "u", "reason": "r"}, nth=1, of=2),
    _site(_T, "_set_pause", "reason",
          {**_TRAIN, "train_paused": True, "by": "u", "reason": "r"}),
    _site(_T, "bounce_member", "bounced by",
          {**_TRAIN, "parent_batch_id": "b0", "by": "u", "reason": "r"}),
    _site(_T, "_merge_batch", "force_reason",
          {**_TRAIN, "by": "u", "force_merge_refused": True, "reason": "r"}, of=2),
    _site(_T, "_merge_batch", "force_reason",
          {**_TRAIN, "by": "u", "force_merge": True, "reason": "r"}, nth=1, of=2),
]


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'notes.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Story(id="s1", title="s", status=StoryStatus.LANDING))
        session.commit()
        yield session
    engine.dispose()


def _add(db, data, kind="note"):
    db.add(StoryEvent(story_id="s1", kind=kind, data=json.dumps(data)))
    db.commit()


def _read(db):
    return (
        runner._code_gate_reasons(db, "s1"),
        runner._coder_feedback(db, "s1"),
        [f.reason for f in runner.StoryRunner._reject_feedback(None, db, "s1")],
    )


@pytest.mark.parametrize(("file", "func", "text", "nth", "of", "old"), _WRITERS)
def test_writer_is_not_feedback(db, file, func, text, nth, of, old):
    # a note reaching two sinks through one variable is listed once
    sites = {
        (items["reason"].lineno, items["reason"].col_offset): items
        for (f, fn, source), items in _scan_app()
        if (f, fn) == (file, func) and text in source
    }
    assert len(sites) == of
    marker = sites[sorted(sites)[nth]].get("feedback")
    assert isinstance(marker, ast.Constant) and marker.value is False

    _add(db, {}, kind="spec_approved")
    _add(db, old)
    assert _read(db) == ([], None, [])

    _add(db, {"reason": "X", "by": "coordinator"})
    gate, coder, spec = _read(db)
    assert gate == ["X"] and coder == "(from coordinator): X" and spec == ["X"]


# ---- what stays real ---------------------------------------------------------


@pytest.mark.parametrize(
    "note",
    [
        {"reason": "c -> verify failed", "conflict_round": True, "outcome": "parked",
         "by": "fubala"},
        {"reason": "c -> verify failed", "conflict_round": True, "by": "fubala"},
        {"reason": "coder produced no changes; requeued", "by": "code-reviewer"},
        {"reason": "parked after 2 rejects", "by": "code-reviewer"},
        {"reason": "the test is missing", "by": "code-reviewer"},
        {"reason": "verify failed: x", "by": "code-reviewer"},
        {"reason": "vendored file changed", "by": "vendored-guard"},
    ],
)  # fmt: skip
def test_coder_still_reads_agent_reasons(db, note):
    _add(db, note)
    assert runner._coder_feedback(db, "s1") == f"(from {note['by']}): {note['reason']}"


@pytest.mark.parametrize(
    "note",
    [
        {**_PUSH, "reason": "CI code failure"},
        {**_PUSH, "conflict": "c", "files": ["a"], "reason": "c"},
        {**_PUSH, "ci_failure": "f", "failed_tests": [], "reason": "tests failed in CI"},
        {**_PUSH, "ci_failure": "f", "reason": "merge train batch b1 failed CI twice: f"},
        {**_PUSH, "bounced": True, "by": "u", "reason": "wrong approach"},
    ],
)
def test_real_train_notes_still_arrive(db, note):
    _add(db, note)
    gate, coder, spec = _read(db)
    assert gate == spec == [note["reason"]]
    assert coder.endswith(note["reason"])


def _last_note(db):
    event = db.exec(
        select(StoryEvent).where(StoryEvent.kind == "note").order_by(StoryEvent.id.desc())
    ).first()
    return json.loads(event.data)


def test_conflict_round_limit_note(db):
    for n in range(runner.MAX_CONFLICT_ROUNDS):
        _add(db, {"reason": "c -> re-landing", "conflict_round": True, "round": n + 1})
    story = db.get(Story, "s1")
    assert runner.start_conflict_round(db, story, ["a"], []) is False
    db.commit()
    note = _last_note(db)
    assert note["reason"].startswith("no more automatic") and note["feedback"] is False


def test_give_up_approve_note(db):
    runner.StoryRunner._give_up_approve(db, db.get(Story, "s1"), "boom")
    assert _last_note(db)["feedback"] is False


def test_unblock_resume_note(db):
    unblock._resume(db, db.get(Story, "s1"), StoryStatus.QUEUED, "resumed")
    db.commit()
    assert _last_note(db) == {"reason": "resumed", "feedback": False}


def test_bounce_keeps_feedback_out_of_the_status_event(db):
    note = {**_PUSH, "feedback": False, "reason": "r"}
    train._bounce(db, db.get(Story, "s1"), "land failed: r", note)
    assert _last_note(db) == note
    status = db.exec(select(StoryEvent).where(StoryEvent.kind == "status")).one()
    data = json.loads(status.data)
    assert data["train_batch_id"] == "b1"
    assert "feedback" not in data and "reason" not in data
