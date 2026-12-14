"""Review-cycle guard: an open cycle's review story and the stories that
depend on it cannot be removed or skipped by an agent.

A human keeps every action; the one way around the review is the postpone
route (once per cycle, with a reason).
"""

from __future__ import annotations

from fastapi import HTTPException, Request
from sqlmodel import Session, select

from .auth import caller_role
from .models import ReviewCycle, Story, StoryKind
from .unblock import depends_on

REFUSED_DETAIL = (
    "review cycle story: agents cannot remove or skip it; "
    "a human can postpone the cycle once with a reason"
)


def dependent_tree(stories: list[Story], root_id: str) -> set[str]:
    """Ids of `root_id` and of every story that depends on it, transitively."""
    deps = {s.id: depends_on(s) for s in stories}
    tree = {root_id}
    grew = True
    while grew:
        grew = False
        for s in stories:
            if s.id not in tree and tree.intersection(deps[s.id]):
                tree.add(s.id)
                grew = True
    return tree


def cycle_members(stories: list[Story], root_id: str) -> set[str]:
    """Ids of the root, its direct dependents D (any kind) and the quality
    gate: an info story whose `depends_on` is non-empty and only names D or
    the root. Stories further down are not members."""
    deps = {s.id: depends_on(s) for s in stories}
    direct = {s.id for s in stories if root_id in deps[s.id]}
    allowed = direct | {root_id}
    gates = {
        s.id
        for s in stories
        if s.kind == StoryKind.INFO and deps[s.id] and allowed.issuperset(deps[s.id])
    }
    return {root_id} | direct | gates


def cycle_protected(db: Session, story: Story) -> bool:
    """True when the story is the review story of its project's open cycle,
    or is in that story's transitive dependent tree."""
    if story.project_id is None:
        return False
    cycle = db.exec(
        select(ReviewCycle).where(
            ReviewCycle.project_id == story.project_id, ReviewCycle.status == "open"
        )
    ).first()
    if cycle is None or cycle.review_story_id is None:
        return False
    if story.id == cycle.review_story_id:
        return True
    stories = db.exec(select(Story).where(Story.project_id == story.project_id)).all()
    return story.id in dependent_tree(list(stories), cycle.review_story_id)


def refuse_agent_on_cycle(db: Session, story: Story, request: Request | None) -> None:
    """403 when an agent tries to remove or skip a cycle-protected story."""
    if caller_role(request) == "agent" and cycle_protected(db, story):
        raise HTTPException(status_code=403, detail=REFUSED_DETAIL)
