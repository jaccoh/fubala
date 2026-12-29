"""Retention for the data volume: stale worktrees and branches, old headless
transcripts, `.bak-*` db copies and the home tool caches.

`plan()` selects without deleting (the dry run behind the preview route);
`sweep()` re-checks every story right before it deletes. A story that is in
flight, at a gate, landing or still retryable (backlog, failed) is never
touched.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from . import discards, workspaces
from .models import Project, Story, StoryEvent, StoryStatus
from .workspaces import WORKTREE_DIR, WorkspaceError, scrub_child_env

log = logging.getLogger(__name__)

PROTECTED = {
    StoryStatus.QUEUED,
    StoryStatus.IN_PROGRESS,
    StoryStatus.AI_REVIEW,
    StoryStatus.EXECUTING,
    StoryStatus.HUMAN_REVIEW,
    StoryStatus.LANDING,
}
# may be retried, so their worktree and transcripts stay
RETRYABLE = {StoryStatus.BACKLOG, StoryStatus.FAILED, StoryStatus.BLOCKED}
OLD_ENOUGH = {StoryStatus.DONE, StoryStatus.SUPERSEDED}
AREAS = ("worktrees", "headless", "db_backups", "caches")
GIB = 1024**3
CACHE_CMD_TIMEOUT = 900


@dataclass
class Plan:
    candidates: list[dict[str, Any]] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=lambda: dict.fromkeys(AREAS, 0))

    def add(self, **candidate: Any) -> None:
        self.candidates.append(candidate)
        self.totals[candidate["area"]] += candidate["bytes"]

    def drop_worktrees(self, keys: set[tuple[str, str]]) -> None:
        for c in list(self.candidates):
            if c["area"] == "worktrees" and (c["root"], c["story_id"]) in keys:
                self.candidates.remove(c)
                self.totals[c["area"]] -= c["bytes"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidates": self.candidates,
            "totals": self.totals,
            "total_bytes": sum(self.totals.values()),
        }


def tree_size(path: Path) -> int:
    """Bytes under `path` (a file counts as itself); symlinks are not followed."""
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
    except OSError:
        return 0
    total = 0
    stack = [str(path)]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None


def _data_dir() -> Path:
    from .runner import config_data_dir

    return config_data_dir()


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _roots(db: Session) -> list[Path]:
    seen: dict[str, Path] = {}
    for project in db.exec(select(Project)).all():
        root = Path(project.root)
        if root.is_dir():
            seen.setdefault(str(root.resolve()), root.resolve())
    return list(seen.values())


def _status(engine: Engine, story_id: str) -> str | None:
    with Session(engine) as db:
        story = db.get(Story, story_id)
    return story.status if story else None


def _blocked(engine: Engine, story_id: str, running: set[str]) -> bool:
    """True when the story must not be touched right now (fresh DB read)."""
    if story_id in running:
        return True
    status = _status(engine, story_id)
    return status in PROTECTED or status in RETRYABLE


def _branch_ids(repo: Path) -> dict[str, datetime | None]:
    """story id -> committer date of the head of each `fubala/<id>` branch."""
    try:
        out = workspaces._git(
            repo,
            "for-each-ref",
            "--format=%(refname:short) %(committerdate:unix)",
            "refs/heads/fubala/",
        )
    except WorkspaceError:
        return {}
    ids: dict[str, datetime | None] = {}
    for line in out.splitlines():
        name, _, stamp = line.partition(" ")
        if name.startswith("fubala/") and stamp.strip().isdigit():
            ids[name.removeprefix("fubala/")] = datetime.fromtimestamp(int(stamp), UTC)
    return ids


def _plan_worktrees(db: Session, days: int, running: set[str], now: datetime, plan: Plan) -> None:
    cutoff = now - timedelta(days=days)
    for repo in _roots(db):
        dirs: dict[str, list[Path]] = {}
        for base in (repo, repo.parent):
            wt_root = base / WORKTREE_DIR
            if wt_root.is_dir():
                for d in sorted(wt_root.iterdir()):
                    if d.is_dir() and not d.is_symlink():
                        dirs.setdefault(d.name, []).append(d)
        branches = _branch_ids(repo)
        for sid in sorted(set(dirs) | set(branches)):
            if sid in running:
                continue
            story = db.get(Story, sid)
            if story is None:
                times = [t for t in (_mtime(d) for d in dirs.get(sid, [])) if t]
                stamp = max(times) if times else branches.get(sid)
                reason = "orphan: no story row"
            elif story.status in OLD_ENOUGH:
                stamp = _aware(story.updated_at)
                reason = f"{story.status} since {stamp:%Y-%m-%d}"
            else:
                continue
            if stamp is None or stamp >= cutoff:
                continue
            paths = dirs.get(sid, [])
            plan.add(
                area="worktrees",
                path=str(paths[0]) if paths else f"refs/heads/fubala/{sid}",
                story_id=sid,
                reason=f"{reason}, older than {days} days",
                bytes=sum(tree_size(d) for d in paths),
                root=str(repo),
            )


def _served_transcript(db: Session, story_id: str) -> str | None:
    """The path the newest `headless_transcript` event points at (what
    GET /stories/{id}/headless-transcript serves)."""
    import json

    events = db.exec(
        select(StoryEvent)
        .where(StoryEvent.story_id == story_id, StoryEvent.data.contains("headless_transcript"))
        .order_by(StoryEvent.id.desc())
    ).all()
    for event in events:
        try:
            data = json.loads(event.data or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("headless_transcript"):
            path = data.get("path")
            if isinstance(path, str) and path:
                return path
    return None


def _plan_headless(db: Session, days: int, running: set[str], now: datetime, plan: Plan) -> None:
    base = _data_dir() / "headless"
    if not base.is_dir():
        return
    cutoff = now - timedelta(days=days)
    for d in sorted(base.iterdir()):
        if not d.is_dir() or d.is_symlink() or d.name in running:
            continue
        files = [f for f in d.iterdir() if f.is_file() or f.is_symlink()]
        times = [t for t in (_mtime(f) for f in files) if t]
        story = db.get(Story, d.name)
        if story is not None and (story.status in PROTECTED or story.status in RETRYABLE):
            continue
        if times and max(times) >= cutoff:
            continue
        keep = None
        if story is not None:
            served = _served_transcript(db, d.name)
            keep = Path(served).resolve() if served else None
        for f in files:
            if keep is not None and f.resolve() == keep:
                continue
            plan.add(
                area="headless",
                path=str(f),
                story_id=d.name,
                reason=("orphan: no story row" if story is None else "not the served transcript")
                + f", older than {days} days",
                bytes=tree_size(f),
            )


def _plan_db_backups(days: int, now: datetime, plan: Plan) -> None:
    from .config import get_settings

    db_path = Path(get_settings().database_path)
    cutoff = now - timedelta(days=days)
    for f in sorted(db_path.parent.glob(f"{db_path.name}.bak-*")):
        if f.name.endswith(("-wal", "-shm")) or not f.is_file():
            continue
        stamp = _mtime(f)
        if stamp is not None and stamp < cutoff:
            plan.add(
                area="db_backups",
                path=str(f),
                story_id=None,
                reason=f"backup older than {days} days",
                bytes=tree_size(f),
            )


def _cache_dirs() -> tuple[Path, Path]:
    home = _home()
    return home / ".cache", home / ".npm"


def _cache_bytes() -> int:
    return sum(tree_size(p) for p in _cache_dirs())


def _plan_caches(limit_gib: float, plan: Plan) -> None:
    size = _cache_bytes()
    limit = int(limit_gib * GIB)
    if size > limit:
        plan.add(
            area="caches",
            path=", ".join(str(p) for p in _cache_dirs()),
            story_id=None,
            reason=(
                f"{size} bytes over the {limit} byte limit: would run uv cache prune "
                "and npm cache verify, then clean both when no story is running"
            ),
            bytes=size,
        )


def plan(engine: Engine, settings: dict[str, Any], running: set[str]) -> Plan:
    """What a sweep would remove right now. Deletes nothing."""
    now = datetime.now(UTC)
    out = Plan()
    with Session(engine) as db:
        _plan_worktrees(db, int(settings["retention_worktree_days"]), running, now, out)
        _plan_headless(db, int(settings["retention_headless_days"]), running, now, out)
        subjects = {
            (c["root"], c["story_id"]): discards.load(db, c["story_id"], c["root"])
            for c in out.candidates
            if c["area"] == "worktrees"
        }
    # git runs outside the session; unmerged code without a record is kept
    kept = [subject for subject in subjects.values() if discards.pending(subject)]
    out.drop_worktrees({(subject.root, subject.story_id) for subject in kept})
    _plan_db_backups(int(settings["retention_db_backup_days"]), now, out)
    _plan_caches(float(settings["retention_cache_limit_gib"]), out)
    return out


def _run_cache_cmd(argv: list[str], env: dict[str, str], home: Path) -> None:
    root = home.resolve()
    for var in ("UV_CACHE_DIR", "npm_config_cache"):
        if not Path(env.get(var, "")).resolve().is_relative_to(root):
            log.warning("retention: %s outside %s, refusing %s", var, root, " ".join(argv))
            return
    if shutil.which(argv[0]) is None:
        log.info("retention: %s not installed, skipping %s", argv[0], " ".join(argv))
        return
    try:
        res = subprocess.run(
            argv,
            env={**(scrub_child_env(dict(os.environ)) or {}), **env},
            capture_output=True,
            text=True,
            timeout=CACHE_CMD_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("retention: %s failed: %s", " ".join(argv), e)
        return
    if res.returncode != 0:
        log.warning("retention: %s exited %s: %s", " ".join(argv), res.returncode, res.stderr[:200])


def _sweep_caches(limit_gib: float, running: set[str]) -> int:
    """Trim the home caches; returns the bytes freed."""
    limit = int(limit_gib * GIB)
    before = _cache_bytes()
    if before <= limit:
        return 0
    cache, npm = _cache_dirs()
    env = {"UV_CACHE_DIR": str(cache / "uv"), "npm_config_cache": str(npm)}
    log.info("retention: caches at %d bytes, limit %d: prune", before, limit)
    _run_cache_cmd(["uv", "cache", "prune"], env, _home())
    _run_cache_cmd(["npm", "cache", "verify"], env, _home())
    size = _cache_bytes()
    if size > limit and not running:
        log.info("retention: caches still at %d bytes: clean", size)
        _run_cache_cmd(["uv", "cache", "clean"], env, _home())
        _run_cache_cmd(["npm", "cache", "clean", "--force"], env, _home())
        size = _cache_bytes()
    if size > limit:
        log.warning("retention: caches still %d bytes over the %d byte limit", size - limit, limit)
    return max(before - size, 0)


def sweep(engine: Engine, settings: dict[str, Any], running: set[str]) -> dict[str, dict[str, int]]:
    """Run the retention sweep; returns `{area: {count, bytes}}`."""
    selected = plan(engine, settings, running)
    done = {a: {"count": 0, "bytes": 0} for a in AREAS}
    pruned: set[str] = set()
    for c in selected.candidates:
        area, sid = c["area"], c["story_id"]
        if area == "caches":
            continue
        if sid is not None and _blocked(engine, sid, running):
            log.info("retention: skip %s, story %s is in use", c["path"], sid)
            continue
        try:
            if area == "worktrees":
                if not discards.remove(engine, sid, c["root"]):
                    continue
                # an unregistered dir survives `git worktree remove`; one
                # that still holds code is kept
                with Session(engine) as db:
                    subject = discards.load(db, sid, c["root"])
                if discards.pending(subject):
                    continue
                root = Path(c["root"])
                for d in (root / WORKTREE_DIR / sid, root.parent / WORKTREE_DIR / sid):
                    shutil.rmtree(d, ignore_errors=True)
                pruned.add(c["root"])
            else:
                Path(c["path"]).unlink()
        except (OSError, WorkspaceError) as e:
            log.warning("retention: could not remove %s: %s", c["path"], e)
            continue
        log.info("retention: removed %s (%s): %s bytes", c["path"], area, c["bytes"])
        done[area]["count"] += 1
        done[area]["bytes"] += c["bytes"]
    for root in sorted(pruned):
        try:
            workspaces._git(Path(root), "worktree", "prune")
        except WorkspaceError as e:
            log.warning("retention: worktree prune failed in %s: %s", root, e)
    base = _data_dir() / "headless"
    if base.is_dir():
        for d in base.iterdir():
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
    freed = _sweep_caches(float(settings["retention_cache_limit_gib"]), running)
    if freed:
        done["caches"] = {"count": 1, "bytes": freed}
    log.info(
        "retention sweep: %s; total %d bytes",
        ", ".join(f"{a} {v['count']} removed {v['bytes']} bytes" for a, v in done.items()),
        sum(v["bytes"] for v in done.values()),
    )
    return done


def disk_usage(engine: Engine) -> dict[str, Any]:
    """Bytes per area; walks the trees, so it can take seconds."""
    from .config import get_settings

    with Session(engine) as db:
        roots = _roots(db)
    repos: dict[str, int] = {}
    for root in roots:
        size = tree_size(root)
        legacy = root.parent / WORKTREE_DIR
        if legacy.is_dir():
            size += tree_size(legacy)
        repos[str(root)] = size
    db_bytes: int | None = None
    if engine.dialect.name == "sqlite":
        db_path = Path(get_settings().database_path)
        db_bytes = sum(tree_size(f) for f in db_path.parent.glob(f"{db_path.name}*") if f.is_file())
    return {
        "repos": {"roots": repos, "total": sum(repos.values())},
        "headless": tree_size(_data_dir() / "headless"),
        "home_caches": _cache_bytes(),
        "db": db_bytes,
        "db_location": "file" if db_bytes is not None else "external",
    }
