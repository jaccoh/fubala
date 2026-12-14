"""coordinator_lines on get_story (full and compact) and the my_work gate item."""

import json

from sqlmodel import Session

from app.coordinator_lines import coordinator_lines
from app.models import Project, Story, StoryEvent, StoryKind, StoryStatus
from app.my_work import COORDINATOR_HINT

SPEC = """# Plan
The coordinator decides the order.
1. Coordinator files X
2) the coordinator checks Y
3. Developer does Z
- coordinator reviews
  * Coordinator signs off
**Coordinator**: bold prose
-coordinator no space
"""
EXPECTED = [
    "1. Coordinator files X",
    "2) the coordinator checks Y",
    "- coordinator reviews",
    "* Coordinator signs off",
]


def test_helper_matches_steps_only():
    assert coordinator_lines(SPEC) == EXPECTED
    assert coordinator_lines(None) == []
    assert coordinator_lines("") == []


def _seed(client, sid, spec=SPEC, status=StoryStatus.HUMAN_REVIEW, kind=StoryKind.CODE):
    with Session(client.app.state.engine) as db:
        if db.get(Project, "pa") is None:
            db.add(Project(id="pa", name="proj-pa", root="/tmp/pa", coordinator="X"))
        db.add(
            Story(id=sid, title=f"t-{sid}", project_id="pa", status=status, kind=kind, spec=spec)
        )
        db.commit()


def _approve(client, sid):
    with Session(client.app.state.engine) as db:
        db.add(StoryEvent(story_id=sid, kind="spec_approved", data=json.dumps({})))
        db.commit()


def _both_views(client, sid):
    full = client.get(f"/api/v1/stories/{sid}").json()
    compact = client.get(f"/api/v1/stories/{sid}", params={"view": "compact"}).json()
    return full["coordinator_lines"], compact["coordinator_lines"]


def test_get_story_at_spec_gate(client):
    _seed(client, "s1")
    assert _both_views(client, "s1") == (EXPECTED, EXPECTED)


def test_compact_uses_untruncated_spec(client):
    _seed(client, "s1", spec="x" * 5000 + "\n- coordinator late\n")
    assert _both_views(client, "s1") == (["- coordinator late"],) * 2


def test_empty_after_approval_and_for_info(client):
    _seed(client, "s1")
    _seed(client, "s2", kind=StoryKind.INFO)
    _approve(client, "s1")
    assert _both_views(client, "s1") == ([], [])
    assert _both_views(client, "s2") == ([], [])


def test_my_work_gate_item(client):
    _seed(client, "s1")
    _seed(client, "s2", spec="1. Developer step\n")
    _seed(client, "s3")
    _approve(client, "s3")
    items = {
        i["story_id"]: i
        for i in client.get("/api/v1/my_work", params={"as": "X"}).json()["items"]
        if i["kind"] == "gate"
    }
    assert items["s1"]["coordinator_lines"] == EXPECTED
    assert items["s1"]["hint"] == COORDINATOR_HINT
    assert items["s2"]["coordinator_lines"] == [] and "hint" not in items["s2"]
    assert items["s3"]["coordinator_lines"] == [] and "hint" not in items["s3"]
