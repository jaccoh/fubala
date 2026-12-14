"""Post-merge check: which landed stories wait for a run.

One helper for every non-train DONE site, so they cannot drift."""

from __future__ import annotations

from sqlmodel import Session

from .models import Project, Story, StoryStatus, utcnow
from .target_branch import story_target_branch


def is_active(project: Project) -> bool:
    """The check runs: a non-blank command and no merge train."""
    return bool((project.post_merge_command or "").strip() and not project.merge_train)


def mark_pending(db: Session, story: Story) -> None:
    """Mark a landed code story 'pending'. Never commits or flushes: the mark
    shares the caller's commit with the DONE status."""
    if story.status != StoryStatus.DONE or not story.base_ref:
        return
    if story.project_id is None:
        return
    if story_target_branch(db, story):
        return
    project = db.get(Project, story.project_id)
    if project is None or not is_active(project):
        return
    story.post_merge_state = "pending"
    db.add(story)


def clear_landing_pause(project: Project) -> None:
    """Clear the post-merge landing pause. Never commits, flushes or adds: the
    caller owns the session."""
    project.landing_paused = None
    project.landing_pause_reason = None
    project.landing_paused_at = None
    project.landing_pause_head = None


def update_landing_pause(project: Project, *, green: bool, head: str) -> None:
    """Set or clear the landing pause after a post-merge run. Only green clears
    and only pause_landing pauses. Never commits, flushes or adds."""
    if green:
        clear_landing_pause(project)
    elif project.post_merge_on_red == "pause_landing":
        if not project.landing_paused:
            project.landing_paused = True
            project.landing_paused_at = utcnow()
        project.landing_pause_reason = f"post-merge check red on {head[:7]}"
        project.landing_pause_head = head
