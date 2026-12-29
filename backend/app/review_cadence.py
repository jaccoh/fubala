"""Review cadence: how many first-parent commits landed since the review baseline.

Read-only and cheap: it never fetches (the local `origin/<branch>` may lag) and
never raises; anything it cannot resolve is reported as `unavailable`."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from sqlmodel import Session, col, select

from .forge import ForgeUnsupported, GiteaForge, SubjectMatcher, forge_for
from .models import Project, Repo, ReviewCycle, Story, TrainBatch
from .review_guard import dependent_tree
from .workspaces import scrub_child_env

log = logging.getLogger(__name__)

GIT_TIMEOUT_S = 10

# default exclude patterns, matched case-insensitively as substrings: Renovate's
# default branch prefix in a Gitea merge subject, and its author name or email
NOISE_PATTERNS = {"subject": ("from renovate/",), "author": ("renovate",)}
# a changed line of an image-tag-only commit, after its +/- and an optional "- "
IMAGE_TAG_LINE = re.compile(r"^(image|tag|newTag)\s*:")
# only a commit this small, with added == deleted, gets the per-commit diff
IMAGE_TAG_MAX_LINES = 10


def run_git(checkout: str, *args: str) -> tuple[int, str]:
    """(return code, stripped stdout) of a git command; 10 s timeout, scrubbed env."""
    res = subprocess.run(
        ["git", "-C", checkout, *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_S,
        env=scrub_child_env(dict(os.environ), git=True),
    )
    return res.returncode, res.stdout.strip()


def primary_checkout(db: Session, project: Project) -> tuple[str, str] | None:
    """(checkout path, default branch) of the primary repo, or None."""
    repo = db.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
    if repo is None:
        return None
    checkout = repo.local_path or project.root
    if not checkout or not Path(checkout).is_dir():
        return None
    return checkout, repo.default_branch or "main"


def resolve_head(db: Session, project: Project) -> str | None:
    """`rev-parse origin/<branch>` of the primary repo; None on any failure."""
    try:
        found = primary_checkout(db, project)
        if found is None:
            return None
        checkout, branch = found
        code, out = run_git(checkout, "rev-parse", "--verify", "--quiet", f"origin/{branch}")
        return out if code == 0 and out else None
    except Exception:
        log.exception("review cadence: head of project %s", project.id)
        return None


def last_done_cycle(db: Session, project_id: str) -> ReviewCycle | None:
    return db.exec(
        select(ReviewCycle)
        .where(ReviewCycle.project_id == project_id, ReviewCycle.status == "done")
        .order_by(col(ReviewCycle.completed_at).desc())
    ).first()


def review_story_ids(db: Session, project_id: str) -> set[str]:
    """Ids of every review story of the project (any cycle status) and of the
    stories in their transitive dependent trees."""
    roots = db.exec(
        select(ReviewCycle.review_story_id).where(
            ReviewCycle.project_id == project_id,
            col(ReviewCycle.review_story_id).is_not(None),
        )
    ).all()
    if not roots:
        return set()
    stories = list(db.exec(select(Story).where(Story.project_id == project_id)).all())
    ids: set[str] = set()
    for root in roots:
        ids |= dependent_tree(stories, root)
    return ids


def _image_tag_candidates(checkout: str, rng: str) -> set[str]:
    """Shas of the first-parent commits in the range that are small enough to
    be an image-tag bump (one git call); empty on any git failure."""
    try:
        code, out = run_git(
            checkout, "log", "--first-parent", "--diff-merges=first-parent", "--numstat",
            "--format=%x00%H", rng,
        )
    except Exception as e:  # noqa: BLE001 - erring towards counting
        log.warning("review cadence: numstat of %s failed: %s", rng, e)
        return set()
    if code != 0:
        return set()
    shas: set[str] = set()
    for chunk in out.split("\x00"):
        lines = chunk.splitlines()
        if not lines:
            continue
        added = deleted = 0
        for line in lines[1:]:
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            if not (parts[0].isdigit() and parts[1].isdigit()):
                break  # a binary file: not a tag bump
            added += int(parts[0])
            deleted += int(parts[1])
        else:
            if 0 < added <= IMAGE_TAG_MAX_LINES and added == deleted:
                shas.add(lines[0].strip())
    return shas


def _image_tag_only(checkout: str, sha: str) -> bool:
    code, diff = run_git(checkout, "diff", "-U0", f"{sha}^1", sha)
    if code != 0:
        return False
    changed = 0
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line[:1] in ("+", "-"):
            text = line[1:].strip().removeprefix("- ")
            if not IMAGE_TAG_LINE.match(text):
                return False
            changed += 1
    return changed > 0


def noise_reason(
    checkout: str, sha: str, author: str, subject: str, candidates: set[str] | None = None
) -> str | None:
    """"renovate" or "image tag only" for a commit that is not reviewable
    work, else None. `candidates` (an `_image_tag_candidates` result) limits
    the per-commit diff to the commits that can be a tag bump. Any git failure
    returns None, so the commit is counted."""
    try:
        if any(p in subject.lower() for p in NOISE_PATTERNS["subject"]) or any(
            p in author.lower() for p in NOISE_PATTERNS["author"]
        ):
            return "renovate"
        if (candidates is None or sha in candidates) and _image_tag_only(checkout, sha):
            return "image tag only"
    except Exception as e:  # noqa: BLE001 - erring towards counting
        log.warning("review cadence: noise check of %s failed: %s", sha[:8], e)
    return None


def merge_patterns(project: Project) -> tuple[SubjectMatcher, re.Pattern[str]]:
    """(story_re, train_re) of the project's forge; Gitea's when the forge is
    unsupported, so the counter never raises."""
    try:
        return forge_for(project).merge_subject_patterns()
    except ForgeUnsupported:
        return GiteaForge().merge_subject_patterns()


def merged_story_id(db: Session, project: Project, m: re.Match[str]) -> str | None:
    """Story id of a story-merge match: its `ref` group, else the project's
    story with the matched PR number; None when there is none."""
    if "ref" in m.re.groupindex:
        return m["ref"]
    story = db.exec(
        select(Story).where(Story.project_id == project.id, Story.pr_index == int(m["pr"]))
    ).first()
    return story.id if story is not None else None


def list_commits(
    checkout: str, rng: str, *, train_re: re.Pattern[str]
) -> list[tuple[str, str, str | None]] | None:
    """(sha, subject, noise reason) of every first-parent commit in the range,
    newest first; None when rev-list fails. Train merges get no noise check:
    they are classified per member."""
    # rev-list prints a "commit <sha>" header before each formatted line
    code, listing = run_git(
        checkout, "rev-list", "--first-parent", "--format=%H%x09%an%x09%ae%x09%s", rng
    )
    if code != 0:
        return None
    candidates = _image_tag_candidates(checkout, rng)
    commits: list[tuple[str, str, str | None]] = []
    for line in listing.splitlines():
        if line.startswith("commit "):
            continue
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        sha, name, email, subject = parts
        reason = (
            None
            if train_re.match(subject)
            else noise_reason(checkout, sha, f"{name} {email}", subject, candidates)
        )
        commits.append((sha, subject, reason))
    return commits


def _classify(
    db: Session,
    project: Project,
    subject: str,
    review: set[str],
    patterns: tuple[SubjectMatcher, re.Pattern[str]],
) -> tuple[int, int]:
    """(counted, excluded) of one first-parent commit."""
    story_re, train_re = patterns
    m = story_re.match(subject)
    if m:
        return (0, 1) if merged_story_id(db, project, m) in review else (1, 0)
    m = train_re.match(subject)
    if m:
        batch = db.get(TrainBatch, m["ref"])
        if batch is not None and batch.project_id == project.id:
            try:
                members = json.loads(batch.story_ids or "[]")
            except ValueError:
                members = []
            if isinstance(members, list) and members:
                excluded = sum(1 for sid in members if sid in review)
                return len(members) - excluded, excluded
    return 1, 0


def count_since(project: Project, db: Session) -> dict[str, Any]:
    """{"status": "ok"|"unavailable", "commits_since", "review_commits_excluded",
    "baseline_sha", "note"}. Commits of review-cycle stories and noise commits
    (Renovate, image tag only; see `noise_reason`) are not counted: each adds
    1 to `review_commits_excluded`."""
    out: dict[str, Any] = {
        "status": "unavailable",
        "commits_since": None,
        "review_commits_excluded": None,
        "baseline_sha": None,
        "note": None,
    }
    try:
        found = primary_checkout(db, project)
        if found is None:
            out["note"] = "no primary repo checkout"
            return out
        checkout, branch = found
        cycle = last_done_cycle(db, project.id)
        baseline = cycle.to_sha if cycle else project.review_baseline_sha
        if not baseline:
            out["note"] = "no review baseline"
            return out
        out["baseline_sha"] = baseline
        head = f"origin/{branch}"
        code, _ = run_git(checkout, "rev-parse", "--verify", "--quiet", head)
        if code != 0:
            out["note"] = f"{head} not found"
            return out
        start = baseline
        code, _ = run_git(checkout, "merge-base", "--is-ancestor", baseline, head)
        if code != 0:
            code, base = run_git(checkout, "merge-base", baseline, head)
            if code != 0 or not base:
                out["note"] = "baseline is not an ancestor of the head and has no merge-base"
                return out
            start = base
            out["note"] = (
                "baseline is not an ancestor of the head (force push?); "
                "counted from the merge-base"
            )
        patterns = merge_patterns(project)
        commits = list_commits(checkout, f"{start}..{head}", train_re=patterns[1])
        if commits is None:
            out["note"] = "git rev-list failed"
            return out
        review = review_story_ids(db, project.id)
        counted = excluded = 0
        for _sha, subject, noise in commits:
            if noise:
                excluded += 1
                continue
            n, x = _classify(db, project, subject, review, patterns)
            counted += n
            excluded += x
        out["commits_since"] = counted
        out["review_commits_excluded"] = excluded
        out["status"] = "ok"
        return out
    except Exception as e:  # noqa: BLE001 - the counter never raises
        log.warning("review cadence: count for project %s failed: %s", project.id, e)
        out["status"] = "unavailable"
        out["commits_since"] = None
        out["review_commits_excluded"] = None
        out["note"] = f"git failed: {type(e).__name__}"
        return out
