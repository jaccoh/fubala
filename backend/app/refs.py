"""Story refs: read-only copies of files from sibling projects (or another
story's approved spec) that a spec or code session may read.

Mechanism: a per-run directory `<data dir>/refs/<story id>/` OUTSIDE every git
tree, filled by the backend with `git show` (the sibling checkout is never
touched). A copy outside the repo cannot show up in a diff, a snapshot bundle
or a commit, so no commit guard is needed, and runs of other stories never see
it. Sessions get exactly that directory: `--add-dir` for the CLI,
a tar to /work/refs in a worker pod."""

from __future__ import annotations

import fnmatch
import io
import json
import logging
import re
import shutil
import tarfile
from pathlib import Path, PurePosixPath

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from . import mirrors, settings_store, workspaces
from .models import Project, Repo, Story, StoryEvent, StoryStatus

REF_FILE_CAP = 16_000  # bytes per file, same budget as the context files
STORY_PREFIX = "story:"
REPO_PREFIX = "repo:"
UNBLOCKS_PREFIX = "unblocks:"
SPEC_APPROVED = (StoryStatus.EXECUTING, StoryStatus.LANDING, StoryStatus.DONE)
_REGULAR_MODES = ("100644", "100755")


log = logging.getLogger(__name__)


class RefError(ValueError):
    """An invalid or unstageable ref; the message names the ref."""


def refs_base() -> Path:
    from .runner import config_data_dir  # lazy: runner imports this module

    return config_data_dir() / "refs"


def parse_repo(ref: str) -> tuple[str, str | None]:
    """(name, ref or None) of a `repo:<name>[@<ref>]` ref."""
    name, sep, git_ref = ref[len(REPO_PREFIX):].partition("@")
    name = name.strip()
    if not name:
        raise RefError(f"ref {ref!r}: empty repo name")
    if sep and not git_ref.strip():
        raise RefError(f"ref {ref!r}: empty ref after '@'")
    return name, (git_ref.strip() if sep else None)


def parse(ref: str) -> tuple[str, str]:
    """Syntax check: ("story", id) for `story:<id>`, ("repo", name) for
    `repo:<name>[@<ref>]` (split with parse_repo), else (project, path)."""
    if ref.startswith(REPO_PREFIX):
        return "repo", parse_repo(ref)[0]
    if ref.startswith(STORY_PREFIX):
        sid = ref[len(STORY_PREFIX):].strip()
        if not sid:
            raise RefError(f"ref {ref!r}: empty story id")
        return "story", sid
    if ref.startswith(UNBLOCKS_PREFIX):
        sid = ref[len(UNBLOCKS_PREFIX):].strip()
        if not sid:
            raise RefError(f"ref {ref!r}: empty story id")
        return "unblocks", sid
    project, sep, path = ref.partition(":")
    if not sep or not project.strip():
        raise RefError(f"ref {ref!r}: expected <project>:<path> or story:<id>")
    pure = PurePosixPath(path)
    if not path.strip() or path.startswith("/") or ".." in pure.parts:
        raise RefError(f"ref {ref!r}: the path must be relative, non-empty and without '..'")
    return project.strip(), path


def _find_repo(db: Session, key: str) -> Repo | None:
    return db.get(Repo, key) or db.exec(select(Repo).where(Repo.name == key)).first()


def _find_project(db: Session, key: str) -> Project | None:
    return db.get(Project, key) or db.exec(select(Project).where(Project.name == key)).first()


def validate(db: Session, own_project_id: str | None, refs: list[str]) -> list[str]:
    """Raise RefError for a bad ref; return the refs with surrounding space
    stripped and duplicates dropped."""
    out: list[str] = []
    for raw in refs:
        ref = raw.strip()
        project, path = parse(ref)
        if project == "story":
            if db.get(Story, path) is None:
                raise RefError(f"ref {ref!r}: unknown story")
        elif project == "unblocks":
            if db.get(Story, path) is None:
                raise RefError(f"ref {ref!r}: unknown story")
        elif project == "repo":
            if _find_repo(db, path) is None:
                raise RefError(f"ref {ref!r}: unknown repo")
        else:
            found = _find_project(db, project)
            if found is None:
                raise RefError(f"ref {ref!r}: unknown project")
            if found.id == own_project_id:
                raise RefError(f"ref {ref!r}: the story's own project cannot be a ref")
        if ref not in out:
            out.append(ref)
    return out


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.-]", "_", name) or "project"


def _default_sha(repo: Path) -> str:
    try:
        workspaces._git(repo, "fetch", "--quiet", "origin")  # best effort
    except workspaces.WorkspaceError:
        pass
    for candidate in (workspaces._remote_default_ref(repo, "origin"), "HEAD"):
        if not candidate:
            continue
        try:
            return workspaces._git(repo, "rev-parse", "--verify", f"{candidate}^{{commit}}").strip()
        except workspaces.WorkspaceError:
            continue
    raise RefError(f"no commit to read in {repo}")


def blob_size(db: Session, ref: str) -> int | None:
    """Bytes of the file a `<project>:<path>` ref names, or None on any git
    error. Reads the remote default ref (else HEAD) without fetching."""
    try:
        project, path = parse(ref)
        row = _find_project(db, project)
        if row is None or project in ("story", "repo", "unblocks"):
            return None
        repo = Path(row.root)
        for candidate in (workspaces._remote_default_ref(repo, "origin"), "HEAD"):
            if not candidate:
                continue
            try:
                return int(workspaces._git(repo, "cat-file", "-s", f"{candidate}:{path}").strip())
            except workspaces.WorkspaceError:
                continue
    except (RefError, OSError, ValueError, workspaces.WorkspaceError):
        pass
    return None


def size_warnings(db: Session, refs: list[str], cap: int) -> list[str]:
    out: list[str] = []
    for ref in refs:
        if ref.startswith((STORY_PREFIX, REPO_PREFIX, UNBLOCKS_PREFIX)):
            continue
        size = blob_size(db, ref)
        if size is not None and size > cap:
            out.append(
                f"ref '{ref}' is {size} bytes, over ref_file_cap_bytes ({cap}); "
                "it will be truncated"
            )
    return out


def _write(dest: Path, base: Path, data: str | bytes) -> None:
    if not dest.resolve().is_relative_to(base.resolve()):
        raise RefError(f"{dest.name}: escapes the refs directory")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data if isinstance(data, bytes) else data.encode())


def with_project_repos(db: Session, story_id: str, refs: list[str]) -> list[str]:
    """`refs` plus `repo:<name>` for each extra repo of the story's project.
    A repo the refs already name (also as `repo:<name>@<ref>`) is not added
    again; an id whose repo is gone is skipped with a warning."""
    story = db.get(Story, story_id)
    project = db.get(Project, story.project_id) if story and story.project_id else None
    if project is None:
        return list(refs)
    named = set()
    for ref in refs:
        if ref.startswith(REPO_PREFIX):
            repo = _find_repo(db, parse_repo(ref)[0])
            named.add(repo.name if repo else parse_repo(ref)[0])
    out = list(refs)
    for repo_id in json.loads(project.extra_repo_ids or "[]"):
        repo = db.get(Repo, repo_id)
        if repo is None:
            log.warning("project %s lists missing repo %s; skipped", project.id, repo_id)
        elif repo.name not in named:
            named.add(repo.name)
            out.append(f"{REPO_PREFIX}{repo.name}")
    return out


def stage(engine: Engine, story_id: str, refs: list[str]) -> tuple[Path, list[dict]]:
    """Copy every named ref into a fresh `<data>/refs/<story id>/`; return
    (dir, manifest). The manifest lists {ref, path (relative to dir), sha}.
    Raises RefError naming the ref that cannot be staged."""
    base = refs_base() / story_id
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    manifest: list[dict] = []
    try:
        cap = settings_store.load_settings(engine)["ref_file_cap_bytes"]
        with Session(engine) as db:
            for ref in with_project_repos(db, story_id, refs):
                project, path = parse(ref)
                if project == "unblocks":
                    continue  # a link to a story, not a file
                if project == "story":
                    manifest.append(_stage_story(db, base, ref, path))
                elif project == "repo":
                    manifest.append(_stage_repo(engine, db, story_id, base, ref))
                else:
                    manifest.append(_stage_file(db, base, ref, project, path, cap))
    except Exception:
        cleanup(story_id, engine)
        raise
    return base, manifest


def _spec_readable(target: Story, has_approved_event: bool) -> bool:
    if not (target.spec or "").strip():
        return False
    if target.status in SPEC_APPROVED:
        return True
    if target.status not in (StoryStatus.FAILED, StoryStatus.SUPERSEDED):
        return False
    return has_approved_event


def story_spec_readable(db: Session, target: Story) -> bool:
    """True when `target` holds approved spec text a `story:` ref may read.
    A failed or superseded story counts when a `spec_approved` event exists;
    the ref only needs the approved text. A spec approved and then reset by a
    later spec reject can still count while failed: accepted."""
    has_event = False
    if (target.spec or "").strip() and target.status in (
        StoryStatus.FAILED,
        StoryStatus.SUPERSEDED,
    ):
        has_event = (
            db.exec(
                select(StoryEvent.id).where(
                    StoryEvent.story_id == target.id, StoryEvent.kind == "spec_approved"
                )
            ).first()
            is not None
        )
    return _spec_readable(target, has_event)


def ref_wait_reasons(db: Session, stories: list[Story]) -> dict[str, str]:
    """Story id -> waiting reason (first unreadable `story:` ref, in list
    order); stories with nothing to wait for are left out. Two queries at most."""
    story_refs: dict[str, list[str]] = {}
    for story in stories:
        ids: list[str] = []
        for ref in json.loads(story.refs or "[]"):
            try:
                project, path = parse(ref)
            except RefError:
                continue
            if project == "story":
                ids.append(path)
        if ids:
            story_refs[story.id] = ids
    wanted = {i for ids in story_refs.values() for i in ids}
    if not wanted:
        return {}
    targets = {t.id: t for t in db.exec(select(Story).where(Story.id.in_(wanted)))}
    need_event = {
        t.id
        for t in targets.values()
        if (t.spec or "").strip()
        and t.status in (StoryStatus.FAILED, StoryStatus.SUPERSEDED)
    }
    approved: set[str] = set()
    if need_event:
        approved = set(
            db.exec(
                select(StoryEvent.story_id)
                .where(StoryEvent.story_id.in_(need_event), StoryEvent.kind == "spec_approved")
                .distinct()
            )
        )
    out: dict[str, str] = {}
    for sid, ids in story_refs.items():
        for path in ids:
            target = targets.get(path)
            if target is None:
                why = "unknown story"
            elif _spec_readable(target, target.id in approved):
                continue
            else:
                why = f"spec not approved (status {target.status})"
            out[sid] = f"waiting for ref story:{path}: {why}"
            break
    return out


def ref_wait_reason(db: Session, story: Story) -> str | None:
    """The first unreadable `story:` ref of `story` as a waiting reason."""
    return ref_wait_reasons(db, [story]).get(story.id)


def unreadable_ref_warnings(db: Session, refs: list[str]) -> list[str]:
    out: list[str] = []
    for ref in refs:
        if not ref.startswith(STORY_PREFIX):
            continue
        target = db.get(Story, ref[len(STORY_PREFIX):].strip())
        if target is not None and story_spec_readable(db, target):
            continue
        status = target.status if target is not None else "unknown"
        out.append(
            f"ref '{ref}' has no readable approved spec (status {status}); "
            "the story will wait until it does"
        )
    return out


def _stage_story(db: Session, base: Path, ref: str, sid: str) -> dict:
    story = db.get(Story, sid)
    if story is None:
        raise RefError(f"ref {ref!r}: unknown story")
    if not story_spec_readable(db, story):
        raise RefError(f"ref {ref!r}: that story has no approved spec yet")
    rel = f"story/{sid}.md"
    _write(base / rel, base, story.spec[:REF_FILE_CAP])
    return {"ref": ref, "path": rel, "sha": ""}


def _stage_file(db: Session, base: Path, ref: str, project: str, path: str, cap: int) -> dict:
    row = _find_project(db, project)
    if row is None:
        raise RefError(f"ref {ref!r}: unknown project")
    repo = Path(row.root)
    if not repo.is_dir():
        raise RefError(f"ref {ref!r}: project root {row.root} is unreachable")
    try:
        sha = _default_sha(repo)
        entry = workspaces._git(repo, "ls-tree", sha, "--", path).strip()
        meta = entry.split("\t", 1)[0].split()
        if len(meta) != 3 or meta[0] not in _REGULAR_MODES or meta[1] != "blob":
            raise RefError(f"ref {ref!r}: not a regular file in {row.name}")
        text = workspaces.git_bytes(repo, "show", f"{sha}:{path}").decode()
    except workspaces.WorkspaceError as e:
        raise RefError(f"ref {ref!r}: {e}") from None
    except UnicodeDecodeError:
        raise RefError(f"ref {ref!r}: not a text file") from None
    rel = f"{_safe_name(row.name)}/{path}"
    data = text.encode()
    entry_out = {"ref": ref, "path": rel, "sha": sha}
    if len(data) > cap:
        total = len(data)
        cut = data[:cap].decode(errors="ignore").encode()  # back off to a whole character
        marker = (
            f"\n[fubala: truncated at {len(cut)} of {total} bytes; "
            "use a repo:<name> ref for the full file or raise ref_file_cap_bytes]"
        )
        data = cut + marker.encode()
        entry_out["truncated"] = f"{len(cut)}/{total}"
    _write(base / rel, base, data)
    return entry_out


def _stage_repo(engine: Engine, db: Session, story_id: str, base: Path, ref: str) -> dict:
    name, git_ref = parse_repo(ref)
    repo = _find_repo(db, name)
    if repo is None:
        raise RefError(f"ref {ref!r}: unknown repo")
    story = db.get(Story, story_id)
    pins = json.loads((story.repo_pins if story else None) or "{}")
    try:
        if repo.name in pins:
            sha = mirrors.pin(repo, story_id, pins[repo.name])  # restore the pin ref
        else:
            mirrors.fetch(repo)
            sha = mirrors.pin(repo, story_id, git_ref)
            with Session(engine) as own:
                row = own.get(Story, story_id)
                if row is not None:
                    new = json.loads(row.repo_pins or "{}")
                    new[repo.name] = sha
                    row.repo_pins = json.dumps(new)
                    own.add(row)
                    own.commit()
        mirror = mirrors.mirror_path(repo)
        patterns = json.loads(repo.path_filter or "[]")
        cap_mb = settings_store.load_settings(engine)["repo_ref_max_mb"]
        listing = workspaces._git(mirror, "ls-tree", "-r", "-l", sha)
        total = 0
        for line in listing.splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if len(parts) == 4 and parts[3].isdigit() and (
                not patterns or any(fnmatch.fnmatchcase(path, p) for p in patterns)
            ):
                total += int(parts[3])
        if total > cap_mb * 1024 * 1024:
            raise RefError(
                f"ref {ref!r}: {total / 1024 / 1024:.1f} MB over repo_ref_max_mb ({cap_mb})"
            )
        rel = f"repo/{_safe_name(repo.name)}"
        dest = base / rel
        dest.mkdir(parents=True, exist_ok=True)
        _extract_archive(mirror, sha, [f":(glob){p}" for p in patterns], dest, base)
    except workspaces.WorkspaceError as e:
        raise RefError(f"ref {ref!r}: {e}") from None
    return {"ref": ref, "path": rel, "sha": sha}


def _extract_archive(mirror: Path, sha: str, pathspecs: list[str], dest: Path, base: Path) -> None:
    import subprocess

    proc = subprocess.run(
        ["git", "archive", "--format=tar", sha, *(["--", *pathspecs] if pathspecs else [])],
        cwd=mirror,
        capture_output=True,
        env=workspaces.git_env(),
    )
    if proc.returncode != 0:
        raise workspaces.WorkspaceError(proc.stderr.decode(errors="replace").strip())
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tar:
        for member in tar:
            if not member.isfile():  # skips symlinks, dirs, devices
                continue
            target = dest / member.name
            if not target.resolve().is_relative_to(dest.resolve()):
                continue
            fh = tar.extractfile(member)
            if fh is not None:
                _write(target, base, fh.read())


def cleanup(story_id: str, engine: Engine | None = None) -> None:
    shutil.rmtree(refs_base() / story_id, ignore_errors=True)
    if engine is None:
        return
    try:
        with Session(engine) as db:
            story = db.get(Story, story_id)
            pins = json.loads((story.repo_pins if story else None) or "{}")
            for name in pins:
                repo = _find_repo(db, name)
                if repo is None:
                    continue
                try:
                    mirrors.unpin(repo, story_id)
                except Exception as e:  # noqa: BLE001 - cleanup must not raise
                    log.warning("unpin %s for story %s failed: %s", name, story_id, e)
    except Exception as e:  # noqa: BLE001
        log.warning("repo unpin for story %s failed: %s", story_id, e)


def tar_bytes(directory: Path) -> bytes:
    """The directory as a tar of regular files only (no symlinks, no devices)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path in sorted(directory.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            tar.add(path, arcname=str(path.relative_to(directory)), recursive=False)
    return buf.getvalue()


def prompt_block(directory: Path, manifest: list[dict]) -> str:
    """The "References" prompt block: paths only, never the content."""
    lines = [
        "## References (read-only)",
        "These files are copies from other projects or stories. Read them with "
        "your file tools; never write to them, they are not part of the change.",
    ]
    for m in manifest:
        if m["ref"].startswith(REPO_PREFIX):
            lines.append(f"- {parse_repo(m['ref'])[0]} @ {m['sha']} : {directory / m['path']}")
        else:
            note = ""
            if m.get("truncated"):
                cut, _, total = m["truncated"].partition("/")
                note = f" (TRUNCATED: {cut} of {total} bytes)"
            lines.append(f"- {m['ref']}: {directory / m['path']}{note}")
    return "\n".join(lines)
