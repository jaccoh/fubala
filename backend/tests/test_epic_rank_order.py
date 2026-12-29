"""Queue order inside a project: urgent first, then epic rank, then fair order."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session
from test_provider_hold_wait import _runner
from test_slots import make_runner

from app.models import (
    Epic,
    EpicProject,
    Project,
    Story,
    StoryPriority,
    StoryStatus,
)
from app.runner import (
    SLOT_WAIT_LIMIT_S,
    epic_rank_order,
    epic_ranks,
    fair_order_key,
    order_queued,
    queued_pickup_order,
)

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def _story(sid, project="p1", wait=10, urgent=False) -> Story:
    return Story(
        id=sid,
        title=sid,
        project_id=project,
        status=StoryStatus.QUEUED,
        priority=StoryPriority.URGENT if urgent else StoryPriority.NORMAL,
        queued_at=NOW - timedelta(seconds=wait),
        updated_at=NOW - timedelta(seconds=wait),
    )


def _fair(stories):
    return sorted(stories, key=lambda s: fair_order_key(s, NOW))


def _ids(stories):
    return [s.id for s in stories]


def test_grouped_by_rank_fair_inside():
    s = [_story(f"s{i}", wait=100 - i) for i in range(6)]
    ranks = {"s0": 3, "s1": 1, "s2": 2, "s3": 3, "s4": 1, "s5": 2}
    out = epic_rank_order(_fair(s), ranks)
    assert _ids(out) == ["s1", "s4", "s2", "s5", "s0", "s3"]


def test_input_not_mutated():
    s = _fair([_story("a", wait=5), _story("b", wait=1)])
    before = _ids(s)
    epic_rank_order(s, {"a": 2, "b": 1})
    assert _ids(s) == before


def test_urgent_rank3_before_normal():
    s = [_story("n1", wait=50), _story("n2", wait=40), _story("u", wait=1, urgent=True)]
    out = epic_rank_order(_fair(s), {"n1": 1, "n2": 1, "u": 3})
    assert _ids(out)[0] == "u"


def test_two_urgent_rank_wins_over_position():
    s = [_story("u_late_rank3", wait=90, urgent=True), _story("u_rank1", wait=5, urgent=True)]
    ordered = _fair(s)
    assert _ids(ordered)[0] == "u_late_rank3"
    out = epic_rank_order(ordered, {"u_late_rank3": 3, "u_rank1": 1})
    assert _ids(out) == ["u_rank1", "u_late_rank3"]


def test_maintenance_rank_placement():
    s = [_story("m", wait=100), _story("a", wait=50), _story("b", wait=40)]
    ranks = {"a": 2, "b": 2, "m": 0}
    assert _ids(epic_rank_order(_fair(s), ranks))[0] == "m"
    ranks["m"] = 3
    assert _ids(epic_rank_order(_fair(s), ranks)) == ["a", "b", "m"]


def test_two_projects_sequence_unchanged():
    s = [
        _story("a1", "pa", wait=90),
        _story("b1", "pb", wait=80),
        _story("a2", "pa", wait=70),
        _story("b2", "pb", wait=60),
        _story("a3", "pa", wait=50),
    ]
    ordered = _fair(s)
    ranks = {"a1": 3, "a2": 2, "a3": 1, "b1": 2, "b2": 1}
    out = epic_rank_order(ordered, ranks)
    assert [x.project_id for x in out] == [x.project_id for x in ordered]
    assert _ids(out) == ["a3", "b2", "a2", "b1", "a1"]


def _seed(runner):
    with Session(runner.engine) as db:
        db.add(Project(id="p1", name="p1", root="/tmp/p1", maintenance_rank=3))
        db.add(Project(id="p2", name="p2", root="/tmp/p2"))
        db.add(Epic(id="e1", title="e1"))
        db.add(Epic(id="e2", title="e2"))
        db.add(Epic(id="em", title="em", is_maintenance=True))
        db.add(EpicProject(epic_id="e1", project_id="p1", rank=1))
        db.add(EpicProject(epic_id="e2", project_id="p1", rank=2))
        db.add(EpicProject(epic_id="em", project_id="p1", rank=1))
        db.add(EpicProject(epic_id="e2", project_id="p2", rank=None))
        rows = {
            "r1": ("p1", "e1"),
            "r2": ("p1", "e2"),
            "maint": ("p1", "em"),
            "noepic": ("p1", None),
            "nolink": ("p1", "e1x"),
            "nullrank": ("p2", "e2"),
            "gone": ("p2", "deleted"),
        }
        for sid, (proj, epic) in rows.items():
            db.add(Story(id=sid, title=sid, project_id=proj, epic_id=epic))
        db.commit()


def test_epic_ranks(tmp_path):
    runner = make_runner(tmp_path, None)
    _seed(runner)
    with Session(runner.engine) as db:
        stories = [db.get(Story, i) for i in
                   ["r1", "r2", "maint", "noepic", "nolink", "nullrank", "gone"]]
        assert epic_ranks(db, stories) == {
            "r1": 1, "r2": 2, "maint": 3, "noepic": 3,
            "nolink": 3, "nullrank": 0, "gone": 0,
        }
        assert epic_ranks(db, []) == {}


def test_pickup_order_matches_tick_launch(tmp_path, monkeypatch):
    runner, launched = _runner(tmp_path, monkeypatch)
    _seed(runner)
    with Session(runner.engine) as db:
        for i, sid in enumerate(["r2", "maint", "noepic", "r1", "nullrank", "gone"]):
            s = db.get(Story, sid)
            s.status = StoryStatus.QUEUED
            s.model = "claude-max/claude-fable-5-1"
            s.queued_at = datetime.now(UTC) - timedelta(seconds=100 - i)
            db.add(s)
        db.commit()
        expected = [s.id for s in queued_pickup_order(db)]
        now = datetime.now(UTC)
        stories = [db.get(Story, i) for i in expected]
        assert _ids(order_queued(db, stories, now)) == expected
    assert expected.index("r1") < expected.index("r2") < expected.index("maint")
    with Session(runner.engine) as db:
        stories = [db.get(Story, i) for i in expected]
        fair = _ids(_fair(stories))
    assert fair != expected
    asyncio.run(runner._tick(1))
    assert launched == expected


@pytest.mark.parametrize(
    ("waited", "order"),
    [(SLOT_WAIT_LIMIT_S, ["n", "u"]), (SLOT_WAIT_LIMIT_S - 1, ["u", "n"])],
    ids=["past-the-limit", "below-the-limit"],
)
def test_start_limit_puts_a_normal_story_before_a_newer_urgent_one(waited, order):
    normal, urgent = _story("n"), _story("u", urgent=True)
    normal.startable_since = NOW - timedelta(seconds=waited)
    assert _ids(_fair([urgent, normal])) == order


def test_past_the_start_limit_urgent_goes_first_then_the_longest_wait():
    normal = _story("n")
    old, new = _story("u_old", urgent=True), _story("u_new", urgent=True)
    normal.startable_since = NOW - timedelta(seconds=SLOT_WAIT_LIMIT_S + 3)
    old.startable_since = NOW - timedelta(seconds=SLOT_WAIT_LIMIT_S + 2)
    new.startable_since = NOW - timedelta(seconds=SLOT_WAIT_LIMIT_S + 1)
    assert _ids(_fair([normal, new, old])) == ["u_old", "u_new", "n"]


def test_aged_urgent_leads_the_aged_normal_in_its_project():
    s = [_story("n"), _story("u", urgent=True)]
    out = epic_rank_order(s, {"n": 1, "u": 9}, {"n", "u"})
    assert _ids(out) == ["u", "n"]


def test_aged_stories_lead_their_project_oldest_first():
    s = [_story("u", urgent=True), _story("new"), _story("old"), _story("r1")]
    s[1].startable_since = NOW - timedelta(seconds=SLOT_WAIT_LIMIT_S + 1)
    s[2].startable_since = NOW - timedelta(seconds=SLOT_WAIT_LIMIT_S + 2)
    out = epic_rank_order(_fair(s), {"new": 5, "old": 9, "r1": 1}, {"new", "old"})
    assert _ids(out) == ["old", "new", "u", "r1"]
