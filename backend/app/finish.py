"""The one place a story gets a final status, and the git proofs behind it.

`set_final` is the only code that may set done, failed or superseded. A code
story reaches done only with a `Proof` that its approved work is on the target
branch of the remote, or in the no-code form. Only the functions in this module
build a `Proof`. A proof is True, False or None (unknown: nothing changes).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlmodel import Session, select

from . import forge_errors, workspaces
from .event_data import parse_event_data
from .models import (
    Project,
    ProjectDelivery,
    Repo,
    Story,
    StoryEvent,
    StoryKind,
    StoryStatus,
)
from .target_branch import configured_target, project_root_or_default, story_target_branch

FINAL = (StoryStatus.DONE, StoryStatus.FAILED, StoryStatus.SUPERSEDED)
NO_CHANGES = "land failed: the story branch has no changes"
UNAPPROVED = "land failed: no approved commit recorded; approve again"
# the error of a story parked at the human gate because it may not be failed
UNMERGED_FAILED = "failed with unmerged work: "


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
        if self.why == "target_absent":
            return (
                f"land failed: target branch {self.branch} does not exist on the remote"
            )
        if self.why == "mismatch":
            return f"land failed: merge commit {self.sha} does not match the approved work"
        return f"land failed: merge commit {self.sha} not found on {self.branch}"


def extra_commits_error(shas) -> str:
    return f"land failed: commits after the approval: {', '.join(shas)}; approve again"


def unapproved_error(story: Story, bad) -> str:
    return extra_commits_error(bad) if story.approved_sha else UNAPPROVED


# ---- the guard -------------------------------------------------------------


def set_final(
    db: Session,
    story: Story,
    status: str,
    *,
    proof: Proof | None = None,
    no_code: str | None = None,
    unmerged: bool | None = None,
) -> bool:
    """Set a final status; False when a code story may not be done, or may not
    be failed: a story with a base_ref needs `unmerged=False` (unmerged_work).
    Neither commits nor publishes."""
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
            if not story_target_branch(db, story):
                story.landed_sha = proof.sha
    if (
        status == StoryStatus.FAILED
        and (story.kind or StoryKind.CODE) == StoryKind.CODE
        and story.base_ref
        and unmerged is not False
    ):
        return False
    story.status = status
    db.add(story)
    return True


def is_parked(story: Story) -> bool:
    """Is the story at the human gate because it holds unmerged work?"""
    return story.status == StoryStatus.HUMAN_REVIEW and (story.error or "").startswith(
        UNMERGED_FAILED
    )


def unmerged_work(db: Session, story: Story) -> bool | None:
    """Does the story hold own commits or changes that are not merged? None
    when git cannot tell. Local git only: no fetch."""
    if (story.kind or StoryKind.CODE) != StoryKind.CODE or not story.base_ref:
        return False
    project = db.get(Project, story.project_id) if story.project_id else None
    root = project_root_or_default(db, project)
    if not root:
        return None
    try:
        branch = f"fubala/{story.id}"
        heads = [
            workspaces.find_sha(root, f"refs/heads/{branch}"),
            workspaces.find_sha(root, workspaces.tracking(branch)),
            story.pushed_sha,
        ]
        wt = workspaces.worktree_path(root, story.id)
        if wt.exists():
            if workspaces.unsaved_paths(wt):
                return True
            heads.append(workspaces.worktree_head(wt))
        if not workspaces.resolve_sha(root, story.base_ref):
            return None
        heads = {head for head in heads if head}
        if not heads:
            return False
        target = configured_target(db, story, project)
        target = target or workspaces.current_branch(root)
        if not target:
            return None
        side = workspaces.tracking(target)
        if not workspaces.find_sha(root, side):
            side = f"refs/heads/{target}"
        unknown = False
        for head in heads:
            own = [workspaces.own_work(root, head, ref) for ref in (story.base_ref, side)]
            if False in own:
                continue
            if None not in own:
                return True
            unknown = True
        return None if unknown else False
    except (workspaces.WorkspaceError, OSError):
        return None


def clear_approval(story: Story) -> None:
    story.approved_sha = None
    story.no_code_reason = None


def merged_state(story: Story) -> str | None:
    if (story.kind or StoryKind.CODE) != StoryKind.CODE:
        return None
    if story.no_code_reason:
        return "no_code"
    if story.merged:
        return "yes"
    # a base_ref means the story is being coded again
    if story.discard_reason and (
        not story.base_ref or story.status == StoryStatus.SUPERSEDED
    ):
        return "discarded"
    if story.merged is not None:
        return "no"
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
    approved_sha: str | None
    land_base_sha: str | None
    notes: list[dict] | None = None  # filled by `_proof_context` only


def _context(db: Session, story: Story) -> _Ctx:
    """Where the story lands. PullRequestError when the forge token is unreadable."""
    ctx = _load_context(db, story)
    _resolve_target(ctx)
    return ctx


def _load_context(db: Session, story: Story) -> _Ctx:
    """The database part of `_context`; the target may stay empty."""
    from .forge import forge_for

    project = db.get(Project, story.project_id) if story.project_id else None
    root = project_root_or_default(db, project)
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
    target = configured_target(db, story, project)
    return _Ctx(
        story.id,
        root,
        repo,
        env,
        push,
        target,
        story.base_ref,
        story.approved_sha,
        story.land_base_sha,
    )


def _proof_context(db: Session, story: Story) -> _Ctx:
    """`_load_context` with the story's notes: all a proof needs from the
    database. No git."""
    ctx = _load_context(db, story)
    ctx.notes = note_events(db, story.id)
    return ctx


def _resolve_target(ctx: _Ctx) -> None:
    """The git part of `_context`: fill an empty target."""
    if not ctx.target:
        try:
            target = "" if ctx.push else workspaces.current_branch(ctx.root)
            ctx.target = target or workspaces.remote_default_branch(
                ctx.root, ctx.repo, ctx.env
            )
        except workspaces.WorkspaceError as e:
            raise workspaces.RemoteError(str(e)) from e
    if not ctx.target:
        raise workspaces.RemoteError("cannot tell the target branch")


def note_events(db: Session, story_id: str) -> list[dict]:
    """The story's note events; malformed and non-dict rows are skipped."""
    rows = db.exec(
        select(StoryEvent.data).where(
            StoryEvent.story_id == story_id, StoryEvent.kind == "note"
        ).order_by(StoryEvent.id)
    ).all()
    out = []
    for row in rows:
        data = parse_event_data(row)
        if data is not None:
            out.append(data)
    return out


def _confirmed(ctx: _Ctx) -> bool:
    """Did an own-work check pass for the stored approved_sha?"""
    return any(
        data.get("approval") is True and data.get("approved_sha") == ctx.approved_sha
        for data in ctx.notes
    )


def _recorded_merges(ctx: _Ctx) -> set[str]:
    return {
        str(data["merge_sha"])
        for data in ctx.notes
        if data.get("conflict_round") is True and data.get("merge_sha")
    }


def _fetch(ctx: _Ctx, branch: str | None = None) -> bool | None:
    return workspaces.fetch_branch(ctx.root, branch or ctx.target, ctx.repo, ctx.env)


def _on_target(ctx: _Ctx, sha: str) -> bool | None:
    fetched = _fetch(ctx)
    if fetched is not True:
        return fetched
    if not workspaces.find_sha(ctx.root, sha):
        return False
    return workspaces.is_ancestor(ctx.root, sha, workspaces.tracking(ctx.target))


_UNCOMPARABLE = "git cannot compare the commits"


def _unknown(cause: str = _UNCOMPARABLE) -> Proof:
    return Proof(None, why=cause)


_UNREADABLE = "the remote cannot be read"


def _note_once(db: Session, story: Story, flag: str, fields: dict) -> None:
    """Record a `flag` note unless this approval has one; commits."""
    from .runner import record_event

    approved = story.approved_sha
    if any(
        data.get(flag) is True and data.get("approved_sha") == approved
        for data in note_events(db, story.id)
    ):
        return
    record_event(
        db, story.id, "note", {flag: True, "approved_sha": approved, **fields}
    )
    db.commit()


def note_unknown(db: Session, story: Story, proof: Proof) -> None:
    """One note per approval with why a landing proof is unknown; commits."""
    from .guardrails import redact_secrets

    _note_once(
        db,
        story,
        "proof_unknown",
        {"cause": redact_secrets(proof.why), "feedback": False},
    )


def _old_tips(ctx: _Ctx) -> list[str]:
    """Target tips known from before the landing, for a fast-forward, which
    leaves no commit naming the old target. A tip that holds the approved
    commit is from after it."""
    approved = ctx.approved_sha or ""
    tips = [ctx.base_ref, ctx.land_base_sha] + [
        data.get("target_sha")
        for data in ctx.notes
        if data.get("approval") is True and data.get("approved_sha") == approved
    ]
    old = []
    for tip in tips:
        if not tip or not workspaces.find_sha(ctx.root, str(tip)):
            continue
        holds = workspaces.is_ancestor(ctx.root, approved, str(tip))
        if holds is None:
            raise workspaces.WorkspaceError(_UNCOMPARABLE)
        if not holds:
            old.append(str(tip))
    return old


def _after_landing(ctx: _Ctx, sha: str) -> bool | None:
    return workspaces.own_work_after_landing(ctx.root, sha, ctx.target, ctx.base_ref)


# ---- approval ---------------------------------------------------------------


def check_approval(db: Session, story: Story, head: str) -> None:
    """The own-work check of an approve. NoOwnWorkError refuses it; RemoteError
    (or PullRequestError) means it cannot be checked."""
    ctx = _proof_context(db, story)
    _resolve_target(ctx)
    sides = [workspaces.tracking(ctx.target)]
    try:
        workspaces.fetch_target_strict(ctx.root, ctx.target, ctx.repo, ctx.env)
    except workspaces.RemoteError:
        if workspaces.fetch_branch(ctx.root, ctx.target, ctx.repo, ctx.env) is not False:
            raise
        sides = []  # not on origin yet: the push of the target creates it
    local = f"refs/heads/{ctx.target}"
    try:
        has_local = bool(workspaces.find_sha(ctx.root, local))
    except workspaces.WorkspaceError as e:
        raise workspaces.RemoteError(str(e)) from e
    if not ctx.push:
        sides.append(local if has_local else "HEAD")
    elif not sides:
        sides.append(local if has_local else ctx.base_ref or "HEAD")
    if not head:
        raise workspaces.NoOwnWorkError(NO_CHANGES)
    own = [workspaces.own_work(ctx.root, head, side) for side in sides]
    if all(answer is True for answer in own):
        return
    # the approved work may already be on the target
    approved = story.approved_sha
    holds = landed = False
    if approved:
        holds = workspaces.is_ancestor(ctx.root, approved, head)
        landed = _confirmed(ctx) or _after_landing(ctx, approved)
        if holds and landed is True:
            return
    # refuse only when both checks certainly fail
    if False in own and (holds is False or landed is False):
        raise workspaces.NoOwnWorkError(NO_CHANGES)
    raise workspaces.RemoteError(_UNCOMPARABLE)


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
    """Did only target merges follow the approval up to `head`? When that is
    unknown (None), the list holds one string: the cause."""
    approved = story.approved_sha
    if not approved:
        return False, [head]
    if head == approved:
        return True, []
    try:
        ctx = _proof_context(db, story)
        _resolve_target(ctx)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return None, [f"cannot tell where the story lands: {e}"]
    recorded = _recorded_merges(ctx)

    def run() -> tuple[bool | None, list[str]]:
        try:
            return workspaces.only_target_merges(
                ctx.root,
                approved,
                head,
                [workspaces.tracking(ctx.target)],
                recorded,
            )
        except workspaces.WorkspaceError as e:
            return None, [f"git cannot compare the commits: {e}"]

    result = run()
    if result[0] is not True:
        fetched = _fetch(ctx)
        if fetched is None:
            return None, [_UNREADABLE]
        branch_fetched = _fetch(ctx, f"fubala/{story.id}")
        result = run()
        try:
            if (
                result[0] is None
                and fetched
                and branch_fetched
                and workspaces.resolve_sha(ctx.root, head)
                and not workspaces.find_sha(ctx.root, approved)
            ):
                return False, [workspaces.resolve_sha(ctx.root, head)]
        except workspaces.WorkspaceError as e:
            return None, [f"git cannot compare the commits: {e}"]
        if result[0] is None:
            if fetched is False:
                return None, [
                    f"the target branch {ctx.target} does not exist on the remote"
                ]
            return None, result[1] or [_UNCOMPARABLE]
    return result


# ---- a lasting unknown commit check ------------------------------------------

WAIT_NOTE_AFTER = 3
# story id -> (approved_sha, unknown checks in a row, cause); in memory only
_waits: dict[str, tuple[str | None, int, str]] = {}


def _wait_text(cause: str) -> str:
    return f"waiting: cannot check the commits after the approval: {cause}"


def land_wait(story: Story) -> str | None:
    """Why a landing story waits on its commit check, once that lasts."""
    approved, count, cause = _waits.get(story.id, (None, 0, ""))
    if (
        story.status != StoryStatus.LANDING
        or count < WAIT_NOTE_AFTER
        or approved != story.approved_sha
    ):
        return None
    return _wait_text(cause)


def _publish(db: Session, story: Story) -> None:
    from .events import bus
    from .runner import story_payload

    project = db.get(Project, story.project_id) if story.project_id else None
    payload = story_payload(story, project.executor if project else None)
    bus.publish("story", {"story": payload})


def note_commit_check(
    db: Session, story: Story, ok: bool | None, bad: list[str]
) -> None:
    """Count the unknown answers of `check_commits` in a row; the third writes
    one note per approval and commits. A known answer resets the count."""
    from .guardrails import redact_secrets

    if ok is not None:
        if _waits.pop(story.id, (None, 0, ""))[1] >= WAIT_NOTE_AFTER:
            _publish(db, story)
        return
    approved = story.approved_sha
    seen, count, _ = _waits.get(story.id, (approved, 0, ""))
    count = count + 1 if seen == approved else 1
    cause = redact_secrets(bad[0] if bad else _UNCOMPARABLE)
    _waits[story.id] = (approved, count, cause)
    if count != WAIT_NOTE_AFTER:
        return
    _note_once(
        db,
        story,
        "commit_check_unknown",
        {"cause": cause, "reason": _wait_text(cause), "feedback": False},
    )
    _publish(db, story)


def head_context(db: Session, story: Story) -> _Ctx:
    """What `fetch_head` needs, readable after the session closes. No git."""
    ctx = _load_context(db, story)
    if ctx.repo is not None:
        db.expunge(ctx.repo)
    return ctx


def fetch_head(ctx: _Ctx) -> str:
    """The tip of the story branch as fetched from the remote. Git only."""
    _resolve_target(ctx)
    branch = f"fubala/{ctx.story_id}"
    workspaces.fetch_target_strict(ctx.root, branch, ctx.repo, ctx.env)
    try:
        return workspaces.find_sha(ctx.root, workspaces.tracking(branch))
    except workspaces.WorkspaceError as e:
        raise workspaces.RemoteError(str(e)) from e


def fetched_head(db: Session, story: Story) -> str:
    """The tip of the story branch as fetched from the remote."""
    return fetch_head(head_context(db, story))


# ---- proofs -----------------------------------------------------------------


def _load_proof(db: Session, story: Story) -> _Ctx | Proof:
    """The database part of a proof; a `Proof` when it is already decided."""
    if not story.approved_sha:
        return Proof(False, why="unapproved")
    try:
        return _proof_context(db, story)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return _unknown(str(e))


def prove_sha(db: Session, story: Story) -> Proof:
    """approved_sha itself is on the remote target."""
    ctx = _load_proof(db, story)
    return ctx if isinstance(ctx, Proof) else _sha_proof(ctx)


def _sha_proof(ctx: _Ctx) -> Proof:
    approved = ctx.approved_sha
    try:
        _resolve_target(ctx)
        on = _on_target(ctx, approved)
        if on is None:
            return _unknown(_UNREADABLE)
        if not on:
            return Proof(False, sha=approved, branch=ctx.target, why="unmerged")
        if not _confirmed(ctx):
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
    head = workspaces.find_sha(ctx.root, head_sha) if head_sha else ""
    if merge in (head, approved):
        return merge
    if len(sides) >= 2:
        on_second = workspaces.is_ancestor(ctx.root, approved, sides[1])
        if on_second is None:
            return None
        if on_second:
            return sides[1]
        on_first = workspaces.is_ancestor(ctx.root, approved, sides[0])
        if on_first is None:
            return None
        if on_first:
            return merge  # a fast-forward to a target merge
        return sides[1]
    on_merge = workspaces.is_ancestor(ctx.root, approved, merge)
    if on_merge is None:
        return None
    if on_merge:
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
    ctx = _load_proof(db, story)
    return ctx if isinstance(ctx, Proof) else _pr_proof(ctx, merge_sha, head_sha)


def _pr_proof(ctx: _Ctx, merge_sha: str | None, head_sha: str | None) -> Proof:
    approved = ctx.approved_sha
    if not merge_sha:
        proof = _sha_proof(ctx)
        if proof.why == "unmerged":
            return Proof(False, sha=approved, branch=proof.branch, why="missing")
        return proof
    try:
        _resolve_target(ctx)
        on = _on_target(ctx, str(merge_sha))
        if on is None:
            return _unknown(_UNREADABLE)
        if not on:
            return Proof(False, sha=str(merge_sha), branch=ctx.target, why="missing")
        _fetch(ctx, f"fubala/{ctx.story_id}")  # best effort: the forge may have deleted it
        merge = workspaces.find_sha(ctx.root, str(merge_sha))
        found = {"sha": merge, "branch": ctx.target, "approved": approved}
        if not workspaces.resolve_sha(ctx.root, approved):
            return _unknown("the approved commit is not in the repository")
        landed = _landed_head(ctx, merge, head_sha, approved)
        if landed is None:
            return _unknown()
        if not landed:
            return Proof(False, why="mismatch", **found)
        holds = workspaces.is_ancestor(ctx.root, approved, landed)
        if holds is None:
            return _unknown()
        if not holds:
            return Proof(False, why="older_head", head=landed, **found)
        sides = workspaces.parents(ctx.root, merge)
        # the target as it was before the landing: M^1, unless a fast-forward
        onto = sides[:1] if landed != merge else _old_tips(ctx)
        ok, bad = workspaces.only_target_merges(
            ctx.root, approved, landed, onto, _recorded_merges(ctx)
        )
        if ok is None:
            return _unknown()
        if not ok:
            return Proof(False, why="extra", extra=tuple(bad), **found)
        if landed != merge:
            own = workspaces.own_work(ctx.root, approved, sides[0])
        else:
            own = True if _confirmed(ctx) else _after_landing(ctx, approved)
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
        ctx = _proof_context(db, story)
        _resolve_target(ctx)
        fetched = _fetch(ctx)
        if fetched is False:
            return Proof(False, branch=ctx.target, why="target_absent")
        if fetched is not True:
            return _unknown(_UNREADABLE)
        tip = workspaces.tracking(ctx.target)
        landed, sha = workspaces.resolve_sha(ctx.root, tip), pushed
        before = [base_sha] if base_sha else []
        if merge_sha:
            merge = workspaces.find_sha(ctx.root, str(merge_sha))
            if not merge:
                return Proof(False, why="absent")
            on_target = workspaces.is_ancestor(ctx.root, merge, tip)
            if on_target is None:
                return _unknown()
            if not on_target:
                return Proof(False, why="absent")
            head = workspaces.find_sha(ctx.root, batch_head) if batch_head else ""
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
        in_landed = workspaces.is_ancestor(ctx.root, pushed, landed)
        if in_landed is None:
            return _unknown()
        if not in_landed:
            return Proof(False, why="absent")
        if base_sha:
            in_base = workspaces.is_ancestor(ctx.root, pushed, base_sha)
            if in_base is None:
                return _unknown()
            if in_base:
                return Proof(False, why="in_base")
        ok, bad = workspaces.only_target_merges(
            ctx.root,
            approved,
            pushed,
            before or _old_tips(ctx),
            _recorded_merges(ctx),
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


def confirm_context(db: Session, story: Story) -> _Ctx | Proof:
    """What `confirm_proof` needs, readable after the session closes."""
    ctx = _load_proof(db, story)
    if isinstance(ctx, _Ctx) and ctx.repo is not None:
        db.expunge(ctx.repo)
    return ctx


def confirm_proof(ctx: _Ctx | Proof, merge_sha: str) -> Proof:
    """A named commit on the remote target is the one that landed the approved
    work: the proof of a merged PR whose head is the approved commit. Git only,
    needs no session."""
    if isinstance(ctx, Proof):
        return ctx
    approved = ctx.approved_sha
    proof = _pr_proof(ctx, merge_sha, approved)
    if proof.why != "mismatch":
        return proof
    # a squash that took in later commits matches the branch tip, not the approval
    try:
        branch = f"fubala/{ctx.story_id}"
        if _fetch(ctx, branch) is True:
            tip = workspaces.find_sha(ctx.root, workspaces.tracking(branch))
            if tip and tip != approved:
                return _pr_proof(ctx, merge_sha, tip)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return _unknown(str(e))
    return proof


# ---- audit of done stories (merged_audit.py) ---------------------------------


def prove_audit(db: Session, story: Story, fetched: dict) -> Proof:
    """approved_sha, or pushed_sha when there is none, is own work on the remote
    target. `fetched` keeps one fetch per root and target over many stories."""
    approved = story.approved_sha
    sha = approved or story.pushed_sha
    if not sha:
        return _unknown("no approved or pushed commit recorded")
    try:
        ctx = _proof_context(db, story)
        _resolve_target(ctx)
        key = (ctx.root, ctx.target)
        if key not in fetched:
            fetched[key] = _fetch(ctx)
        if fetched[key] is None:
            return _unknown(_UNREADABLE)
        if not fetched[key]:
            return _unknown(f"the target branch {ctx.target} does not exist on the remote")
        kind = "approved" if approved else "pushed"
        if not workspaces.resolve_sha(ctx.root, sha):
            return _unknown(f"the {kind} commit {sha[:12]} is not in the repository")
        on = workspaces.is_ancestor(ctx.root, sha, workspaces.tracking(ctx.target))
        if on is None:
            return _unknown()
        if not on:
            return Proof(False, why=f"the {kind} commit {sha[:12]} is not on {ctx.target}")
        if not (approved and _confirmed(ctx)):
            own = _after_landing(ctx, sha)
            if own is not True:
                return _unknown(
                    _UNCOMPARABLE
                    if own is None
                    else f"cannot show that {sha[:12]} is the story's own work"
                )
        return Proof(True, sha=sha, branch=ctx.target)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError, OSError) as e:
        return _unknown(str(e))


def store_audit_proof(db: Session, story_id: str, proof: Proof) -> bool:
    """Store a proof of `prove_audit` if the story still wants one. No commit."""
    story = db.get(Story, story_id, populate_existing=True)
    if (
        proof.ok is not True
        or story is None
        or story.status != StoryStatus.DONE
        or story.merged is not None
        or story.no_code_reason
    ):
        return False
    story.merged = True
    story.merged_sha = proof.sha
    story.merged_branch = proof.branch
    db.add(story)
    return True


# ---- no code ----------------------------------------------------------------


def no_code_context(db: Session, story: Story) -> _Ctx | str:
    """What `unlanded` needs, readable after the session closes; a string is
    why it cannot be loaded."""
    try:
        ctx = _load_context(db, story)
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return f"the remote cannot be read: {e}"
    if ctx.repo is not None:
        db.expunge(ctx.repo)
    return ctx


def unlanded(story_id: str, ctx: _Ctx | str) -> str | None:
    """Why the story may not be closed as "no code"; None when nothing would
    be left behind. Git only."""
    from .headless import _safe
    from .runner import data_dir_for_artifacts

    lost = data_dir_for_artifacts() / "headless" / _safe(story_id)
    if any(lost.glob("*-lost-work.patch")):
        return "a lost-work patch exists"
    if isinstance(ctx, str):
        return ctx
    try:
        _resolve_target(ctx)
        if workspaces.worktree_dirty(ctx.root, story_id):
            return "the worktree has uncommitted changes"
        branch = f"fubala/{story_id}"
        refs = [f"refs/heads/{branch}"]
        if workspaces.has_origin(ctx.root):
            remote = _fetch(ctx, branch)
            fetched = _fetch(ctx)
            if fetched is False:
                return f"the target branch origin/{ctx.target} does not exist"
            if fetched is not True or remote is None:
                return "the remote cannot be read"
            if remote:
                refs.append(workspaces.tracking(branch))
            target, name = workspaces.tracking(ctx.target), f"origin/{ctx.target}"
        else:
            # no origin: the local target branch is all there is to prove against
            target, name = f"refs/heads/{ctx.target}", ctx.target
            try:
                found = workspaces.find_sha(ctx.root, target)
            except workspaces.WorkspaceError as e:
                return f"{target} cannot be read: {e}"
            if not found:
                return f"the target branch {name} is missing"
        heads = []
        for ref in refs:
            try:
                heads.append(workspaces.find_sha(ctx.root, ref))
            except workspaces.WorkspaceError as e:
                return f"{ref} cannot be read: {e}"
        wt = workspaces.worktree_path(ctx.root, story_id)
        if wt.exists():
            try:
                heads.append(workspaces.worktree_head(wt))
            except workspaces.WorkspaceError as e:
                return f"the worktree HEAD cannot be read: {e}"
        heads = [head for head in heads if head]
        if ctx.base_ref and not heads:
            return "the story branch is missing"
        for head in heads:
            if workspaces.is_ancestor(ctx.root, head, target):
                continue
            if not workspaces.merged_tree_matches(ctx.root, target, head, target):
                return f"the story branch has work that is not on {name}"
    except (workspaces.WorkspaceError, forge_errors.PullRequestError) as e:
        return f"the remote cannot be read: {e}"
    return None
