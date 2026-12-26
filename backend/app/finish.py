"""The one place a story gets a final status, and the git proofs behind it.

`set_final` is the only code that may set done, failed or superseded. A code
story reaches done only with a `Proof` that its approved work is on the target
branch of the remote, or in the no-code form. Only the functions in this module
build a `Proof`. A proof is True, False or None (unknown: nothing changes).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlmodel import Session, select

from . import forge_errors, workspaces
from .models import (
    Project,
    ProjectDelivery,
    Repo,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
)
from .settings_store import load_settings
from .target_branch import story_target_branch

FINAL = (StoryStatus.DONE, StoryStatus.FAILED, StoryStatus.SUPERSEDED)
NO_CHANGES = "land failed: the story branch has no changes"
UNAPPROVED = "land failed: no approved commit recorded; approve again"


@dataclass(frozen=True)
class Proof:
    ok: bool | None
    sha: str = ""
    branch: str = ""
    why: str = ""
    head: str = ""
    approved: str = ""
    extra: tuple[str, ...] = ()

    @property
    def error(self) -> str:
        """The park error of a False proof."""
        if self.why == "no_changes":
            return NO_CHANGES
        if self.why == "older_head":
            return f"land failed: PR merged at {self.head}, approved {self.approved}"
        if self.why == "extra":
            return extra_commits_error(self.extra)
        if self.why == "unapproved":
            return UNAPPROVED
        if self.why == "mismatch":
            return f"land failed: merge commit {self.sha} does not match the approved work"
        return f"land failed: merge commit {self.sha} not found on {self.branch}"


def extra_commits_error(shas) -> str:
    return f"land failed: commits after the approval: {', '.join(shas)}; approve again"


# ---- the guard -------------------------------------------------------------


def set_final(
    db: Session,
    story: Story,
    status: str,
    *,
    proof: Proof | None = None,
    no_code: str | None = None,
) -> bool:
    """Set a final status; False when a code story may not be done. Neither
    commits nor publishes."""
    if status not in FINAL:
        raise ValueError(f"not a final status: {status}")
    if status == StoryStatus.DONE and (story.kind or StoryKind.CODE) == StoryKind.CODE:
        if no_code:
            story.merged = False
            story.no_code_reason = no_code
        elif proof is None or proof.ok is not True:
            if proof is not None and proof.ok is False:
                story.merged = False
                db.add(story)
            return False
        else:
            story.merged = True
            story.merged_sha = proof.sha
            story.merged_branch = proof.branch
    story.status = status
    db.add(story)
    return True


def clear_approval(story: Story) -> None:
    story.approved_sha = None
    story.no_code_reason = None


def merged_state(story: Story) -> str | None:
    if (story.kind or StoryKind.CODE) != StoryKind.CODE:
        return None
    if story.no_code_reason:
        return "no_code"
    if story.merged is not None:
        return "yes" if story.merged else "no"
    if not story.base_ref and story.status != StoryStatus.DONE:
        return "no"
    return "not_checked"


# ---- context and notes ------------------------------------------------------


@dataclass
class _Ctx:
    story_id: str
    root: str
    repo: Repo | None
    env: dict[str, str] | None
    push: bool
    target: str
    base_ref: str | None


def _context(db: Session, story: Story) -> _Ctx:
    """Where the story lands. PullRequestError when the forge token is unreadable."""
    from .forge import forge_for

    project = db.get(Project, story.project_id) if story.project_id else None
    root = (project.root if project else None) or load_settings(db.get_bind()).get(
        "project_root"
    )
    if not root:
        raise workspaces.RemoteError("no project root configured")
    repo = None
    env = None
    push = False
    if project is not None:
        if project.primary_repo_id:
            repo = db.get(Repo, project.primary_repo_id)
        push = project.delivery == ProjectDelivery.PUSH
        if project.pr_token_file:
            token = forge_errors.read_token(project.pr_token_file)
            env = forge_for(project).push_env(project.pr_api_base or "", token) or None
    target = story_target_branch(db, story)
    if not target:
        try:
            if push:
                target = project.pr_base_branch
            else:
                target = workspaces.current_branch(root)
            target = target or workspaces.remote_default_branch(root, repo, env)
        except workspaces.WorkspaceError as e:
            raise workspaces.RemoteError(str(e)) from e
    if not target:
        raise workspaces.RemoteError("cannot tell the target branch")
    return _Ctx(story.id, root, repo, env, push, target, story.base_ref)


def _notes(db: Session, story_id: str) -> list[dict]:
    rows = db.exec(
        select(StoryEvent.data).where(
            StoryEvent.story_id == story_id, StoryEvent.kind == "note"
        )
    ).all()
    out = []
    for row in rows:
        try:
            data = json.loads(row or "{}")
        except ValueError:
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def _confirmed(db: Session, story: Story) -> bool:
    """Did an own-work check pass for the stored approved_sha?"""
    return any(
        data.get("approval") is True and data.get("approved_sha") == story.approved_sha
        for data in _notes(db, story.id)
    )


def _recorded_merges(db: Session, story_id: str) -> set[str]:
    return {
        str(data["merge_sha"])
        for data in _notes(db, story_id)
        if data.get("conflict_round") is True and data.get("merge_sha")
    }


def _fetch(ctx: _Ctx, branch: str | None = None) -> bool | None:
    return workspaces.fetch_branch(ctx.root, branch or ctx.target, ctx.repo, ctx.env)


def _on_target(ctx: _Ctx, sha: str) -> bool | None:
    fetched = _fetch(ctx)
    if fetched is not True:
        return fetched
    if not workspaces.resolve_sha(ctx.root, sha):
        return False
    return workspaces.is_ancestor(ctx.root, sha, workspaces.tracking(ctx.target))


def _unknown(cause: str = "git cannot compare the commits") -> Proof:
    return Proof(None, why=cause)


_UNREADABLE = "the remote cannot be read"


def note_unknown(db: Session, story: Story, proof: Proof) -> None:
    """One note per approval with why a landing proof is unknown; commits."""
    from .guardrails import redact_secrets
    from .runner import record_event

    approved = story.approved_sha
    if any(
        data.get("proof_unknown") is True and data.get("approved_sha") == approved
        for data in _notes(db, story.id)
    ):
        return
    record_event(
        db,
        story.id,
        "note",
        {
            "proof_unknown": True,
            "approved_sha": approved,
            "cause": redact_secrets(proof.why),
            "feedback": False,
        },
    )
    db.commit()


def _old_tips(db: Session, story: Story, ctx: _Ctx) -> list[str]:
    """Target tips known from before the landing, for a fast-forward, which
    leaves no commit naming the old target. A tip that holds the approved
    commit is from after it."""
    approved = story.approved_sha or ""
    tips = [ctx.base_ref, story.land_base_sha] + [
        data.get("target_sha")
        for data in _notes(db, story.id)
        if data.get("approval") is True and data.get("approved_sha") == approved
    ]
    return [
        str(tip)
        for tip in tips
        if tip and workspaces.is_ancestor(ctx.root, approved, str(tip)) is False
    ]


def _after_landing(ctx: _Ctx, sha: str) -> bool | None:
    return workspaces.own_work_after_landing(ctx.root, sha, ctx.target, ctx.base_ref)


# ---- approval ---------------------------------------------------------------


def check_approval(db: Session, story: Story, head: str) -> None:
    """The own-work check of an approve. NoOwnWorkError refuses it; RemoteError
    (or PullRequestError) means it cannot be checked."""
    ctx = _context(db, story)
    sides = [workspaces.tracking(ctx.target)]
    try:
        workspaces.fetch_target_strict(ctx.root, ctx.target, ctx.repo, ctx.env)
    except workspaces.RemoteError:
        if workspaces.fetch_branch(ctx.root, ctx.target, ctx.repo, ctx.env) is not False:
            raise
        sides = []  # not on origin yet: the push of the target creates it
    local = f"refs/heads/{ctx.target}"
    has_local = bool(workspaces.resolve_sha(ctx.root, local))
    if not ctx.push:
        sides.append(local if has_local else "HEAD")
    elif not sides:
        sides.append(local if has_local else ctx.base_ref or "HEAD")
    if head and all(workspaces.own_work(ctx.root, head, side) is True for side in sides):
        return
    # the approved work may already be on the target
    approved = story.approved_sha
    if (
        head
        and approved
        and workspaces.is_ancestor(ctx.root, approved, head)
        and (_confirmed(db, story) or _after_landing(ctx, approved) is True)
    ):
        return
    raise workspaces.NoOwnWorkError(NO_CHANGES)


def record_approval(
    db: Session, story: Story, sha: str, by: str | None, *, conflict_round: bool = False
) -> None:
    """Store approved_sha with its note event and commit. A conflict round's
    own re-land is no approval: it never writes one."""
    from .runner import record_event

    if conflict_round:
        return
    story.approved_sha = sha
    db.add(story)
    data = {"approval": True, "approved_sha": sha, "by": by}
    try:
        ctx = _context(db, story)
        tip = workspaces.resolve_sha(ctx.root, workspaces.tracking(ctx.target))
        if tip:
            data["target_sha"] = tip
    except (workspaces.WorkspaceError, forge_errors.PullRequestError):
        pass  # without it a fast-forward with extra merges is unproven
    record_event(db, story.id, "note", data)
    db.commit()


def check_commits(db: Session, story: Story, head: str) -> tuple[bool | None, list[str]]:
    """Did only target merges follow the approval up to `head`?"""
    approved = story.approved_sha
    if not approved:
        return False, [head]
    if head == approved:
        return True, []
    try:
        ctx = _context(db, story)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError):
        return None, []
    recorded = _recorded_merges(db, story.id)

    def run() -> tuple[bool | None, list[str]]:
        try:
            return workspaces.only_target_merges(
                ctx.root,
                approved,
                head,
                [workspaces.tracking(ctx.target)],
                recorded,
            )
        except workspaces.WorkspaceError:
            return None, []

    result = run()
    if result[0] is not True:
        fetched = _fetch(ctx)
        if fetched is None:
            return None, []
        branch_fetched = _fetch(ctx, f"fubala/{story.id}")
        result = run()
        if (
            result[0] is None
            and fetched
            and branch_fetched
            and workspaces.resolve_sha(ctx.root, head)
            and not workspaces.resolve_sha(ctx.root, approved)
        ):
            return False, [workspaces.resolve_sha(ctx.root, head)]
    return result


def fetched_head(db: Session, story: Story) -> str:
    """The tip of the story branch as fetched from the remote."""
    ctx = _context(db, story)
    branch = f"fubala/{story.id}"
    workspaces.fetch_target_strict(ctx.root, branch, ctx.repo, ctx.env)
    return workspaces.resolve_sha(ctx.root, workspaces.tracking(branch))


# ---- proofs -----------------------------------------------------------------


def prove_sha(db: Session, story: Story) -> Proof:
    """approved_sha itself is on the remote target."""
    approved = story.approved_sha
    if not approved:
        return Proof(False, why="unapproved")
    try:
        ctx = _context(db, story)
        on = _on_target(ctx, approved)
        if on is None:
            return _unknown(_UNREADABLE)
        if not on:
            return Proof(False, sha=approved, branch=ctx.target, why="unmerged")
        if not _confirmed(db, story):
            own = _after_landing(ctx, approved)
            if own is not True:
                return _unknown() if own is None else Proof(False, why="no_changes")
        return Proof(True, sha=approved, branch=ctx.target)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return _unknown(str(e))


def _landed_head(
    ctx: _Ctx, merge: str, head_sha: str | None, approved: str
) -> str | None:
    """The story head that merge commit `merge` landed, "" when it cannot be
    shown, None when git cannot tell. `merge` itself means a fast-forward."""
    sides = workspaces.parents(ctx.root, merge)
    head = workspaces.resolve_sha(ctx.root, head_sha) if head_sha else ""
    if merge in (head, approved):
        return merge
    if len(sides) >= 2:
        if workspaces.is_ancestor(ctx.root, approved, sides[1]):
            return sides[1]
        if workspaces.is_ancestor(ctx.root, approved, sides[0]):
            return merge  # a fast-forward to a target merge
        return sides[1]
    if workspaces.is_ancestor(ctx.root, approved, merge):
        return merge  # fast-forward
    if head and sides:
        matches = workspaces.merged_tree_matches(ctx.root, sides[0], head, merge)
        if matches is None:
            return None
        if matches:
            return head  # squash or rebase
    return ""


def prove_pr(
    db: Session, story: Story, merge_sha: str | None, head_sha: str | None
) -> Proof:
    """A merged PR: its merge commit is on the target and landed the approved work."""
    approved = story.approved_sha
    if not approved:
        return Proof(False, why="unapproved")
    if not merge_sha:
        proof = prove_sha(db, story)
        if proof.why == "unmerged":
            return Proof(False, sha=approved, branch=proof.branch, why="missing")
        return proof
    try:
        ctx = _context(db, story)
        on = _on_target(ctx, str(merge_sha))
        if on is None:
            return _unknown(_UNREADABLE)
        if not on:
            return Proof(False, sha=str(merge_sha), branch=ctx.target, why="missing")
        _fetch(ctx, f"fubala/{story.id}")  # best effort: the forge may have deleted it
        merge = workspaces.resolve_sha(ctx.root, str(merge_sha))
        found = {"sha": merge, "branch": ctx.target, "approved": approved}
        landed = _landed_head(ctx, merge, head_sha, approved)
        if landed is None:
            return _unknown()
        if not landed:
            return Proof(False, why="mismatch", **found)
        if not workspaces.resolve_sha(ctx.root, approved):
            return _unknown("the approved commit is not in the repository")
        if not workspaces.is_ancestor(ctx.root, approved, landed):
            return Proof(False, why="older_head", head=landed, **found)
        sides = workspaces.parents(ctx.root, merge)
        # the target as it was before the landing: M^1, unless a fast-forward
        onto = sides[:1] if landed != merge else _old_tips(db, story, ctx)
        ok, bad = workspaces.only_target_merges(
            ctx.root, approved, landed, onto, _recorded_merges(db, story.id)
        )
        if ok is None:
            return _unknown()
        if not ok:
            return Proof(False, why="extra", extra=tuple(bad), **found)
        if landed != merge:
            own = workspaces.own_work(ctx.root, approved, sides[0])
        else:
            own = True if _confirmed(db, story) else _after_landing(ctx, approved)
        if own is not True:
            return _unknown() if own is None else Proof(False, why="no_changes", **found)
        return Proof(True, **found)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return _unknown(str(e))


def prove_member(
    db: Session,
    story: Story,
    base_sha: str | None,
    merge_sha: str | None,
    batch_head: str | None,
) -> Proof:
    """A train member of a merged batch PR."""
    approved, pushed = story.approved_sha, story.pushed_sha
    if not approved or not pushed:
        return Proof(False, why="unapproved")
    try:
        ctx = _context(db, story)
        fetched = _fetch(ctx)
        if fetched is not True:
            return _unknown(_UNREADABLE)
        tip = workspaces.tracking(ctx.target)
        landed, sha = workspaces.resolve_sha(ctx.root, tip), pushed
        before = [base_sha] if base_sha else []
        if merge_sha:
            merge = workspaces.resolve_sha(ctx.root, str(merge_sha))
            if not merge or not workspaces.is_ancestor(ctx.root, merge, tip):
                return Proof(False, why="absent")
            head = workspaces.resolve_sha(ctx.root, batch_head) if batch_head else ""
            sides = workspaces.parents(ctx.root, merge)
            if merge == head:
                landed = merge
            elif len(sides) >= 2:
                landed = sides[1]
                before = before or sides[:1]
            else:
                matches = (
                    workspaces.merged_tree_matches(ctx.root, sides[0], head, merge)
                    if head and sides
                    else False
                )
                if matches is None:
                    return _unknown()
                if not matches:
                    return Proof(False, why="absent")
                landed, sha = head, merge  # squash
                before = before or sides[:1]
        if not workspaces.is_ancestor(ctx.root, pushed, landed):
            return Proof(False, why="absent")
        if base_sha and workspaces.is_ancestor(ctx.root, pushed, base_sha):
            return Proof(False, why="in_base")
        ok, bad = workspaces.only_target_merges(
            ctx.root,
            approved,
            pushed,
            before or _old_tips(db, story, ctx),
            _recorded_merges(db, story.id),
        )
        if ok is None:
            return _unknown()
        if not ok:
            return Proof(False, why="extra", extra=tuple(bad))
        if base_sha:
            own = workspaces.own_work(ctx.root, approved, base_sha)
        else:
            own = _after_landing(ctx, approved)
        if own is not True:
            return _unknown() if own is None else Proof(False, why="no_changes")
        return Proof(True, sha=sha, branch=ctx.target)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return _unknown(str(e))


def prove_confirm(db: Session, story: Story, merge_sha: str) -> Proof:
    """A named commit on the remote target carries the approved work."""
    approved = story.approved_sha
    if not approved:
        return Proof(False, why="unapproved")
    try:
        ctx = _context(db, story)
        on = _on_target(ctx, merge_sha)
        if on is None:
            return _unknown(_UNREADABLE)
        if not on:
            return Proof(False, sha=merge_sha, branch=ctx.target)
        merge = workspaces.resolve_sha(ctx.root, merge_sha)
        found = {"sha": merge, "branch": ctx.target, "approved": approved}
        confirmed = _confirmed(db, story)
        _fetch(ctx, f"fubala/{story.id}")
        if workspaces.is_ancestor(ctx.root, approved, workspaces.tracking(ctx.target)):
            own = True if confirmed else _after_landing(ctx, approved)
        else:
            sides = workspaces.parents(ctx.root, merge)
            matches = (
                workspaces.merged_tree_matches(ctx.root, sides[0], approved, merge)
                if sides
                else False
            )
            if matches is None:
                return _unknown()
            if not matches:
                return Proof(False, why="mismatch", **found)
            own = True if confirmed else workspaces.own_work(ctx.root, approved, sides[0])
        if own is not True:
            return _unknown() if own is None else Proof(False, why="no_changes", **found)
        return Proof(True, **found)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return _unknown(str(e))


# ---- no code ----------------------------------------------------------------


def unlanded_work(db: Session, story: Story) -> str | None:
    """Why the story may not be closed as "no code"; None when nothing would
    be left behind."""
    from .headless import _safe
    from .runner import data_dir_for_artifacts

    lost = data_dir_for_artifacts() / "headless" / _safe(story.id)
    if any(lost.glob("*-lost-work.patch")):
        return "a lost-work patch exists"
    try:
        ctx = _context(db, story)
        if workspaces.worktree_dirty(ctx.root, story.id):
            return "the worktree has uncommitted changes"
        branch = f"fubala/{story.id}"
        refs = [f"refs/heads/{branch}"]
        if workspaces.has_origin(ctx.root):
            remote = _fetch(ctx, branch)
            if _fetch(ctx) is not True or remote is None:
                return "the remote cannot be read"
            if remote:
                refs.append(workspaces.tracking(branch))
            target, name = workspaces.tracking(ctx.target), f"origin/{ctx.target}"
        else:
            # no origin: the local target branch is all there is to prove against
            target, name = f"refs/heads/{ctx.target}", ctx.target
            if not workspaces.resolve_sha(ctx.root, target):
                return f"the target branch {name} is missing"
        heads = [workspaces.resolve_sha(ctx.root, ref) for ref in refs]
        wt = workspaces.worktree_path(ctx.root, story.id)
        if wt.exists():
            heads.append(workspaces.worktree_head(wt))
        heads = [head for head in heads if head]
        if story.base_ref and not heads:
            return "the story branch is missing"
        for head in heads:
            if workspaces.is_ancestor(ctx.root, head, target):
                continue
            if not workspaces.merged_tree_matches(ctx.root, target, head, target):
                return f"the story branch has work that is not on {name}"
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return f"the remote cannot be read: {e}"
    return None
