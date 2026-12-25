import json
from types import SimpleNamespace

from sqlmodel import Session, SQLModel, create_engine

from app import runner as runner_mod
from app.models import Epic, Story, StoryStatus


def test_take_in_subject():
    assert runner_mod._take_in_subject("abc12345", "proto/x") == "story abc12345: merge proto/x"
    assert runner_mod._take_in_subject("abc12345", None) == "story abc12345: merge main"


def test_conflict_round_prompt():
    main = runner_mod._conflict_round_prompt("T", ["a.py"], ["### a.py"], "main")
    assert "Current main was merged into this worktree after an approved land" in main
    assert "this story, theirs is main). These paths have conflict markers:" in main
    proto = runner_mod._conflict_round_prompt("T", ["a.py"], ["### a.py"], "proto/x")
    assert "Current proto/x was merged" in proto
    assert "theirs is proto/x)" in proto
    assert "main" not in proto
    assert proto == main.replace("main", "proto/x")


def test_conflict_round_prompt_forbids_the_full_suite():
    prompt = runner_mod._conflict_round_prompt(
        "T", ["a.py"], ["### a.py"], "main", "sh tools/test.sh"
    )
    assert "never run the full suite (`sh tools/test.sh`)" in prompt
    flat = " ".join(prompt.split())
    assert "run only the tests of the conflicting files" in flat
    assert "the tests that import them (find them with grep)" in flat
    assert "Fubala runs the full verify after you finish." in prompt
    bare = runner_mod._conflict_round_prompt("T", ["a.py"], ["### a.py"], "main")
    assert "never run the full suite." in bare


def test_execute_conflict_prompt():
    main = runner_mod._execute_conflict_prompt("T", ["a.py"], "ex", "main")
    assert "Current main was merged into this worktree and git could not" in main
    proto = runner_mod._execute_conflict_prompt("T", ["a.py"], "ex", "proto/x")
    assert "Current proto/x was merged" in proto
    assert "main" not in proto


def test_conflict_review_prompts():
    sm, um = runner_mod._conflict_review_prompts("T", "a", "m", "main")
    assert "re-applied on top of a newer main." in sm
    assert "against the automatic merge with main)" in um
    sp, up = runner_mod._conflict_review_prompts("T", "a", "m", "proto/x")
    assert "newer proto/x." in sp
    assert "against the automatic merge with proto/x)" in up
    assert "main" not in sp + up
    _, empty = runner_mod._conflict_review_prompts("T", "a", "", "main", ["a.py", "b.py"])
    assert "Conflicting files: a.py, b.py" in empty
    assert "the automatic merge was committed unchanged" in empty


def _done(id_, epic_id, ran):
    return Story(
        id=id_,
        title=id_,
        status=StoryStatus.DONE,
        epic_id=epic_id,
        verify_result=json.dumps({"passed": True, "command": "pytest", "counts": {"ran": ran}}),
    )


def _flag(new_epic, rows, ran=100):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Epic(id="e1", title="e", target_branch="proto/x"))
        db.add(Epic(id="e2", title="e", target_branch="proto/y"))
        for r in rows:
            db.add(r)
        db.add(Story(id="new", title="new", status=StoryStatus.EXECUTING, epic_id=new_epic))
        db.commit()
    fake = SimpleNamespace(engine=engine)
    return runner_mod.StoryRunner._verify_baseline_flag(
        fake, "new", "pytest", ran, 2.0, "/nonexistent"
    )


def test_baseline_target_ignores_newer_main():
    # rows are ordered by updated_at desc; the main story is created later
    rows = [_done("t", "e1", 200)]
    rows.append(_done("m", None, 1000))
    flag = _flag("e1", rows)
    assert flag == {"main_ran": 200, "flag": "ran 100 tests, proto/x ran 200"}


def test_baseline_main_ignores_target_stories():
    assert _flag(None, [_done("t", "e1", 1000)]) is None
    flag = _flag(None, [_done("t", "e1", 1000), _done("m", None, 200)])
    assert flag == {"main_ran": 200, "flag": "ran 100 tests, main ran 200"}


def test_baseline_no_reference_on_branch():
    assert _flag("e1", [_done("m", None, 1000), _done("o", "e2", 1000)]) is None
