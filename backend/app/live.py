"""Live tracking: the images running in a project's live namespaces.

Kubernetes access is get and list only; Fubala does not deploy. The module does
write to Fubala's own database: live marks on stories, build rows, the project's
last live check, and a note when a mark is cleared. It asks the forge which
commit a run built. `read_running` reports failures as `unknown`, `check_live`
returns None on failure, and neither raises.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlmodel import Session, select

from . import forge_errors, pods
from .forge import ForgeUnsupported, forge_for
from .models import Build, Project, Repo, Story, StoryStatus, utcnow
from .review_cadence import primary_checkout, run_git
from .schemas import as_utc_iso
from .target_branch import story_target_branch

log = logging.getLogger(__name__)

FORGE_TIMEOUT_S = 10.0
_RUN_TAG = re.compile(r"^\d{8}-(\d+)$")
_FULL_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


class DeploymentReader(Protocol):
    def list_deployments(self, namespace: str) -> list[dict]: ...


class RealDeploymentReader:
    """Kubernetes-client backed reader (lazy import, in-cluster config)."""

    def __init__(self) -> None:
        from kubernetes import client, config

        config.load_incluster_config()
        self._client = client
        self._apps = client.AppsV1Api()

    def list_deployments(self, namespace: str) -> list[dict]:
        resp = self._apps.list_namespaced_deployment(namespace)
        data = self._client.ApiClient().sanitize_for_serialization(resp)
        return list((data or {}).get("items") or [])


_reader_factory: Callable[[], DeploymentReader] = RealDeploymentReader


def set_reader_factory(factory: Callable[[], DeploymentReader] | None) -> None:
    """Tests inject a fake reader here (None restores the real one)."""
    global _reader_factory
    _reader_factory = factory or RealDeploymentReader


@dataclass
class LiveResult:
    status: str  # "ok" | "unknown"
    reason: str | None = None
    entries: list[dict[str, Any]] = field(default_factory=list)


def split_image(image: str) -> tuple[str, str | None]:
    """(repo, tag): split on the last ':' after the last '/'; a digest has no tag."""
    ref = image.strip()
    digest = "@" in ref
    if digest:
        ref = ref.split("@", 1)[0]
    head, sep, last = ref.rpartition("/")
    if ":" in last:
        name, tag = last.rsplit(":", 1)
        ref, tag = f"{head}{sep}{name}", (tag or None)
        return ref, (None if digest else tag)
    return ref, None


def _entry(namespace: str, deployment: str | None, container: str | None,
           repo: str | None, tag: str | None, sha: str | None, reason: str | None) -> dict:
    return {
        "namespace": namespace,
        "deployment": deployment,
        "container": container,
        "image_repo": repo,
        "tag": tag,
        "commit_sha": sha,
        "unknown_reason": reason,
    }


def _status_of(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def read_running(session: Session, project: Project) -> LiveResult:
    """Running images per live namespace, mapped to build commits. Never raises."""
    try:
        return _read_running(session, project)
    except Exception as e:  # noqa: BLE001 - the contract is never to raise
        log.warning("live read failed", exc_info=True)
        return LiveResult("unknown", f"live read failed: {e}")


def _read_running(session: Session, project: Project) -> LiveResult:
    try:
        namespaces = [n for n in json.loads(project.live_namespaces or "[]") if n]
    except ValueError:
        namespaces = []
    if not namespaces:
        return LiveResult("unknown", "no live_namespaces")
    if _reader_factory is RealDeploymentReader and not pods.in_cluster():
        return LiveResult("unknown", "no in-cluster token")
    try:
        reader = _reader_factory()
    except Exception as e:  # noqa: BLE001
        log.warning("live reader init failed", exc_info=True)
        return LiveResult("unknown", f"reader unavailable: {e}")

    builds = session.exec(select(Build).where(Build.project_id == project.id)).all()
    by_tag: dict[str, list[Build]] = {}
    for b in builds:
        by_tag.setdefault(b.tag, []).append(b)

    entries: list[dict] = []
    failed: list[str] = []
    for ns in namespaces:
        try:
            deployments = reader.list_deployments(ns)
        except Exception as e:  # noqa: BLE001 - one namespace never sinks the rest
            log.warning("live read of namespace %s failed", ns, exc_info=True)
            reason = (
                f"rbac forbidden (403) in {ns}"
                if _status_of(e) == 403
                else f"read failed in {ns}: {e}"
            )
            failed.append(reason)
            entries.append(_entry(ns, None, None, None, None, None, reason))
            continue
        for dep in deployments:
            dep_name = (dep.get("metadata") or {}).get("name")
            containers = (((dep.get("spec") or {}).get("template") or {}).get("spec") or {}).get(
                "containers"
            ) or []
            for c in containers:
                repo, tag = split_image(c.get("image") or "")
                sha = None
                reason = None
                if tag is None:
                    reason = "no tag (digest or latest-less image)"
                else:
                    match = next(
                        (b for b in by_tag.get(tag, []) if split_image(b.image)[0] == repo), None
                    )
                    if match is None:
                        reason = "tag without a build row"
                    else:
                        sha = match.commit_sha
                entries.append(_entry(ns, dep_name, c.get("name"), repo, tag, sha, reason))
    if failed and len(failed) == len(namespaces):
        return LiveResult("unknown", "; ".join(failed), entries)
    return LiveResult("ok", None, entries)


def check_live(
    session: Session,
    project: Project,
    *,
    write: bool = True,
    marks_only: bool = False,
    landed: dict[str, str] | None = None,
) -> tuple[dict[str, dict], dict[str, str | None]] | None:
    """Mark landed stories live and record the per-repo live state. Never raises.

    Returns (state per repo, {story id: running tag, or None for a cleared mark});
    None when the check itself failed. write=False changes nothing; marks_only
    writes live_at, live_version and Build rows alone; `landed` supplies commits
    of stories whose landed_sha is not stored yet (both for the backfill)."""
    project_id = project.id
    try:
        return _check_live(session, project, write, marks_only, landed or {})
    except Exception:  # noqa: BLE001 - the contract is never to raise
        log.warning("live check failed for project %s", project_id, exc_info=True)
        session.rollback()
        return None


def project_repos(session: Session, project: Project) -> list[Repo]:
    try:
        extra = [r for r in json.loads(project.extra_repo_ids or "[]") if r]
    except ValueError:
        extra = []
    ids = list(dict.fromkeys([project.primary_repo_id, *extra]))
    return [r for i in ids if i and (r := session.get(Repo, i)) is not None]


def newest_build(session: Session, repo_name: str) -> Build | None:
    """The latest build of a repo by name; an extra repo's builds carry its owning project's id."""
    return session.exec(
        select(Build).where(Build.repo == repo_name).order_by(Build.built_at.desc()).limit(1)
    ).first()


def _run_start(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def _run_of_tag(tag: str, run: dict, merge_sha: str | None = None) -> tuple[str, datetime] | None:
    """(commit, start) of the run a `YYYYMMDD-<run id>` tag names; None if the run
    cannot have built it.

    A `pull_request` run counts only with its PR's merge commit, never its
    `head_sha`. Premise (not checked here): the landing run builds from main right
    after the merge, so the image contains at least the merge commit; the answer
    can be too careful, never too optimistic."""
    built_from = merge_sha if run.get("event") == "pull_request" else run.get("head_sha")
    sha = str(built_from or "")
    at = _run_start(run.get("started_at"))
    if not _FULL_SHA.fullmatch(sha) or at is None:
        return None
    day = tag.split("-", 1)[0]
    if day not in {(at + timedelta(days=d)).strftime("%Y%m%d") for d in (0, 1)}:
        return None
    return sha, at


def _resolve_tags(
    session: Session, project: Project, primary: Repo, entries: list[dict]
) -> tuple[list[Build], str | None]:
    """Fill in the commit of unreported run-id tags from the forge.

    Returns the new (not yet added) Build rows and why a lookup failed. The
    session holds no connection while the forge is called."""
    repo_name, project_id = primary.name, project.id
    open_entries = [
        e for e in entries if not e["commit_sha"] and e["tag"] and _RUN_TAG.match(e["tag"])
    ]
    found: dict[str, str] = {}
    lookups: dict[str, str] = {}
    for e in open_entries:
        row = session.exec(
            select(Build).where(Build.repo == repo_name, Build.tag == e["tag"])
        ).first()
        if row is not None:
            found[e["tag"]] = row.commit_sha
        else:
            lookups.setdefault(e["tag"], e["image_repo"])
    rows: list[Build] = []
    error = None
    base, slug, token_file = project.pr_api_base, project.pr_repo, project.pr_token_file
    if lookups and base and slug and token_file:
        try:
            forge = forge_for(project)
            session.commit()
            token = forge_errors.read_token(token_file)
        except ForgeUnsupported:
            lookups = {}
        except Exception as e:  # noqa: BLE001 - reads as unknown
            error, lookups = f"forge lookup failed: {e}", {}
        for tag, image_repo in lookups.items():
            try:
                run = forge.workflow_run(
                    base, slug, token, int(_RUN_TAG.match(tag).group(1)), FORGE_TIMEOUT_S
                )
                merge_sha = None
                if run and run.get("event") == "pull_request" and run.get("pull"):
                    try:
                        pull = forge.get_pull(base, slug, token, run["pull"], FORGE_TIMEOUT_S)
                    except Exception as e:
                        if getattr(e, "http_status", None) != 404:
                            raise
                    else:
                        if pull.get("merged"):
                            merge_sha = pull.get("merge_commit_sha")
            except ForgeUnsupported:
                break
            except Exception as e:  # noqa: BLE001 - reads as unknown
                error = f"forge lookup failed for tag {tag}: {e}"
                continue
            built = _run_of_tag(tag, run, merge_sha) if run is not None else None
            if built is None:
                continue
            found[tag] = built[0]
            rows.append(
                Build(
                    project_id=project_id, repo=repo_name, commit_sha=built[0],
                    image=f"{image_repo}:{tag}", tag=tag, built_at=built[1],
                )
            )
    for e in open_entries:
        if e["tag"] in found:
            e["commit_sha"], e["unknown_reason"] = found[e["tag"]], None
    return rows, error


def _resolve_commit(checkout: str, sha: str) -> str:
    code, out = run_git(checkout, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
    return out if code == 0 else ""


def _contained(
    session: Session, project: Project, checkout: str, branch: str, running: list[tuple[str, str]]
) -> tuple[set[str], str | None]:
    """The commits every running commit [(sha, tag)] contains, or why git cannot tell."""
    from . import workspaces
    from .forge import project_push_env

    code, shallow = run_git(checkout, "rev-parse", "--is-shallow-repository")
    if code != 0 or shallow != "false":
        return set(), "the checkout is shallow or unreadable"
    missing = [tag for sha, tag in running if not _resolve_commit(checkout, sha)]
    if missing:
        repo = session.get(Repo, project.primary_repo_id)
        workspaces.fetch_branch(checkout, branch, repo, project_push_env(project))
        missing = [tag for sha, tag in running if not _resolve_commit(checkout, sha)]
    if missing:
        return set(), f"running commit of tag {missing[0]} is not in the checkout"
    contained: set[str] | None = None
    for sha, _ in running:
        code, out = run_git(checkout, "rev-list", sha)
        if code != 0:
            return set(), "git ancestry check failed (stale or missing clone)"
        found = set(out.split())
        contained = found if contained is None else contained & found
    return contained or set(), None


def _check_live(
    session: Session,
    project: Project,
    write: bool,
    marks_only: bool,
    landed: dict[str, str],
) -> tuple[dict[str, dict], dict[str, str | None]]:
    result = read_running(session, project)
    primary = session.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
    rows: list[Build] = []
    lookup_error = None
    if result.status == "ok" and primary is not None:
        rows, lookup_error = _resolve_tags(session, project, primary, result.entries)
    builds = [*session.exec(select(Build).where(Build.project_id == project.id)).all(), *rows]
    repo_of = {b.commit_sha: b.repo for b in builds}
    if primary is not None:
        repo_of.update(
            {e["commit_sha"]: primary.name for e in result.entries
             if e["commit_sha"] and e["commit_sha"] not in repo_of}
        )
    # a namespace that could not be read may run anything
    unread = "; ".join(e["unknown_reason"] for e in result.entries if e["deployment"] is None)
    state: dict[str, dict] = {}
    running_of: dict[str, list[tuple[str, str]]] = {}
    for repo in project_repos(session, project):
        running: dict[str, str] = {}
        image = None
        for e in result.entries:
            sha = e.get("commit_sha")
            if sha and repo_of.get(sha) == repo.name:
                running.setdefault(sha, e.get("tag"))
                if image is None:
                    image = f"{e.get('image_repo')}:{e.get('tag')}"
        running_of[repo.name] = list(running.items())
        known = {split_image(b.image)[0] for b in builds if b.repo == repo.name}
        unresolved = next(
            (e for e in result.entries if not e["commit_sha"] and e["image_repo"] in known), None
        )
        is_primary = primary is not None and repo.id == primary.id
        if result.status != "ok":
            status, reason = "unknown", result.reason or "live state unknown"
        elif unread:
            status, reason = "unknown", unread
        elif is_primary and lookup_error:
            status, reason = "unknown", lookup_error
        elif unresolved is not None:
            status, reason = "unknown", (
                f"unresolved tag {unresolved['tag'] or '(none)'} of {unresolved['image_repo']}"
            )
        elif not running:
            status, reason = "unknown", "no running build for repo"
        else:
            status, reason = "ok", None
        state[repo.name] = {
            "status": status,
            "reason": reason,
            "running_commits": list(running),
            "running_image": image,
        }

    changes: dict[str, str | None] = {}
    if write:
        session.add_all(rows)
    entry = state.get(primary.name) if primary is not None else None
    if entry is not None and entry["status"] == "ok":
        found = primary_checkout(session, project)
        if found is None:
            entry["status"], entry["reason"] = "unknown", "no checkout for primary repo"
        else:
            running = running_of[primary.name]
            contained, problem = _contained(session, project, *found, running)
            if problem:
                entry["status"], entry["reason"] = "unknown", problem
            else:
                changes = _mark_stories(
                    session, project, found[0], contained, running[0][1], landed
                )
    if write:
        _apply_marks(session, changes, notes=not marks_only)
        if not marks_only:
            project.live_check = json.dumps(
                {"checked_at": as_utc_iso(utcnow()), "repos": state}
            )
            session.add(project)
        session.commit()
    return state, changes


def _mark_stories(
    session: Session,
    project: Project,
    checkout: str,
    contained: set[str],
    version: str,
    landed: dict[str, str],
) -> dict[str, str | None]:
    """{story id: version to mark live with, or None to clear the mark}."""
    stories = session.exec(
        select(Story).where(Story.project_id == project.id, Story.status == StoryStatus.DONE)
    ).all()
    changes: dict[str, str | None] = {}
    for story in stories:
        sha = landed.get(story.id) or story.landed_sha
        if not sha and story.merged_sha and story_target_branch(session, story):
            sha = story.merged_sha
        if not sha:
            continue
        inside = sha in contained
        if not inside and (story.live_at is not None or len(sha) < 40):
            full = _resolve_commit(checkout, sha)
            if not full:
                continue  # git cannot tell: leave the story alone
            inside = full in contained
        if inside and (story.live_at is None or story.live_version is None):
            changes[story.id] = version
        elif not inside and story.live_at is not None:
            changes[story.id] = None
    return changes


def _apply_marks(session: Session, changes: dict[str, str | None], *, notes: bool) -> None:
    from .runner import record_event

    for story_id, version in changes.items():
        story = session.get(Story, story_id)
        if version is not None:
            story.live_at = story.live_at or utcnow()
            story.live_version = story.live_version or version
        else:
            if notes:
                record_event(
                    session,
                    story_id,
                    "note",
                    {"live_cleared": True, "live_version": story.live_version,
                     "feedback": False},
                )
            story.live_at = None
            story.live_version = None
        session.add(story)


def story_live_state(
    story: Story, *, proven_sha: str | None = None, is_live: bool | None = None
) -> str | None:
    """live / shadow / off / not_live / unknown from the story's own fields; None unless done.

    For a dry run: `proven_sha` counts like landed_sha, `is_live` overrides the live mark."""
    if is_live is None:
        is_live = story.live_at is not None
    if is_live:
        return story.live_when_state if story.live_when_state in ("shadow", "off") else "live"
    if story.status != StoryStatus.DONE:
        return None
    return "not_live" if story.landed_sha or proven_sha else "unknown"


def project_live(session: Session, project: Project) -> dict:
    """Per-repo live state next to the newest built tag (read-only; never raises)."""
    checked_at = None
    entries: dict = {}
    try:
        data = json.loads(project.live_check or "{}")
        if isinstance(data, dict):
            checked_at = data.get("checked_at")
            if isinstance(data.get("repos"), dict):
                entries = data["repos"]
    except ValueError:
        pass
    rows = []
    try:
        repos = project_repos(session, project)
    except Exception:  # noqa: BLE001 - the contract is never to raise
        log.warning("live payload failed for project %s", project.id, exc_info=True)
        repos = []
    for repo in repos:
        e = entries.get(repo.name)
        if not isinstance(e, dict):
            e = {"status": "unknown", "reason": "live state not checked yet"}
        image = e.get("running_image")
        newest = newest_build(session, repo.name)
        rows.append({
            "repo": repo.name,
            "primary": repo.id == project.primary_repo_id,
            "status": e.get("status") or "unknown",
            "reason": e.get("reason"),
            "running_image": image,
            "running_tag": split_image(image)[1] if image else None,
            "newest_build": (
                {
                    "tag": newest.tag,
                    "commit_sha": newest.commit_sha,
                    "built_at": as_utc_iso(newest.built_at),
                }
                if newest is not None
                else None
            ),
        })
    return {"checked_at": checked_at, "repos": rows}
