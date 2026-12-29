"""retry_story turns away a story that failed deliberately in its spec phase.

Found 13 Dec on ems stories 9b43887c and 641ff6f8: retry sent them to
executing, where `_execute_story` returned silently and the stuck check failed
them with "resume found no live run". The stuck check now names the reason.

Mutation table (mutated line -> test that turns red):

- stories._spec_phase_fail: drop the phase == "spec" check
  -> test_coder_phase_deliberate_fail_still_retries
- retry_story: run the check after _fresh_branch_reset
  -> test_spec_phase_fail_retry_is_409_and_changes_nothing (branch_reset event)
- runner._execute_story: drop the entry-guard reason
  -> test_execute_story_outside_executing_records_the_entry_guard_reason
- runner._run_coder: drop the reason from the stuck message
  -> test_run_coder_names_the_recorded_reason
"""

from __future__ import annotations

import asyncio

import pytest
from sqlmodel import Session, select
from test_slots import add_story, make_runner

from app.db import session_scope
from app.models import Story, StoryEvent, StoryStatus
from app.runner import record_event


def _failed_story(client, phase: str) -> str:
    client.patch("/api/v1/settings", json={"story_poll_interval": 60})
    sid = client.post("/api/v1/stories", json={"title": "failed"}).json()["id"]
    with session_scope(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.spec = "an older, non-empty spec"
        story.base_ref = "fubala/branch"
        story.status = StoryStatus.FAILED
        story.fail_kind = "deliberate"
        story.error = "boom"
        record_event(db, sid, "note", {"deliberate_fail": True, "phase": phase})
    return sid


@pytest.mark.parametrize(
    ("stage", "fresh"),
    [("executing", False), ("queued", False), ("queued", True), ("executing", True)],
)
def test_spec_phase_fail_retry_is_409_and_changes_nothing(client, stage, fresh):
    sid = _failed_story(client, "spec")
    r = client.post(
        f"/api/v1/stories/{sid}/retry", json={"stage": stage, "fresh_branch": fresh}
    )
    assert r.status_code == 409, r.text
    assert "respec_story" in r.json()["detail"]
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "failed"
    with Session(client.app.state.engine) as db:
        kinds = [e.kind for e in db.exec(select(StoryEvent).where(StoryEvent.story_id == sid))]
    assert "branch_reset" not in kinds, kinds


def test_coder_phase_deliberate_fail_still_retries(client):
    sid = _failed_story(client, "coder")
    r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "executing"})
    assert r.status_code == 200, r.text


def test_newest_deliberate_fail_note_decides(client):
    sid = _failed_story(client, "spec")
    with session_scope(client.app.state.engine) as db:
        record_event(db, sid, "note", {"deliberate_fail": True, "phase": "coder"})
    r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "executing"})
    assert r.status_code == 200, r.text


def test_execute_story_outside_executing_records_the_entry_guard_reason(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, None, write_tools_enabled=True)
        sid = add_story(runner, "not executing", StoryStatus.BACKLOG, spec="s")
        await runner._execute_story(sid)
        return runner._exec_return_reason.get(sid)

    assert asyncio.run(scenario()) == "entry status guard"


@pytest.mark.parametrize("reason", ["fix round parked", None])
def test_run_coder_names_the_recorded_reason(tmp_path, reason):
    async def scenario():
        runner = make_runner(tmp_path, None)
        sid = add_story(runner, "stuck", StoryStatus.EXECUTING, spec="s", base_ref="b")

        async def silent(story_id):
            if reason is not None:
                runner._note_exec_return(story_id, reason)

        async def no_review(story_id):
            return None

        runner._execute_story = silent
        runner._run_code_review = no_review
        await runner._run_coder(sid)
        with Session(runner.engine) as db:
            story = db.get(Story, sid)
            return story.status, story.error, dict(runner._exec_return_reason)

    status, error, left = asyncio.run(scenario())
    # git cannot tell what base "b" holds: parked, not failed
    assert status == StoryStatus.HUMAN_REVIEW
    assert error.startswith("failed with unmerged work: resume found no live run: ")
    assert (reason or "_execute_story returned without a recorded reason") in error
    assert left == {}
