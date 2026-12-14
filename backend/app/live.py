"""Read-only view of the images running in a project's live namespaces.

Only get/list calls are made; Fubala does not deploy. Every failure turns into
an `unknown` result with a reason and never raises.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlmodel import Session, col, select

from . import pods
from .models import Build, Project, Repo, Story, StoryStatus, utcnow
from .review_cadence import primary_checkout, run_git
from .schemas import as_utc_iso

log = logging.getLogger(__name__)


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


def check_live(session: Session, project: Project) -> None:
    """Mark landed stories live and record the per-repo live state. Never raises."""
    try:
        _check_live(session, project)
    except Exception:  # noqa: BLE001 - the contract is never to raise
        log.warning("live check failed for project %s", project.id, exc_info=True)
        session.rollback()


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


def _ancestor_code(checkout: str, sha: str, commit: str) -> int | None:
    try:
        code, _ = run_git(checkout, "merge-base", "--is-ancestor", sha, commit)
    except Exception:  # noqa: BLE001 - a git hiccup reads as unknown
        log.warning("merge-base failed in %s", checkout, exc_info=True)
        return None
    return code


def _check_live(session: Session, project: Project) -> None:
    result = read_running(session, project)
    builds = session.exec(select(Build).where(Build.project_id == project.id)).all()
    repo_of = {b.commit_sha: b.repo for b in builds}
    state: dict[str, dict] = {}
    commits_of: dict[str, list[str]] = {}
    for repo in project_repos(session, project):
        commits: list[str] = []
        image = None
        for e in result.entries:
            sha = e.get("commit_sha")
            if sha and repo_of.get(sha) == repo.name:
                if sha not in commits:
                    commits.append(sha)
                if image is None:
                    image = f"{e.get('image_repo')}:{e.get('tag')}"
        commits_of[repo.name] = commits
        if result.status != "ok":
            status, reason = "unknown", result.reason or "live state unknown"
        elif not commits:
            status, reason = "unknown", "no running build for repo"
        else:
            status, reason = "ok", None
        state[repo.name] = {
            "status": status,
            "reason": reason,
            "running_commits": commits,
            "running_image": image,
        }

    primary = session.get(Repo, project.primary_repo_id) if project.primary_repo_id else None
    entry = state.get(primary.name) if primary is not None else None
    if entry is not None and entry["status"] == "ok":
        found = primary_checkout(session, project)
        if found is None:
            entry["status"], entry["reason"] = "unknown", "no checkout for primary repo"
        else:
            stories = session.exec(
                select(Story).where(
                    Story.project_id == project.id,
                    Story.status == StoryStatus.DONE,
                    col(Story.landed_sha).is_not(None),
                    col(Story.live_at).is_(None),
                )
            ).all()
            for story in stories:
                codes = [
                    _ancestor_code(found[0], story.landed_sha, c)
                    for c in commits_of[primary.name]
                ]
                if any(c not in (0, 1) for c in codes):
                    entry["status"] = "unknown"
                    entry["reason"] = "git ancestry check failed (stale or missing clone)"
                    break
                if all(c == 0 for c in codes):
                    story.live_at = utcnow()
                    session.add(story)

    project.live_check = json.dumps({"checked_at": as_utc_iso(utcnow()), "repos": state})
    session.add(project)
    session.commit()


def story_live_state(story: Story) -> str | None:
    """live / not_live / unknown from the story's own fields; None unless done."""
    if story.live_at is not None:
        return "live"
    if story.status != StoryStatus.DONE:
        return None
    return "not_live" if story.landed_sha else "unknown"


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
