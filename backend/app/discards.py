"""Unmerged story code is kept, or thrown away by a person or the project
coordinator, with a permanent record holding a reason and the full diff."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException, Request
from sqlmodel import Session, select

from . import workspaces
from .auth import actor_fields, require_human_or_coordinator
from .db import session_scope
from .guardrails import redact_secrets
from .models import (
    DiscardRecord,
    Project,
    ProjectDelivery,
    Story,
    StoryKind,
    StoryStatus,
)
from .settings_store import load_settings
from .target_branch import story_target_branch

log = logging.getLogger("fubala.discards")


@dataclass
class Subject:
    """What the database knows about a story; read once so git runs outside
    the session."""

    story_id: str
    root: str | None
    title: str = ""
    project_id: str | None = None
    coordinator: str = ""
    code: bool = True
    base_ref: str | None = None
    pushed_sha: str | None = None
    approved_sha: str | None = None
    target: str | None = None
    records: list[tuple[str, str]] = field(default_factory=list)  # commit, tree hash


@dataclass
class Scan:
    repo: Path | None = None
    unmerged: list[str] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)
    unsaved: list[tuple[str, str]] = field(default_factory=list)  # HEAD, files' tree
    tree: str = ""
    bases: list[str] = field(default_factory=list)  # refs a diff may start from
    unknown: bool = False  # something is there and git cannot tell what

    @property
    def pending(self) -> bool:
        """Code that must not be removed yet."""
        return self.unknown or bool(self.uncovered)


def load(db: Session, story_id: str, root: str | None = None) -> Subject:
    story = db.get(Story, story_id)
    project = db.get(Project, story.project_id) if story and story.project_id else None
    root = root or (project.root if project else None)
    out = Subject(story_id, root or load_settings(db.get_bind()).get("project_root"))
    # not the whole row: the diffs can be large
    query = select(DiscardRecord.commit, DiscardRecord.tree_hash)
    out.records = [
        tuple(row) for row in db.exec(query.where(DiscardRecord.story_id == story_id))
    ]
    if story is None:
        return out
    out.title, out.project_id = story.title, story.project_id
    out.coordinator = (project.coordinator if project else "") or ""
    out.code = (story.kind or StoryKind.CODE) == StoryKind.CODE
    out.base_ref, out.pushed_sha = story.base_ref, story.pushed_sha
    if story.status == StoryStatus.DONE and story.merged:
        out.approved_sha = story.approved_sha
    out.target = story_target_branch(db, story)
    if not out.target and project is not None and project.delivery == ProjectDelivery.PUSH:
        out.target = project.pr_base_branch
    return out


def _has_files(path: Path) -> bool:
    """A directory git does not know as a worktree still holds real files."""
    paths = [
        os.path.relpath(os.path.join(base, name), path)
        for base, _, names in os.walk(path)
        for name in names
        if name != ".git"
    ]
    return bool(set(paths) - set(workspaces.artefact_matches(paths)))


def scan(s: Subject) -> Scan:
    """The story's unmerged heads and which of them no record covers. Local git
    only: no fetch. Never raises: what it cannot read is `unknown`."""
    out = Scan()
    try:
        _scan(s, out)
    except Exception:  # whatever broke, the code stays and a sweep goes on
        log.warning("cannot read the code of story %s", s.story_id, exc_info=True)
        out.unknown = True
    return out


def _scan(s: Subject, out: Scan) -> None:
    if not s.root or (s.base_ref and not s.code):
        return
    try:
        repo = out.repo = workspaces._repo_root(s.root)
    except workspaces.WorkspaceError:
        root_path = Path(s.root).resolve()
        # a `.git` here or above: a repository that git failed to read
        out.unknown = any(
            (base / ".git").exists() for base in (root_path, *root_path.parents)
        ) or any(
            (base / workspaces.WORKTREE_DIR / s.story_id).exists()
            for base in (root_path, root_path.parent)
        )
        return
    root = str(repo)
    branch = f"fubala/{s.story_id}"
    heads = [
        workspaces.find_sha(root, f"refs/heads/{branch}"),
        workspaces.find_sha(root, workspaces.tracking(branch)),
        workspaces.find_sha(root, s.pushed_sha) if s.pushed_sha else "",
    ]
    for base in (repo, repo.parent):
        wt = base / workspaces.WORKTREE_DIR / s.story_id
        if not wt.exists():
            continue
        try:
            if not workspaces._registered_worktree(wt):
                out.unknown = out.unknown or _has_files(wt)
                continue
            head = workspaces.worktree_head(wt)
            heads.append(head)
            if workspaces.unsaved_paths(wt):
                out.unsaved.append((head, workspaces.working_tree_hash(wt)))
        except (workspaces.WorkspaceError, OSError):
            out.unknown = True
    heads = list(dict.fromkeys(h for h in heads if h))
    if not heads:
        return
    try:
        target = s.target or workspaces.current_branch(root)
    except workspaces.WorkspaceError:
        target = ""
    sides = [
        ref
        for ref in ((workspaces.tracking(target), f"refs/heads/{target}") if target else ())
        if workspaces.find_sha(root, ref)
    ]
    if s.base_ref:
        sides = sides[:1]  # as finish.unmerged_work
    out.bases = [*sides, *([s.base_ref] if s.base_ref else [])]

    def contained(head: str, other: str) -> bool:
        return head == other or workspaces.is_ancestor(root, head, other) is True

    def merged(head: str) -> bool:
        if s.base_ref and not workspaces.resolve_sha(root, s.base_ref):
            return False
        return any(workspaces.own_work(root, head, ref) is False for ref in out.bases)

    landed = (
        s.approved_sha
        and not out.unsaved
        and all(contained(h, s.approved_sha) for h in heads)
    )
    if not landed:
        out.unmerged = [h for h in heads if not merged(h)]
        out.unmerged += [h for h, _ in out.unsaved if h not in out.unmerged]
    out.tree = "+".join(sorted(tree for _, tree in out.unsaved))
    out.uncovered = [
        h
        for h in out.unmerged
        if not any(
            contained(h, commit) and (not out.tree or tree == out.tree)
            for commit, tree in s.records
        )
    ]


def _merge_base(found: Scan, head: str) -> str:
    """The newest commit the head shares with one of the base refs."""
    best = ""
    for ref in found.bases:
        try:
            base = workspaces._git(found.repo, "merge-base", ref, head).strip()
        except workspaces.WorkspaceError:
            continue
        if not best or workspaces.is_ancestor(str(found.repo), best, base):
            best = base
    if not best:
        raise workspaces.WorkspaceError(f"no merge base for {head[:12]}")
    return best


def _build(found: Scan) -> list[dict]:
    """The git half of the records: one per head that no other head contains,
    and one per worktree with unsaved files."""
    if found.unknown:
        raise workspaces.WorkspaceError("git cannot read the story's worktree")
    root = str(found.repo)
    dirty = {head for head, _ in found.unsaved}
    targets = list(found.unsaved) + [
        (head, head)
        for head in found.uncovered
        if head not in dirty
        and not any(
            other != head and workspaces.is_ancestor(root, head, other)
            for other in found.uncovered
        )
    ]
    out = []
    for head, content in targets:
        base = _merge_base(found, head)
        stats = workspaces.git_bytes(
            found.repo, "diff", "--numstat", "--no-renames", base, content
        ).splitlines()
        counts = [line.split(b"\t")[:2] for line in stats]
        out.append(
            {
                "commit": head,
                "commit_count": int(
                    workspaces._git(found.repo, "rev-list", "--count", f"{base}..{head}")
                ),
                "file_count": len(stats),
                "lines_added": sum(int(a) for a, _ in counts if a != b"-"),
                "lines_removed": sum(int(r) for _, r in counts if r != b"-"),
                "tree_hash": found.tree,
                "diff": workspaces.git_bytes(
                    found.repo, "diff", "--binary", "--full-index", "--no-renames",
                    "--no-color", "--no-ext-diff", "--no-textconv",
                    "--src-prefix=a/", "--dst-prefix=b/", base, content,
                ),
            }
        )  # fmt: skip
    return out


def record(
    engine,
    story_id: str,
    *,
    action: str,
    request: Request,
    by: str | None,
    reason: str | None,
    replaced_by: str | None = None,
) -> bool:
    """Check and record before `action` throws the story's code away; True
    when the story holds unmerged code. 403, 422 or 409 change nothing."""
    with Session(engine) as db:
        subject = load(db, story_id)
    found = scan(subject)
    if not found.pending:
        return bool(found.unmerged)
    require_human_or_coordinator(
        request, f"{action} unmerged code", by, [subject.coordinator]
    )
    branch = f"fubala/{story_id}"
    commit = (found.uncovered[0][:12]) if found.uncovered else "unknown"
    reason = redact_secrets(reason or "").strip()
    if not reason:
        raise HTTPException(
            status_code=422,
            detail=(
                f"a reason is required: {action} would throw away unmerged code "
                f"(branch {branch}, commit {commit})"
            ),
        )
    try:
        rows = _build(found)
    except (workspaces.WorkspaceError, OSError, ValueError) as e:
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot save the diff of {branch} (commit {commit}), "
                f"nothing was removed: {redact_secrets(str(e))}"
            ),
        ) from e
    with session_scope(engine) as db:
        story = db.get(Story, story_id)
        if story is not None and rows:
            # a column-only write: updated_at stays
            story.discard_reason = reason
            db.add(story)
        for row in rows:
            db.add(
                DiscardRecord(
                    story_id=story_id,
                    story_title=subject.title,
                    project_id=subject.project_id,
                    action=action,
                    reason=reason,
                    by=by or "",
                    actor_role=actor_fields(request)["actor_role"],
                    branch=branch,
                    replaced_by=replaced_by or None,
                    **row,
                )
            )
    return True


def pending(subject: Subject) -> bool:
    return scan(subject).pending


def remove(
    engine, story_id: str, root: str | None, *, subject: Subject | None = None
) -> bool:
    """Drop the story's worktree and branch, only when the code is merged or
    recorded. False when it is kept."""
    if subject is None:
        with Session(engine) as db:
            subject = load(db, story_id, root)
    if pending(subject):
        log.info("keeping unmerged code of story %s", story_id)
        return False
    workspaces.discard(root or subject.root, story_id)
    return True
