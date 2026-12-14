"""The spec prompt lists each depends_on story with its status at pickup."""

from __future__ import annotations

import asyncio
import json

from conftest import FakeGateway
from sqlmodel import Session
from test_slots import add_story, make_runner

from app.models import Story, StoryKind, StoryNote, StoryStatus

HEADER = "## Dependencies at pickup"


def _note(runner, story_id: str, body: str) -> None:
    with Session(runner.engine) as db:
        db.add(StoryNote(story_id=story_id, body=body, author="human"))
        db.commit()


def _spec_prompt(runner, gateway, sid: str) -> str:
    asyncio.run(runner._generate_spec(sid))
    return gateway.calls[0]["messages"][1]["content"]


def test_prompt_lists_every_dependency_with_status_and_reason(tmp_path):
    gateway = FakeGateway()
    runner = make_runner(tmp_path, gateway)
    first = add_story(runner, "first fix", StoryStatus.DONE)
    dropped = add_story(runner, "dropped fix", StoryStatus.SUPERSEDED)
    _note(runner, dropped, "Superseded: an older reason")
    _note(runner, dropped, "Superseded: covered by the parser rewrite")
    third = add_story(runner, "third fix", StoryStatus.DONE)
    sid = add_story(
        runner,
        "gate",
        StoryStatus.IN_PROGRESS,
        depends_on=json.dumps([first, dropped, third]),
    )
    prompt = _spec_prompt(runner, gateway, sid)
    assert HEADER in prompt
    assert f"- {first}: first fix (status done)" in prompt
    assert (
        f"- {dropped}: dropped fix (status superseded) reason: covered by the parser rewrite"
    ) in prompt
    assert f"- {third}: third fix (status done)" in prompt
    assert "an older reason" not in prompt
    section = prompt[prompt.index(HEADER) :]
    assert section.index(first) < section.index(dropped) < section.index(third)


def test_declined_missing_and_unexplained_dependencies(tmp_path):
    gateway = FakeGateway()
    runner = make_runner(tmp_path, gateway)
    declined = add_story(runner, "declined fix", StoryStatus.SUPERSEDED)
    _note(runner, declined, "Declined: not worth it")
    _note(runner, declined, "an unrelated comment")
    silent = add_story(runner, "silent fix", StoryStatus.SUPERSEDED)
    sid = add_story(
        runner,
        "gate",
        StoryStatus.IN_PROGRESS,
        depends_on=json.dumps([declined, silent, "gone"]),
    )
    prompt = _spec_prompt(runner, gateway, sid)
    assert f"- {declined}: declined fix (status superseded) reason: not worth it" in prompt
    assert f"- {silent}: silent fix (status superseded) reason: (no reason recorded)" in prompt
    assert "- gone: (not found)" in prompt


def test_quality_gate_child_gets_block_and_description_unchanged(tmp_path):
    gateway = FakeGateway()
    runner = make_runner(tmp_path, gateway)
    fixes = [add_story(runner, f"fix {n}", StoryStatus.DONE) for n in range(3)]
    description = "Quality gate: list each fix child with its final status."
    gate = add_story(
        runner,
        "Review cycle quality gate",
        StoryStatus.IN_PROGRESS,
        kind=StoryKind.INFO,
        description=description,
        depends_on=json.dumps(fixes),
    )
    prompt = _spec_prompt(runner, gateway, gate)
    assert HEADER in prompt
    for n, fix in enumerate(fixes):
        assert f"- {fix}: fix {n} (status done)" in prompt
    with Session(runner.engine) as db:
        assert db.get(Story, gate).description == description


def test_story_without_dependencies_has_no_block(tmp_path):
    gateway = FakeGateway()
    runner = make_runner(tmp_path, gateway)
    sid = add_story(runner, "solo", StoryStatus.IN_PROGRESS)
    prompt = _spec_prompt(runner, gateway, sid)
    assert HEADER not in prompt
