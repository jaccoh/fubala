"""Check existing done code stories against git: `python -m app.merged_audit
[--apply]`.

Without --apply no database row is written (git still fetches, which updates
origin/* refs). Only a git proof is stored; a commit subject, a note or a PR
number is a hint, never proof."""

from __future__ import annotations

import argparse
import json
import re

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from . import finish, workspaces
from .config import get_settings
from .db import make_engine
from .guardrails import redact_secrets
from .models import Project, ProjectDelivery, Story, StoryEvent, StoryKind, StoryStatus
from .settings_store import load_settings
from .target_branch import story_target_branch

MAX_HINTS = 3
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_PR = re.compile(r"(?:\bPR\s*#?|\bpull request\s*#?|\bpulls?/|\bpullrequest/|\(#)(\d+)", re.I)
# note fields that hold tips from before a landing or the commit already judged
_NOT_HINTS = ("approved_sha", "target_sha")


def _note_texts(db: Session, story: Story) -> list[str]:
    texts = [story.coder_note or ""]
    rows = db.exec(
        select(StoryEvent.data)
        .where(StoryEvent.story_id == story.id, StoryEvent.kind == "note")
        .order_by(StoryEvent.id)
    ).all()
    for row in rows:
        try:
            data = json.loads(row or "{}")
        except ValueError:
            continue
        if isinstance(data, dict):
            texts += [str(v) for k, v in data.items() if k not in _NOT_HINTS]
    return texts


def _checkout(db: Session, story: Story) -> tuple[str, str]:
    """(root, target branch), without a fetch; "" for what is unknown."""
    project = db.get(Project, story.project_id) if story.project_id else None
    root = (project.root if project else None) or load_settings(db.get_bind()).get(
        "project_root"
    )
    if not root:
        return "", ""
    target = story_target_branch(db, story)
    if not target and project is not None and project.delivery == ProjectDelivery.PUSH:
        target = project.pr_base_branch
    return root, target or workspaces.current_branch(root)


def _hints(db: Session, story: Story) -> list[str]:
    """Where a person may look. Only matched tokens, never note text."""
    texts = _note_texts(db, story)
    prs = list(dict.fromkeys(f"#{n}" for text in texts for n in _PR.findall(text)))
    named: list[str] = []
    shas: dict[str, str] = {}
    try:
        root, target = _checkout(db, story)
        side = workspaces.tracking(target)
        if root and target and workspaces.resolve_sha(root, side):
            log = workspaces._git(
                workspaces._repo_root(root),
                "log", side, "-i", f"--grep={story.id[:8]}", "--format=%H%x00%B%x01",
            )  # fmt: skip
            for entry in log.split("\x01"):
                sha, _, message = entry.strip().partition("\x00")
                tokens = re.findall(r"[0-9a-f]{8,}", message.lower())
                if any(story.id.startswith(token) for token in tokens):
                    named.append(sha[:12])
        for token in (t for text in texts for t in _SHA.findall(text)):
            sha = workspaces.resolve_sha(root, token) if root else ""
            if not sha or sha[:12] in shas:
                continue
            on = workspaces.is_ancestor(root, sha, side) if target else None
            shas[sha[:12]] = {True: "on target", False: "not on target"}.get(on, "unknown")
            if len(shas) == MAX_HINTS:
                break
    except (workspaces.WorkspaceError, OSError):
        pass  # the finding already says what failed
    out = []
    if named:
        out.append(f"target commits naming the id: {', '.join(named[:MAX_HINTS])}")
    if shas:
        out.append("commits in notes: " + ", ".join(f"{s} ({w})" for s, w in shas.items()))
    if prs:
        out.append(f"PRs in notes: {', '.join(prs[:MAX_HINTS])}")
    return out


def _audit_project(engine: Engine, name: str, project_id: str | None, apply: bool,
                   fetched: dict) -> None:  # fmt: skip
    stored = no_code = 0
    proven: list[tuple[Story, finish.Proof]] = []
    unmerged: list[tuple[Story, str]] = []
    unchecked: list[tuple[Story, str, list[str]]] = []
    with Session(engine, autoflush=False) as db:
        known = select(Project.id)
        where = (
            Story.project_id == project_id
            if project_id
            else (Story.project_id.is_(None) | Story.project_id.not_in(known))
        )
        query = select(Story).where(where, Story.status == StoryStatus.DONE)
        stories = [
            s
            for s in db.exec(query.order_by(Story.created_at, Story.id)).all()
            if (s.kind or StoryKind.CODE) == StoryKind.CODE
        ]
        if not stories and not project_id:
            return
        for story in stories:
            try:
                state = finish.merged_state(story)
                if state == "no_code":
                    no_code += 1
                    continue
                if state == "yes":
                    stored += 1
                    continue
                if story.merged is False:
                    why = story.discard_reason
                    unmerged.append((story, f"discarded: {why}" if why else "stored as not merged"))
                    continue
                proof = finish.prove_audit(db, story, fetched)
                if proof.ok is True:
                    proven.append((story, proof))
                elif state == "discarded":
                    unmerged.append((story, f"discarded: {story.discard_reason}"))
                else:
                    unchecked.append((story, proof.why, _hints(db, story)))
            except Exception as e:  # one broken story must not stop the run
                unchecked.append((story, str(e), []))
    if apply and proven:
        with Session(engine) as db:
            for story, proof in proven:
                finish.store_audit_proof(db, story.id, proof)
            db.commit()
    print(
        f"{name}: merged (stored) {stored}, proven now {len(proven)}, no code {no_code}, "
        f"not merged {len(unmerged)}, not checked {len(unchecked)}"
    )
    for story, proof in proven:
        print(f"  proven {story.id} {story.title}: {proof.sha[:12]} on {proof.branch}")
    for story, why in unmerged:
        print(f"  not merged {story.id} {story.title}: {redact_secrets(why)}")
    for story, why, hints in unchecked:
        print(f"  not checked {story.id} {story.title}: {redact_secrets(why)}")
        for hint in hints:
            print(f"    hint (not proof): {hint}")


def audit(engine: Engine, *, apply: bool) -> None:
    with Session(engine) as db:
        projects = list(db.exec(select(Project.id, Project.name).order_by(Project.name)))
    fetched: dict = {}
    for project_id, name in [*projects, (None, "(no project)")]:
        try:
            _audit_project(engine, name, project_id, apply, fetched)
        except Exception as e:  # one failing project must not stop the others
            print(f"{name}: audit failed: {redact_secrets(str(e))}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.merged_audit", description=__doc__)
    parser.add_argument("--apply", action="store_true", help="store the proven merges")
    args = parser.parse_args(argv)
    audit(make_engine(get_settings()), apply=args.apply)
    if not args.apply:
        print("dry run: nothing written; --apply writes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
