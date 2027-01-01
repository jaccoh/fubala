"""Prototype branches: validation of Epic.target_branch and its lookup.

Also the two row-based rules for where a story's code lives and lands:
`project_root_or_default` and `configured_target`. Neither runs git.
"""

from __future__ import annotations

import json
import re
import subprocess

from sqlmodel import Session, select

from .models import Epic, EpicProject, Project, ProjectDelivery, Repo, Story
from .settings_store import load_settings
from .workspaces import git_env

TARGET_BRANCH_RE = re.compile(r"^proto/[a-z0-9][a-z0-9._/-]*$")


def _linked_default_branches(db: Session, epic_id: str) -> set[str]:
    project_ids = db.exec(
        select(EpicProject.project_id).where(EpicProject.epic_id == epic_id)
    ).all()
    repo_ids: set[str] = set()
    for project in db.exec(select(Project).where(Project.id.in_(project_ids))).all():
        if project.primary_repo_id:
            repo_ids.add(project.primary_repo_id)
        repo_ids.update(json.loads(project.extra_repo_ids or "[]"))
    if not repo_ids:
        return set()
    repos = db.exec(select(Repo).where(Repo.id.in_(repo_ids))).all()
    return {r.default_branch for r in repos}


def validate_target_branch(db: Session, name: str, epic_id: str | None) -> str:
    """Return `name` when it is a valid prototype branch for the epic, else raise ValueError.

    A new epic has no id yet (None) and no linked repos, so only the name checks apply.
    """
    if not TARGET_BRANCH_RE.match(name):
        raise ValueError("target_branch must match ^proto/[a-z0-9][a-z0-9._/-]*$")
    check = subprocess.run(
        ["git", "check-ref-format", f"refs/heads/{name}"],
        capture_output=True,
        check=False,
        env=git_env(),
    )
    if check.returncode != 0:
        raise ValueError(f"target_branch is not a valid git ref name: {name}")
    if epic_id is not None and name in _linked_default_branches(db, epic_id):
        raise ValueError(f"target_branch equals a linked repo's default branch: {name}")
    return name


def epic_has_started_story(db: Session, epic_id: str) -> bool:
    return (
        db.exec(
            select(Story.id).where(Story.epic_id == epic_id, Story.base_ref.is_not(None))
        ).first()
        is not None
    )


def story_target_branch(db: Session, story: Story) -> str | None:
    if story.epic_id is None:
        return None
    epic = db.get(Epic, story.epic_id)
    return epic.target_branch if epic else None


def project_root_or_default(db: Session, project: Project | None) -> str | None:
    """The project's root when it has one, else the `project_root` setting."""
    return (project.root if project else None) or load_settings(db.get_bind()).get("project_root")


def configured_target(db: Session, story: Story, project: Project | None) -> str | None:
    """The epic's target branch, else `pr_base_branch` for push delivery, else
    empty. Callers add their own fallback."""
    target = story_target_branch(db, story)
    if not target and project is not None and project.delivery == ProjectDelivery.PUSH:
        target = project.pr_base_branch
    return target


def epic_targets(db: Session) -> dict[str, str | None]:
    """One epic-id -> target_branch map, for callers that resolve many stories."""
    return dict(db.exec(select(Epic.id, Epic.target_branch)).all())
