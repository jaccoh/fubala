"""The light story list (GET /stories?view=light): what the board's cards,
filters and counts read, built without loading any long text column."""

from __future__ import annotations

import json

from sqlalchemy.orm import load_only

from . import finish
from .live import story_live_state
from .models import Story, StoryKind, StoryPriority, effective_execution
from .runner import slot_state
from .schemas import StoryLightOut, as_utc_iso

# left out of the light list and of SSE story events
HEAVY_KEYS = (
    "description",
    "acceptance",
    "spec",
    "spec_history",
    "verify_result",
    "ai_review",
    "coder_note",
)
ERROR_START = 300

# every column light_row reads (finish and live included); `error` is selected
# apart, cut in SQL
LIGHT_COLUMNS = (
    Story.id,
    Story.title,
    Story.status,
    Story.kind,
    Story.project_id,
    Story.epic_id,
    Story.promote_of_epic,
    Story.depends_on,
    Story.schedule_id,
    Story.filed_by,
    Story.created_by,
    Story.created_at,
    Story.updated_at,
    Story.model,
    Story.skill,
    Story.priority,
    Story.execution,
    Story.claimed_by,
    Story.claimed_at,
    Story.base_ref,
    Story.live_at,
    Story.live_when_state,
    Story.landed_sha,
    Story.merged,
    Story.merged_sha,
    Story.merged_branch,
    Story.approved_sha,
    Story.discard_reason,
    Story.no_code_reason,
    Story.ai_verdict,
    Story.fail_kind,
    Story.wait_until,
    Story.wait_reason,
)


def light_options():
    """Loader option: reading any other column raises instead of querying."""
    return load_only(*LIGHT_COLUMNS, raiseload=True)


def light_row(story: Story, error: str | None, project_executor: str | None) -> StoryLightOut:
    return StoryLightOut(
        id=story.id,
        title=story.title,
        status=story.status,
        kind=story.kind or StoryKind.CODE,
        project_id=story.project_id,
        epic_id=story.epic_id,
        promote_of_epic=story.promote_of_epic,
        depends_on=json.loads(story.depends_on or "[]"),
        schedule_id=story.schedule_id,
        filed_by=story.filed_by,
        created_by=story.created_by,
        created_at=as_utc_iso(story.created_at),
        updated_at=as_utc_iso(story.updated_at),
        model=story.model,
        skill=story.skill,
        priority=story.priority or StoryPriority.NORMAL,
        execution=effective_execution(story, project_executor),
        claimed_by=story.claimed_by,
        claimed_at=as_utc_iso(story.claimed_at) if story.claimed_at else None,
        base_ref=story.base_ref,
        slot_state=slot_state(story.id),
        live_state=story_live_state(story),
        merged_state=finish.merged_state(story),
        merged_sha=story.merged_sha,
        merged_branch=story.merged_branch,
        discard_reason=story.discard_reason,
        no_code_reason=story.no_code_reason,
        ai_verdict=story.ai_verdict,
        fail_kind=story.fail_kind,
        error=error,
        land_wait=finish.land_wait(story),
        wait_until=as_utc_iso(story.wait_until) if story.wait_until else None,
        wait_reason=story.wait_reason,
    )
