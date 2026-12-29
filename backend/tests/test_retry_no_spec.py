"""A story without a spec never enters executing.

Found 12 Dec on story 6cbf0f3d: spec "" with a base_ref made every retry go
straight to executing, where `_execute_story` returned silently and the stuck
check failed it with "resume found no live run".

Mutation table (mutated line -> test that turns red):

- runner._routes_to_coder: drop the `_has_spec` term
  -> test_queued_story_with_base_ref_but_no_spec_goes_to_spec_generation
- retry_story: drop the empty-spec 409
  -> test_retry_past_queued_without_spec_is_409
- retry_story: drop the routed-to-spec-generation reason
  -> test_retry_queued_without_spec_keeps_base_ref_and_notes_the_route
- runner._execute_story: return silently on an empty spec
  -> test_execute_story_without_spec_fails_once
"""

from __future__ import annotations

import asyncio
import json

import pytest
from db_rows import force_row, read_rows
from sqlmodel import Session, select
from test_slots import add_story, drain, make_runner

from app.models import Story, StoryEvent, StoryStatus
from app.settings_store import load_settings


def _status_moves(runner, sid: str) -> list[tuple[str, str]]:
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == "status")
        ).all()
    return [(json.loads(r.data).get("from"), json.loads(r.data).get("to")) for r in rows]


def _no_spec_story(client, tmp_path) -> str:
    client.patch("/api/v1/settings", json={"story_poll_interval": 60})
    sid = client.post("/api/v1/stories", json={"title": "no spec"}).json()["id"]
    force_row(
        tmp_path / "test.db", "stories", sid,
        status="failed", spec="", base_ref="fubala/branch", error="boom",
    )  # fmt: skip
    return sid


def test_queued_story_with_base_ref_but_no_spec_goes_to_spec_generation(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, None)
        sid = add_story(runner, "no spec", StoryStatus.QUEUED, spec="", base_ref="fubala/b")
        await runner._tick(1)
        await drain(runner)
        with Session(runner.engine) as db:
            assert db.get(Story, sid).base_ref == "fubala/b"
        return _status_moves(runner, sid)

    moves = asyncio.run(scenario())
    assert moves[0] == (StoryStatus.QUEUED, StoryStatus.IN_PROGRESS), moves
    assert all(to != StoryStatus.EXECUTING for _, to in moves), moves


def test_retry_queued_without_spec_keeps_base_ref_and_notes_the_route(client, tmp_path):
    sid = _no_spec_story(client, tmp_path)
    r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": "queued", "by": "t"})
    assert r.status_code == 200, r.text
    assert r.json()["base_ref"] == "fubala/branch"
    notes = read_rows(
        tmp_path / "test.db",
        "SELECT data FROM story_events WHERE story_id=:s AND kind='note'",
        s=sid,
    )
    assert any("routed to spec generation: story has no spec" in n[0] for n in notes), notes


@pytest.mark.parametrize("stage", ["executing", "ai_review", "human_review"])
def test_retry_past_queued_without_spec_is_409(client, tmp_path, stage):
    sid = _no_spec_story(client, tmp_path)
    r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": stage})
    assert r.status_code == 409, r.text
    assert "respec_story" in r.json()["detail"]
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "failed"


def test_execute_story_without_spec_fails_once(tmp_path):
    async def scenario():
        runner = make_runner(tmp_path, None, write_tools_enabled=True)
        assert load_settings(runner.engine)["write_tools_enabled"]
        sid = add_story(runner, "no spec", StoryStatus.EXECUTING, spec="  \n", base_ref="fubala/b")
        await runner._execute_story(sid)
        await runner._execute_story(sid)
        with Session(runner.engine) as db:
            story = db.get(Story, sid)
            return story.status, story.error, _status_moves(runner, sid)

    status, error, moves = asyncio.run(scenario())
    # git cannot tell what "fubala/b" holds: parked, not failed
    assert status == StoryStatus.HUMAN_REVIEW
    assert error.startswith("failed with unmerged work: ") and "no spec" in error
    assert moves == [(StoryStatus.EXECUTING, StoryStatus.HUMAN_REVIEW)], moves
