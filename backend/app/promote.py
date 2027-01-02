"""Prototype branches: closing a promote.

`POST /epics/{id}/promote` files an unrefined story (`promote_of_epic` set).
When that story reaches DONE the prototype epic closes and `<t>` is deleted.
A declined (superseded) promote story needs no hook: the epic stays open.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlmodel import Session, select

from . import workspaces
from .db import session_scope
from .epic_tasks import open_tasks
from .models import (
    Epic,
    EpicEvent,
    EpicProject,
    Project,
    ProjectDelivery,
    Repo,
    Story,
    utcnow,
)

log = logging.getLogger(__name__)


def _log(db: Session, epic_id: str, kind: str, data: dict[str, Any]) -> None:
    db.add(EpicEvent(epic_id=epic_id, kind=kind, data=json.dumps(data)))


def on_story_done(db: Session, story: Story) -> dict[str, Any] | None:
    """Call at every DONE site, before the commit. Closes the prototype epic
    of a promote story and returns the branch-deletion arguments for
    `delete_after_close` or `delete_branch` (call it after the commit), or None."""
    epic_id = story.promote_of_epic
    if not epic_id:
        return None
    epic = db.get(Epic, epic_id)
    if epic is None or not epic.target_branch:
        return None
    target = epic.target_branch
    tasks = open_tasks(db, epic_id)
    if tasks:
        _log(
            db,
            epic_id,
            "promote_close_blocked",
            {"story_id": story.id, "open_tasks": [{"id": t.id, "title": t.title} for t in tasks]},
        )
        return None
    epic.status = "done"
    epic.state = None
    epic.updated_at = utcnow()
    db.add(epic)
    _log(db, epic_id, "promote_done", {"story_id": story.id, "target_branch": target})
    project = db.get(Project, story.project_id) if story.project_id else None
    if project is None:
        project = next(
            (
                p
                for link in db.exec(select(EpicProject).where(EpicProject.epic_id == epic_id))
                if (p := db.get(Project, link.project_id)) is not None
            ),
            None,
        )
    root = project.root if project else None
    if not root:
        return None
    repo = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
    if repo is not None:
        db.expunge(repo)
    return {
        "epic_id": epic_id,
        "root": root,
        "target": target,
        "delivery": project.delivery or ProjectDelivery.MERGE,
        "repo": repo,
    }


def delete_branch(db: Session, args: dict[str, Any] | None) -> None:
    """Delete `<t>` after the DONE commit and log the outcome. Blocking git
    work: every caller is already a sync function off the event loop."""
    if not args:
        return
    kind, data = _delete_ref(args)
    _log(db, args["epic_id"], kind, data)
    db.commit()


def delete_after_close(db: Session, args: dict[str, Any] | None) -> None:
    """`delete_branch` once the `session_scope` of `db` has closed, so no git
    runs with it open. A plain Session has no such hook: delete at once."""
    if not args:
        return
    callbacks = db.info.get("after_close")
    if callbacks is None:
        delete_branch(db, args)
        return
    engine = db.get_bind()

    def cleanup() -> None:
        kind, data = _delete_ref(args)
        with session_scope(engine) as after:
            _log(after, args["epic_id"], kind, data)

    callbacks.append(cleanup)


def _delete_ref(args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The git part: the event kind and data of the deletion. No session."""
    try:
        sha = workspaces.delete_target_branch(
            args["root"], args["target"], delivery=args["delivery"], repo_row=args["repo"]
        )
        return "promote_branch_deleted", {"target_branch": args["target"], "tip_sha": sha}
    except Exception as e:  # noqa: BLE001 - the story is done either way
        log.warning("promote: deleting %s failed: %s", args["target"], e)
        return "promote_branch_delete_failed", {
            "target_branch": args["target"],
            "error": str(e),
        }
