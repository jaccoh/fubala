"""Fill landed_sha, live_at and live_version of existing stories where git and the
running version prove them: `python -m app.live_backfill [--apply]`.

Without --apply nothing is written. Stories without proof stay unknown; a commit
subject is never proof."""

from __future__ import annotations

import argparse
from collections import Counter

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from . import forge_errors, live, workspaces
from .config import get_settings
from .db import make_engine
from .forge import project_push_env
from .models import Project, Repo, Story, StoryKind, StoryStatus
from .review_cadence import primary_checkout
from .target_branch import story_target_branch


def _proofs(db: Session, project: Project, stories: list[Story]) -> dict[str, str]:
    """{story id: commit on the default branch} for stories without landed_sha."""
    todo = [s for s in stories if not s.landed_sha and not story_target_branch(db, s)]
    found = {s.id: s.merged_sha for s in todo if s.merged_sha}
    rest = [s for s in todo if not s.merged_sha and s.base_ref]
    checkout = primary_checkout(db, project)
    if not rest or checkout is None:
        return found
    root, branch = checkout
    try:
        repo = db.get(Repo, project.primary_repo_id)
        workspaces.fetch_branch(root, branch, repo, project_push_env(project))
        for story in rest:
            for sha in (story.pushed_sha, story.approved_sha):
                if (
                    sha
                    and workspaces.is_ancestor(root, sha, workspaces.tracking(branch))
                    and workspaces.is_ancestor(root, sha, story.base_ref) is False
                ):
                    found[story.id] = sha
                    break
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        print(f"{project.name}: git proof failed: {e}")
    return found


def _report(project: Project, stories: list[Story], marks: dict, proofs: dict) -> None:
    counts = Counter(
        live.story_live_state(
            story,
            proven_sha=proofs.get(story.id),
            is_live=marks[story.id] is not None if story.id in marks else None,
        )
        for story in stories
    )
    text = ", ".join(f"{n} {counts[n]}" for n in ("live", "shadow", "off", "not_live", "unknown"))
    print(f"{project.name}: {text}")


def backfill(engine: Engine, *, apply: bool) -> None:
    with Session(engine, autoflush=False) as db:
        for project_id in db.exec(select(Project.id)).all():
            project = db.get(Project, project_id)
            done = select(Story).where(
                Story.project_id == project_id, Story.status == StoryStatus.DONE
            )
            stories = [
                s
                for s in db.exec(done).all()
                if (s.kind or StoryKind.CODE) == StoryKind.CODE and not s.no_code_reason
            ]
            proofs = _proofs(db, project, stories)
            if apply:
                for story in stories:
                    if story.id in proofs:
                        story.landed_sha = proofs[story.id]
                        db.add(story)
                db.commit()
            checked = live.check_live(
                db, project, write=apply, marks_only=True, landed=proofs
            )
            repos, marks = checked if checked is not None else ({}, {})
            _report(project, stories, marks if not apply else {}, proofs)
            if checked is None:
                print("  live check failed")
            for name, entry in repos.items():
                print(f"  {name}: live_check {entry['status']}: {entry['reason'] or '-'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.live_backfill", description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the proven values")
    args = parser.parse_args(argv)
    backfill(make_engine(get_settings()), apply=args.apply)
    if not args.apply:
        print("dry run: nothing written; --apply writes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
