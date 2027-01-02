"""Git workspaces: one worktree + branch per executing story.

The upstream Auto-Claude lesson, kept: a story never touches the main
checkout — it works in `.fubala-worktrees/<story>` on branch
`fubala/<story>`, and only an explicit human approve merges it back.
"""

from __future__ import annotations

import codecs
import dataclasses
import itertools
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .guardrails import redact_secrets
from .models import ProjectDelivery, Repo, RepoCredKind

log = logging.getLogger(__name__)

WORKTREE_DIR = ".fubala-worktrees"
CACHE_DIR = ".fubala-cache"

# Build artefacts that must never ride along in a coder commit, however
# they got staged. Each entry is matched against WHOLE path components
# (`*.egg-info` matches any component ENDING in `.egg-info`), so
# `src/dist_helper.py` or `tools/build.py` survive — the ems incident had
# setuptools write `build/lib/...` during a non-editable verify; `git
# check-ignore` (run afterwards, on the main repo) said "ignored" while the
# worktree's own ignore state at commit time let `add -A` stage it.
# `__pycache__` is the same shape: a verify that runs the story's python
# writes bytecode into the worktree (unless PYTHONDONTWRITEBYTECODE is set,
# as in the image but not in a CI pod), and the next round's commit would
# count it as coder work and defeat the no-op gate.
ARTEFACT_PATTERNS: tuple[str, ...] = (
    "build",
    "dist",
    ".venv",
    "*.egg-info",
    "__pycache__",
)
# components matching these patterns are dropped from the index pre-commit
ARTEFACT_SUFFIXES: tuple[str, ...] = tuple(
    p[1:] for p in ARTEFACT_PATTERNS if p.startswith("*")
)
ARTEFACT_NAMES: frozenset[str] = frozenset(
    p for p in ARTEFACT_PATTERNS if not p.startswith("*")
)
# how many artefact root paths share one `git reset` invocation — pathspec
# lists are bounded, artefact trees can hold thousands of files
UNSTAGE_BATCH = 50

# git-control env vars that must NEVER leak into coder/verify children: a
# stray GIT_INDEX_FILE makes the child's `git add` write into a scratch (or
# missing) index and quietly corrupt what the next commit sees
GIT_ENV_KEYS: tuple[str, ...] = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")

# interpreter-activation env vars that must never leak either: the verify
# chain runs under `uv run`, which exports ITS OWN venv (VIRTUAL_ENV) to the
# suite; a child `uv run --python X` then reuses that active environment
# instead of installing the requested interpreter into the shared cache
# (UV_PYTHON_PREFERENCE=only-managed excludes *discovered* system pythons,
# not an *activated* venv) — the cache stays empty and every worktree reuses
# the board's .venv by accident. PYTHONHOME/PYTHONPATH hijack interpreter and
# import resolution the same way. Children must derive their interpreter from
# the declared command and project config, never from the board process's
# activated environment.
VENV_ENV_KEYS: tuple[str, ...] = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH")

# git identity env vars: they override every `git -c user.*` and gitconfig
# identity, so a verify suite that commits would stamp the board's identity
# on its fixtures. The identity is applied only to the git subprocess that
# needs it (see _SNAPSHOT_IDENT), never to a child.
GIT_IDENT_KEYS: tuple[str, ...] = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_AUTHOR_DATE",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
    "GIT_COMMITTER_DATE",
)


# what a child of the board may inherit: an allow list, so that a new server
# setting (database address, API token, provider key) never reaches one
_CHILD_ENV_NAMES: frozenset[str] = frozenset(
    (
        "PATH HOME USER LOGNAME SHELL TERM TMPDIR TZ LANG LANGUAGE LD_LIBRARY_PATH "
        "NODE_OPTIONS NODE_EXTRA_CA_CERTS PYTHONDONTWRITEBYTECODE PYTHONUNBUFFERED "
        "PYTEST_XDIST_AUTO_NUM_WORKERS SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE "
        "CURL_CA_BUNDLE GIT_CONFIG_GLOBAL GIT_CONFIG_NOSYSTEM "
        "HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy"
    ).split()
)
_CHILD_ENV_PREFIXES = ("LC_", "UV_", "PIP_", "XDG_", "PLAYWRIGHT_", "npm_config_", "NPM_CONFIG_")
_GIT_CHILD_ENV_NAMES: frozenset[str] = frozenset(("SSH_AUTH_SOCK", "SSH_AGENT_PID"))
_SECRET_NAME_PARTS = ("token", "secret", "passw", "credential", "api_key", "_auth")


def scrub_child_env(
    env: dict[str, str] | None, *, git: bool = False
) -> dict[str, str] | None:
    """The part of `env` a child process may inherit.

    Only the allow-listed names and prefixes pass (`git=True` adds the ssh
    agent and GIT_*), and never a name that looks like a secret; only the ssh
    agent names are exempt from that under `git=True`. An ambient GIT_* name
    with a secret-like part stays dropped, which is intended. Three more
    families are always dropped: git-identity vars (GIT_AUTHOR_*/
    GIT_COMMITTER_*, which override any identity a child's git config or
    `git -c` sets), git-control vars (GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE: a
    leaked scratch index would aim the child's own git calls at a throwaway
    index) and interpreter-activation vars (VIRTUAL_ENV/PYTHONHOME/PYTHONPATH:
    leaked from the `uv run` wrapper around the board, they silently redirect
    a child's interpreter selection). This stops accidental inheritance only;
    it is not a security boundary."""
    if env is None:
        return None
    names = _CHILD_ENV_NAMES | _GIT_CHILD_ENV_NAMES if git else _CHILD_ENV_NAMES
    prefixes = (*_CHILD_ENV_PREFIXES, "GIT_") if git else _CHILD_ENV_PREFIXES
    exempt = _GIT_CHILD_ENV_NAMES if git else frozenset()
    dropped = {*GIT_ENV_KEYS, *VENV_ENV_KEYS, *GIT_IDENT_KEYS}
    return {
        k: v
        for k, v in env.items()
        if (k in names or k.startswith(prefixes))
        and k not in dropped
        and (k in exempt or not any(part in k.lower() for part in _SECRET_NAME_PARTS))
    }


def git_env() -> dict[str, str]:
    """The env of the board's own git calls: the scrubbed git env plus the
    ambient git-control and identity variables."""
    env = dict(scrub_child_env(dict(os.environ), git=True) or {})
    env.update(
        {k: os.environ[k] for k in (*GIT_ENV_KEYS, *GIT_IDENT_KEYS) if k in os.environ}
    )
    return env


# unique suffixes for per-call scratch index files (see _scratch_index_path)
_SCRATCH_SEQ = itertools.count()


class WorkspaceError(Exception):
    """User-presentable workspace failure (message goes to story.error)."""


class UndecodableOutput(WorkspaceError):
    """git output that must be exact (`-z` name lists) is not UTF-8."""


class RemoteError(WorkspaceError):
    """A remote git call finally failed: nothing is known about the remote."""


class OriginUnknown(WorkspaceError):
    """git could not say whether the remote exists, or which branch is its
    default: not the same as "no"."""


class NoOwnWorkError(WorkspaceError):
    """The story branch holds no work of its own."""


class NotAncestorError(WorkspaceError):
    """The sha is not an ancestor of the remote target branch."""


class ForeignCommitsError(WorkspaceError):
    """The remote story branch has commits Fubala did not write."""

    def __init__(self, message: str, remote_tip: str = "", local_head: str = ""):
        super().__init__(message)
        self.remote_tip = remote_tip
        self.local_head = local_head


class HeadGuardError(WorkspaceError):
    """A land-time merge would push a head that is not the story's own.
    `str(e)` is the park error; `expected`/`actual` are the shas compared."""

    def __init__(self, error: str, expected: str, actual: str) -> None:
        super().__init__(error)
        self.error = error
        self.expected = expected
        self.actual = actual


class ArtefactDeletionRefused(WorkspaceError):
    """A coder commit would drop artefact paths tracked at the story's base."""


class ConflictMarkersRefused(WorkspaceError):
    """A commit would add git conflict-marker lines (`<<<<<<< ` / `>>>>>>> `)."""


class WorkSaveFailed(WorkspaceError):
    """Uncommitted work could not be saved before a merge abort."""


_CONFLICT_MARKER_RE = re.compile(r"^[+](<<<<<<< |>>>>>>> )")


def _staged_marker_files(git: GitFn) -> list[str]:
    """Files whose ADDED lines in the staged diff carry a conflict marker. A
    lone `=======` is a valid rst/markdown underline and does not count."""
    out = git("diff", "--cached", "-U0", "HEAD")
    found: list[str] = []
    current = ""
    for line in out.splitlines():
        if line.startswith("+++ "):
            current = line[4:].removeprefix("b/")
        elif _CONFLICT_MARKER_RE.match(line) and current and current not in found:
            found.append(current)
    return found


# ---- push delivery: keep the root current with the remote default branch ----
#
# The 033 incident: a push project's root checkout sat on a stale commit for
# days while the remote default branch moved on, so every story was specced,
# coded and verified against code nobody else had. sync_root is the fix —
# called from the runner before each spec run, worktree creation and
# take-in-before-verify. It is deliberately toothless: the ONLY mutation it
# may perform is a fast-forward. A root that is ahead, diverged, dirty (in
# tracked files) or unreachable stays exactly as the operator left it, with
# a warning instead of a repair.


@dataclass(frozen=True)
class SyncOutcome:
    """What sync_root did (or refused to do). `kind` is the stable key the
    runner maps to a warning; `ref` is the remote default ref it compared
    against; `old`/`new` carry the SHAs when a fast-forward happened."""

    kind: str  # ff | up_to_date | diverged | dirty | fetch_failed | no_remote | no_default_branch
    message: str = ""
    ref: str = ""
    old: str = ""
    new: str = ""


def _git_remote(
    repo_row: Repo | None,
    root: Path,
    *args: str,
    extra_env: dict[str, str] | None = None,
) -> str:
    """Run a remote-facing git call with the repo's own credentials.

    No repo or no credentials: plain `_git`, the global helper applies."""
    if repo_row is None or repo_row.cred_kind == RepoCredKind.NONE:
        return _git(root, *args, env=dict(extra_env) if extra_env else None)
    from . import mirrors

    with mirrors.credential_env(repo_row) as (overlay, secrets):
        try:
            return _git(
                root,
                *args,
                git_config=("credential.helper=",),
                env={**overlay, "GIT_TERMINAL_PROMPT": "0", **(extra_env or {})},
            )
        except WorkspaceError as e:
            text = str(e)
            for secret in secrets:
                if secret:
                    text = text.replace(secret, "[REDACTED]")
            raise WorkspaceError(redact_secrets(text)) from None


def _remote_default_ref(
    repo: Path,
    remote: str,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    """`_read_remote_default_ref`, with "" for a git failure too."""
    try:
        return _read_remote_default_ref(repo, remote, repo_row, extra_env)
    except WorkspaceError:
        return ""


def _read_remote_default_ref(
    repo: Path,
    remote: str,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    """refs/remotes/<remote>/HEAD, seeded when a fresh clone lacks it.

    `git remote set-head origin --auto` writes the ref from the remote's own
    HEAD advertisement; when even that cannot resolve it (an empty remote,
    an old git) we fall back to `ls-remote --symref`, which names the default
    branch without touching any local ref. "" means `ls-remote` answered and
    named no branch; when it fails, OriginUnknown."""
    ref = f"refs/remotes/{remote}/HEAD"
    try:
        if _git(repo, "symbolic-ref", "--quiet", ref).strip():
            return ref
    except WorkspaceError:
        pass
    try:
        _git_remote(
            repo_row, repo, "remote", "set-head", remote, "--auto", extra_env=extra_env
        )
    except WorkspaceError:
        pass
    try:
        if _git(repo, "symbolic-ref", "--quiet", ref).strip():
            return ref
    except WorkspaceError:
        pass
    # last resort: ask the remote directly which branch HEAD points at
    try:
        out = _git_remote(
            repo_row, repo, "ls-remote", "--symref", remote, "HEAD", extra_env=extra_env
        )
    except WorkspaceError as e:
        raise OriginUnknown(
            _scrub_config_values(
                f"cannot read {remote}'s default branch: {e}", extra_env
            )
        ) from None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("ref: "):
            target = line[len("ref: ") :].split()[0].strip()
            if target.startswith("refs/heads/"):
                return f"refs/remotes/{remote}/{target[len('refs/heads/'):]}"
    return ""


def _scrub_config_values(text: str, extra_env: dict[str, str] | None) -> str:
    """Redact each non-empty GIT_CONFIG_VALUE_* value, then its parts over 8 chars."""
    if not extra_env or not text:
        return text
    for key, value in extra_env.items():
        if not key.startswith("GIT_CONFIG_VALUE_") or not value:
            continue
        text = text.replace(value, "[REDACTED]")
        for part in value.split():
            if len(part) > 8:
                text = text.replace(part, "[REDACTED]")
    return text


def sync_root(
    project_root: str,
    remote: str = "origin",
    repo: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> SyncOutcome:
    """Fast-forward the project root; see `_sync_root` (this wrapper scrubs
    any credential header in `extra_env` from the outcome message). Raises
    OriginUnknown when git cannot say whether the remote exists or which
    branch is its default."""
    outcome = _sync_root(project_root, remote, repo, extra_env)
    if extra_env and outcome.message:
        outcome = dataclasses.replace(
            outcome, message=_scrub_config_values(outcome.message, extra_env)
        )
    return outcome


def _sync_root(
    project_root: str,
    remote: str,
    repo: Repo | None,
    extra_env: dict[str, str] | None,
) -> SyncOutcome:
    """Fast-forward the project root to the remote default branch.

    Never rewinds, never resets: a root that is not strictly behind is
    returned to the caller untouched (with a kind saying why), and the story
    proceeds on local HEAD — a remote problem must never fail a story. The
    exception raises OriginUnknown: git cannot say whether the remote exists
    or which branch is its default. The comparison is against the remote's DEFAULT branch (what
    `origin/HEAD` points at), not the root's own branch name: a push root
    legitimately sits on `fubala/integration` while `origin/main` advances.
    """
    repo_row = repo
    try:
        repo = _repo_root(project_root)
    except WorkspaceError as e:
        return SyncOutcome("fetch_failed", f"project root unusable: {e}")

    if not _origin_known(str(repo), remote):
        return SyncOutcome(
            "no_remote", f"remote '{remote}' is not configured; using local HEAD"
        )

    try:
        _git_remote(repo_row, repo, "fetch", remote, extra_env=extra_env)
    except WorkspaceError as e:
        return SyncOutcome("fetch_failed", f"fetch {remote} failed: {e}")

    ref = _read_remote_default_ref(repo, remote, repo_row, extra_env)
    if not ref:
        return SyncOutcome(
            "no_default_branch",
            f"remote '{remote}' has no default branch; using local HEAD",
        )
    try:
        remote_head = _git(repo, "rev-parse", "--verify", ref).strip()
        local_head = _git(repo, "rev-parse", "HEAD").strip()
    except WorkspaceError as e:
        return SyncOutcome("fetch_failed", f"cannot resolve {ref}: {e}")

    # Dirty means TRACKED changes only (gate note): untracked mockups and
    # editor droppings never block a fast-forward and must not turn every
    # story into a warning. A tracked edit would be overwritten (or worse,
    # merged into the ff commit), so it is the operator's to land first.
    # Checked BEFORE the SHA comparison: a dirty root is dirty even when the
    # remote has not moved, and the operator should hear about it every time.
    if _git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        return SyncOutcome(
            "dirty",
            "project root is dirty (uncommitted tracked changes); left on local HEAD",
            ref=ref,
            old=local_head,
            new=remote_head,
        )

    if remote_head == local_head:
        return SyncOutcome("up_to_date", ref=ref, old=local_head, new=remote_head)

    try:
        _git(repo, "merge-base", "--is-ancestor", "HEAD", remote_head)
    except WorkspaceError:
        # HEAD is NOT an ancestor of the remote tip: the root has commits the
        # remote lacks (ahead or genuinely diverged). The operator's to push
        # or rebase — we never reset or force anything.
        return SyncOutcome(
            "diverged",
            f"project root is ahead of/diverged from {remote}'s default branch "
            f"({ref}); left on local HEAD",
            ref=ref,
            old=local_head,
            new=remote_head,
        )

    old = local_head
    try:
        _git(repo, "merge", "--ff-only", remote_head)
    except WorkspaceError as e:
        # e.g. dirt that slipped between the check and the merge: git refused,
        # nothing changed — report it, never fail the story over it
        return SyncOutcome(
            "diverged",
            f"fast-forward of project root refused by git: {e}",
            ref=ref,
            old=old,
            new=remote_head,
        )
    new = ""
    try:
        new = _git(repo, "rev-parse", "HEAD").strip()
    except WorkspaceError:
        pass
    return SyncOutcome("ff", ref=ref, old=old, new=new or remote_head)


# One in-process lock per git working area (worktree or main checkout). The
# board polls GET /stories/{id}, whose code diff runs `git add -A` in the
# story worktree on a request thread — while the coder pipeline commits in
# that same worktree on the runner's task. Two index writers collide on
# index.lock and the coder's commit dies ("Unable to create .../index.lock:
# File exists"), failing a story that was executing fine. Git calls sharing
# a working area are therefore serialized; the retry below covers writers
# this process can't see (selfupdate helper, agent shell commands).
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(workdir: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(workdir), threading.Lock())


def _is_lock_contention(stderr: str) -> bool:
    lowered = (stderr or "").lower()
    return "index.lock" in lowered or "lock file" in lowered


def _git(
    project_root: Path,
    *args: str,
    cwd: Path | None = None,
    env: dict | None = None,
    ok_codes: tuple[int, ...] = (),
    git_config: tuple[str, ...] = (),
) -> str:
    workdir = Path(cwd or project_root).resolve()
    lock = _lock_for(workdir)
    run_env = {**git_env(), **(env or {})}
    for attempt in range(5):
        with lock:
            try:
                res = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(cwd or project_root),
                        *(opt for c in git_config for opt in ("-c", c)),
                        *args,
                    ],
                    capture_output=True,
                    text=True,
                    # a mangled file name must never be passed back to git
                    errors="strict" if "-z" in args else "replace",
                    timeout=60,
                    env=run_env,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                raise WorkspaceError(f"git failed: {e}") from e
            except UnicodeDecodeError as e:
                raise UndecodableOutput(f"git {' '.join(args[:2])}: {e}") from e

        if res.returncode == 0 or not _is_lock_contention(res.stderr):
            break
        # someone else holds the lock (another process): back off and retry
        time.sleep(0.2 * (attempt + 1))
    if res.returncode != 0 and res.returncode not in ok_codes:
        raise WorkspaceError(f"git {' '.join(args[:2])}: {res.stderr.strip()[:300]}")
    return res.stdout


def git_bytes(repo: Path, *args: str) -> bytes:
    """A read-only git call whose output is kept byte for byte."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, timeout=60, env=git_env()
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise WorkspaceError(f"git failed: {e}") from e
    if res.returncode != 0:
        text = res.stderr.decode(errors="replace").strip()[:300]
        raise WorkspaceError(f"git {args[0]}: {text}")
    return res.stdout


def _save_branch(repo: Path, story_id: str, keep_in: str, wt: Path | None = None) -> None:
    """Before fubala/<id> is deleted or reset: keep it as
    fubala-wip/<id>-<sha12> when it has own work against `keep_in`. With `wt`
    that worktree's HEAD and unsaved files are saved too. Raises when git
    cannot tell, so the caller removes nothing."""
    root = str(repo)
    heads = [find_sha(root, f"refs/heads/fubala/{story_id}")]
    # a `.git` entry makes it a worktree: a git failure there must raise, so
    # not _registered_worktree, which reads a failure as "no"
    if wt is not None and (wt / ".git").exists():
        head_sha = worktree_head(wt)
        if unsaved_paths(wt):
            # its own commit on HEAD, so own work by construction
            head_sha = _git(
                repo, "commit-tree", working_tree_hash(wt), "-p", head_sha,
                "-m", f"wip: unsaved files of story {story_id}",
                git_config=("user.name=fubala", "user.email=fubala@localhost"),
            ).strip()  # fmt: skip
        heads.append(head_sha)
    for sha in dict.fromkeys(h for h in heads if h):
        if own_work(root, sha, keep_in) is not False:
            _git(repo, "branch", "-f", f"fubala-wip/{story_id}-{sha[:12]}", sha)


def _repo_root(project_root: str) -> Path:
    root = Path(project_root).resolve()
    if not root.exists():
        raise WorkspaceError(f"project root does not exist: {project_root}")
    try:
        top = _git(root, "rev-parse", "--show-toplevel").strip()
    except WorkspaceError:
        raise WorkspaceError(
            "project root is not a git repository — execution needs one so changes stay isolated"
        ) from None
    return Path(top)


def worktree_exists(project_root: str | None, story_id: str) -> bool:
    """True when a story worktree directory is present — without resolving
    a repo (a missing/unset root is simply "no worktree"), so callers can
    ask "should I bother discarding?" before doing any git work."""
    if not project_root:
        return False
    for base in (Path(project_root), Path(project_root).parent):
        if (base / WORKTREE_DIR / story_id).exists():
            return True
    return False


def worktree_path(project_root: str, story_id: str) -> Path:
    """Effective worktree path: inside the project root by design (the
    sandbox's jail), falling back to the legacy parent-of-repo location for
    stories whose worktree already lives there."""
    repo = _repo_root(project_root)
    in_repo = repo / WORKTREE_DIR / story_id
    legacy = repo.parent / WORKTREE_DIR / story_id
    if legacy.exists() and not in_repo.exists():
        return legacy
    return in_repo


def _exclude_path(repo: Path) -> Path:
    """The repo's local exclude file, correct for BOTH placements.

    A linked worktree's `.git` is a FILE (the gitdir pointer), so
    `repo/.git/info/exclude` is "not a directory" there. `git rev-parse
    --git-path info/exclude` resolves the real path for main checkouts and
    worktrees alike (info/ is common to all worktrees of a repo); the plain
    path stays as a fallback when git itself is unusable."""
    try:
        resolved = _git(repo, "rev-parse", "--git-path", "info/exclude").strip()
        if resolved:
            return Path(resolved) if resolved.startswith("/") else repo / resolved
    except WorkspaceError:
        pass
    return repo / ".git" / "info" / "exclude"


def _exclude_dir(repo: Path, entry: str, comment: str) -> None:
    """Keep an untracked directory out of git status via the repo's local
    exclude file — never the tracked .gitignore (it's the user's).

    `entry` is an exclude-pattern line (e.g. `.fubala-cache/`), `comment`
    the human-readable line written above it on first add."""
    exclude = _exclude_path(repo)
    info = exclude.parent
    try:
        info.mkdir(parents=True, exist_ok=True)
        existing = exclude.read_text() if exclude.exists() else ""
        if entry not in existing:
            with exclude.open("a") as fh:
                fh.write(f"\n# {comment}\n{entry}\n")
    except OSError:
        pass  # best-effort; an untracked dir is noise, not a failure


def _exclude_worktrees_dir(repo: Path) -> None:
    """Keep the in-repo .fubala-worktrees/ out of git status."""
    _exclude_dir(repo, f"{WORKTREE_DIR}/", "fubala story worktrees")


def _main_checkout(repo: Path) -> Path:
    """The main checkout that owns `repo`.

    A linked worktree IS its own toplevel, so `--show-toplevel` there names
    the throwaway worktree. The shared cache has to live outside it (in the
    main checkout, which outlives every story), so resolve the common git
    dir and take its parent. Falls back to `repo` when git can't tell us."""
    try:
        common = _git(repo, "rev-parse", "--git-common-dir").strip()
    except WorkspaceError:
        return repo
    if not common or common == ".git":
        return repo  # already the main checkout
    main = Path(common) if common.startswith("/") else repo / common
    return main.resolve().parent


def shared_cache_env(project_root: str) -> dict[str, str]:
    """Env vars pointing npm and uv at caches shared by every story worktree.

    Worktrees are throwaway checkouts, so per-worktree default caches would
    re-download every package on each verify round. Instead both tools get a
    single cache rooted at the main checkout that owns the repo
    (`.fubala-cache/`), which the local git exclude keeps out of `git
    status`. The main checkout — never a linked worktree — is the anchor so
    the cache outlives the worktree that happens to be verifying.

    Best-effort by contract: caching must never fail a run, so any problem
    (not a repo, unwritable disk, git missing) returns an empty env and the
    child simply uses its tool defaults. Legacy parent-of-repo worktrees are
    fine too — the cache always resolves to the same main checkout, so both
    placements share it.
    """
    try:
        repo = _main_checkout(_repo_root(project_root))
        cache = repo / CACHE_DIR
        npm_dir = cache / "npm"
        uv_dir = cache / "uv"
        uv_python_dir = uv_dir / "python"
        npm_dir.mkdir(parents=True, exist_ok=True)
        uv_dir.mkdir(parents=True, exist_ok=True)
        uv_python_dir.mkdir(parents=True, exist_ok=True)
        _exclude_dir(repo, f"{CACHE_DIR}/", "fubala shared package caches")
        # UV_PYTHON_INSTALL_DIR: `uv run --python 3.x` downloads interpreters
        # to $HOME/.local/share/uv/python by default — outside every root the
        # coder is allowed to touch, so the install stalls on a permission
        # request. Pointing it inside the shared cache keeps interpreter
        # downloads inside the repo (and shared across worktrees). Existing
        # interpreters are NOT reused — the first run re-downloads into the
        # cache (acceptable; documented with the run_tests story).
        # UV_PYTHON_PREFERENCE=only-managed ENFORCES that: without it uv
        # happily discovers a system/pyenv/virtualenv interpreter matching
        # the requested version (e.g. VIRTUAL_ENV pointing at the backend's
        # own .venv) and the cache stays empty — the exact 120s stall this
        # env exists to prevent, just moved to cache-miss surprises.
        return {
            "npm_config_cache": str(npm_dir),
            "UV_CACHE_DIR": str(uv_dir),
            "UV_PYTHON_INSTALL_DIR": str(uv_python_dir),
            "UV_PYTHON_PREFERENCE": "only-managed",
        }
    except Exception:  # noqa: BLE001 — never fail a run over caching
        log.debug("shared cache env unavailable for %s", project_root, exc_info=True)
        return {}


def target_ref(target: str | None, delivery: str | None) -> str | None:
    """Full ref of a prototype branch's tip: the remote-tracking ref for push
    delivery, the local branch for merge delivery. None means no target."""
    if not target:
        return None
    if delivery == ProjectDelivery.PUSH:
        return f"refs/remotes/origin/{target}"
    return f"refs/heads/{target}"


def set_story_target(project_root: str, story_id: str, ref: str | None) -> None:
    """Record (or clear) the story's target tip in the root repo's git config,
    so the many diff/commit helpers need no extra argument."""
    repo = _repo_root(project_root)
    key = f"fubala.{story_id}.target"
    if ref:
        _git(repo, "config", key, ref)
    else:
        try:
            _git(repo, "config", "--unset", key)
        except WorkspaceError:
            pass  # not set


def _target_tip(repo: Path, story_id: str) -> str:
    """The story's target tip ref, or "HEAD" when it has no target."""
    try:
        out = _git(repo, "config", "--get", f"fubala.{story_id}.target")
    except WorkspaceError:
        return "HEAD"  # not set
    return out.strip() or "HEAD"


def target_head(project_root: str, story_id: str) -> str:
    """Commit of the story's target tip (root HEAD without a target)."""
    repo = _repo_root(project_root)
    return _git(repo, "rev-parse", _target_tip(repo, story_id)).strip()


def ensure_target_branch(
    project_root: str,
    target: str,
    *,
    delivery: str | None,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> None:
    """Create the prototype branch from the default tip when it is missing.

    Idempotent: an existing target ref is left alone. Refused on a read-only
    repo."""
    if repo_row is not None and not repo_row.write_allowed:
        raise WorkspaceError(
            f"target branch refused: repo {repo_row.name} is read-only (write_allowed=false)"
        )
    repo = _repo_root(project_root)
    ref = target_ref(target, delivery)
    assert ref is not None

    def resolves() -> bool:
        try:
            _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        except WorkspaceError:
            return False
        return True

    if resolves():
        return
    if delivery != ProjectDelivery.PUSH:
        _git(repo, "branch", target, "HEAD")
        return
    default_ref = _remote_default_ref(repo, "origin", repo_row, extra_env)
    if not default_ref:
        raise WorkspaceError(
            f"cannot create {target}: origin's default branch is unresolved"
        )
    sha = _git(repo, "rev-parse", "--verify", default_ref).strip()
    try:
        _git_remote(
            repo_row, repo, "push", "origin", f"{sha}:refs/heads/{target}",
            extra_env=extra_env,
        )
    except WorkspaceError:
        # rejected: the remote already has <t>; fetch it below instead
        pass
    _git_remote(repo_row, repo, "fetch", "origin", target, extra_env=extra_env)
    if not resolves():
        raise WorkspaceError(f"target branch {target} is unresolved after create")


def delete_target_branch(
    project_root: str,
    target: str,
    *,
    delivery: str | None,
    repo_row: Repo | None = None,
) -> str | None:
    """Delete the prototype branch; returns its former tip sha, or None when
    it is already gone. Idempotent.

    Push delivery deletes it on origin and then drops the remote-tracking
    ref; merge delivery removes the `_target/<t>` worktree and the local
    branch. A failing remote delete raises WorkspaceError and leaves the
    tracking ref in place, so a retry still finds the sha."""
    repo = _repo_root(project_root)
    ref = target_ref(target, delivery)
    if ref is None:
        raise WorkspaceError("no target branch")
    sha: str | None
    try:
        sha = _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    except WorkspaceError:
        sha = None
    if delivery == ProjectDelivery.PUSH:
        absent = False
        if sha is None:
            # no local tracking ref (stale fetch): ask origin for the tip
            try:
                out = _git_remote(
                    repo_row, repo, "ls-remote", "origin", f"refs/heads/{target}"
                ).strip()
                absent = not out
                sha = out.split()[0] if out else None
            except WorkspaceError:
                pass  # tip unknown; the delete below still runs
        if absent:
            return None
        gone = False
        try:
            _git_remote(repo_row, repo, "push", "origin", "--delete", target)
        except WorkspaceError as e:
            if "remote ref does not exist" not in str(e):
                raise
            gone = True  # deleted by hand on origin; only the tracking ref is stale
        try:
            _git(repo, "update-ref", "-d", ref)
        except WorkspaceError:
            pass  # already pruned
        return None if gone else sha
    if sha is None:
        return None
    wt = repo / WORKTREE_DIR / "_target" / target
    if wt.exists():
        _git(repo, "worktree", "remove", "--force", str(wt))
    _git(repo, "branch", "-D", target)
    return sha


def _fetch_target_remote(
    repo: Path,
    target: str | None,
    repo_row: Repo | None,
    extra_env: dict[str, str] | None,
) -> str:
    """Fetch only the target branch (or the remote's default branch without a
    target) into refs/remotes/origin/<t>; returns that ref, "" without an
    `origin` remote. Raises WorkspaceError when the fetch fails, OriginUnknown
    when git cannot say whether `origin` exists."""
    if not _origin_known(str(repo)):
        return ""
    branch = target
    if not branch:
        default = _remote_default_ref(repo, "origin", repo_row, extra_env)
        if default.endswith("/HEAD"):
            default = _git(repo, "symbolic-ref", "--quiet", default).strip()
        if not default:
            raise WorkspaceError("cannot resolve origin's default branch")
        branch = default.removeprefix("refs/remotes/origin/")
    _git_remote(
        repo_row,
        repo,
        "fetch",
        "origin",
        _fetch_refspec(branch),
        extra_env=extra_env,
    )
    return f"refs/remotes/origin/{branch}"


def ensure_target_remote_ref(
    project_root: str,
    target: str | None,
    *,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    """Make origin/<target> resolvable so a coder can diff against it.

    With an `origin` remote (either delivery mode) only the target branch is
    fetched. Without one (merge delivery) nothing happens: the local target is
    shared with every worktree. Returns "" on success and the failure text
    otherwise, for the caller to record as a note. The one exception raises
    OriginUnknown: git cannot say whether `origin` exists."""
    try:
        repo = _repo_root(project_root)
        _fetch_target_remote(repo, target, repo_row, extra_env)
    except OriginUnknown:
        raise
    except WorkspaceError as e:
        text = _scrub_config_values(str(e), extra_env)
        return f"fetch of origin/{target or 'default'} failed: {text}"
    return ""


def reset_story_branch(
    project_root: str,
    story_id: str,
    *,
    delivery: str | None,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> None:
    """Drop the story's worktree and branch, and for push delivery the branch
    on origin plus its remote-tracking ref. A remote branch that is already
    gone counts as success."""
    discard(project_root, story_id)
    if delivery != ProjectDelivery.PUSH:
        return
    repo = _repo_root(project_root)
    branch = f"fubala/{story_id}"
    try:
        _git_remote(repo_row, repo, "push", "origin", "--delete", branch, extra_env=extra_env)
    except WorkspaceError as e:
        if "remote ref does not exist" not in str(e):
            raise
    try:
        _git(repo, "update-ref", "-d", f"refs/remotes/origin/{branch}")
    except WorkspaceError:
        pass  # already pruned


def resolve_target_tip(
    project_root: str,
    target: str | None,
    *,
    delivery: str | None,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    """Current tip commit of the target: origin/<t> after a fetch for push
    delivery, the local branch for merge delivery, root HEAD without a target."""
    repo = _repo_root(project_root)
    if delivery == ProjectDelivery.PUSH:
        ref = _fetch_target_remote(repo, target, repo_row, extra_env)
        if not ref:
            raise WorkspaceError("push delivery without an origin remote")
    else:
        ref = target_ref(target, delivery) or "HEAD"
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def create(
    project_root: str, story_id: str, target_ref: str | None = None
) -> tuple[Path, str, bool]:
    """Ensure the story's worktree exists; returns (path, base_commit,
    created_new).

    The base is always the original fork point from the main branch — never
    the story branch head — so retry attempts diff against where the story
    started, not against their own previous commits. Pre-fix legacy
    worktrees (parent-of-repo) and stale branches are discarded so every
    story ends up in a trusted in-root worktree based on current main; a
    fresh creation tells the caller to re-pin its base_ref (a stale pin
    would show already-merged main commits as coder output — the 005 bug).
    """
    repo = _repo_root(project_root)
    set_story_target(project_root, story_id, target_ref)
    tip = _target_tip(repo, story_id)
    branch = f"fubala/{story_id}"
    legacy = repo.parent / WORKTREE_DIR / story_id
    wt = repo / WORKTREE_DIR / story_id

    if legacy.exists() and not wt.exists():
        # pre-003 placement: untrusted by the sandbox and possibly stale —
        # drop it (and its branch) and rebuild in-root from current main
        _save_branch(repo, story_id, tip, legacy)
        for cleanup in (
            ["worktree", "remove", "--force", str(legacy)],
            ["branch", "-D", branch],
        ):
            try:
                _git(repo, *cleanup)
            except WorkspaceError as e:
                log.debug("legacy worktree cleanup %s failed: %s", cleanup, e)
    if wt.exists():
        base = _git(repo, "merge-base", branch, tip).strip() or _git(
            repo, "rev-parse", branch
        ).strip()
        return wt, base, False

    _exclude_worktrees_dir(repo)
    wt.parent.mkdir(parents=True, exist_ok=True)
    # a branch surviving its worktree (004) would make `worktree add -b`
    # fail — clear it first so creation is always fresh
    _save_branch(repo, story_id, tip)
    try:
        _git(repo, "branch", "-D", branch)
    except WorkspaceError as e:
        log.debug("pre-creation branch cleanup %s failed: %s", branch, e)
    base = _git(repo, "rev-parse", tip).strip()
    _add_worktree(repo, branch, wt, tip)
    return wt, base, True


def _add_worktree(repo: Path, branch: str, wt: Path, tip: str = "HEAD") -> None:
    """`git worktree add -b` with one best-effort cleanup-and-retry.

    The proactive `branch -D` above covers the common stale-branch case, but
    a branch can also be resurrected mid-flight (an overlapping attempt, a
    reflog race), which git rejects with "already exists". One retry after
    pruning is enough to clear that; anything that still fails (dirty path,
    permissions) is a real error and is surfaced with its stderr.
    """
    try:
        _git(repo, "worktree", "add", "-b", branch, str(wt), tip)
        return
    except WorkspaceError as first_error:
        _save_branch(repo, branch.removeprefix("fubala/"), tip)
        for cleanup in (["worktree", "prune"], ["branch", "-D", branch]):
            try:
                _git(repo, *cleanup)
            except WorkspaceError:
                pass  # best-effort; the retry below tells us if it mattered
        try:
            _git(repo, "worktree", "add", "-b", branch, str(wt), tip)
            return
        except WorkspaceError as second_error:
            raise WorkspaceError(
                f"worktree add failed after cleanup (branch {branch}): "
                f"{second_error} — first attempt: {first_error}"
            ) from second_error


def head(project_root: str) -> str:
    """Current HEAD commit of the main checkout."""
    return _git(_repo_root(project_root), "rev-parse", "HEAD").strip()


def default_branch_head(
    project_root: str,
    *,
    delivery: str | None,
    forge=None,
    api_base: str = "",
    pr_repo: str = "",
    token: str = "",
    base_branch: str | None = None,
    remote: str = "origin",
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> str | None:
    """Head sha of the project's default branch, or None when unreadable. Never raises.

    Merge delivery (or None): the root checkout's HEAD. Push delivery: the
    forge's branch head, then a fetch of that one branch so the commit exists
    locally (no `refs/heads/*` refspec)."""
    try:
        root = _repo_root(project_root)
        if delivery != "push":
            return _git(root, "rev-parse", "HEAD").strip() or None
        branch = base_branch or "main"
        sha = forge.branch_head(api_base, pr_repo, token, branch)
        if not sha:
            return None
        _git_remote(repo_row, root, "fetch", remote, branch, extra_env=extra_env)
        _git(root, "cat-file", "-e", f"{sha}^{{commit}}")
        return sha
    except Exception as e:
        log.debug("default_branch_head failed: %s", redact_secrets(str(e)))
        return None


_PROJECT_ID_RE = re.compile(r"[A-Za-z0-9-]+")


def postmerge_worktree_path(project_root: str, project_id: str) -> Path:
    if not _PROJECT_ID_RE.fullmatch(project_id or ""):
        raise WorkspaceError(f"invalid project id: {project_id!r}")
    return _repo_root(project_root) / WORKTREE_DIR / f"postmerge-{project_id}"


def _clear_postmerge_path(repo: Path, wt: Path) -> None:
    if wt.exists() or wt.is_symlink():
        try:
            _git(repo, "worktree", "remove", "--force", str(wt))
        except WorkspaceError:
            pass
        if wt.is_symlink() or wt.is_file():
            wt.unlink()
        elif wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
    _git(repo, "worktree", "prune")


def create_postmerge_worktree(project_root: str, project_id: str, sha: str) -> Path:
    """Detached, read-only-by-convention checkout of `sha`; replaces a stale leftover."""
    repo = _repo_root(project_root)
    wt = postmerge_worktree_path(project_root, project_id)
    _exclude_worktrees_dir(repo)
    wt.parent.mkdir(parents=True, exist_ok=True)
    _clear_postmerge_path(repo, wt)
    _git(repo, "worktree", "add", "--detach", str(wt), sha)
    return wt


def remove_postmerge_worktree(project_root: str, project_id: str) -> None:
    repo = _repo_root(project_root)
    _clear_postmerge_path(repo, postmerge_worktree_path(project_root, project_id))


def spec_worktree_path(project_root: str, story_id: str) -> Path:
    if not _PROJECT_ID_RE.fullmatch(story_id or ""):
        raise WorkspaceError(f"invalid story id: {story_id!r}")
    return _repo_root(project_root) / WORKTREE_DIR / f"spec-{story_id}"


def create_spec_worktree(project_root: str, story_id: str, sha: str) -> Path:
    """Detached checkout of `sha` for the spec stage; replaces a stale leftover."""
    repo = _repo_root(project_root)
    wt = spec_worktree_path(project_root, story_id)
    _exclude_worktrees_dir(repo)
    wt.parent.mkdir(parents=True, exist_ok=True)
    _clear_postmerge_path(repo, wt)
    _git(repo, "worktree", "add", "--detach", str(wt), sha)
    return wt


def remove_spec_worktree(project_root: str, story_id: str) -> None:
    """Idempotent: a missing checkout is fine."""
    repo = _repo_root(project_root)
    _clear_postmerge_path(repo, spec_worktree_path(project_root, story_id))


def root_branch_label(project_root: str) -> str:
    """`<branch> at <sha12>` of the main checkout's HEAD."""
    repo = _repo_root(project_root)
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    return f"{branch} at {_git(repo, 'rev-parse', 'HEAD').strip()[:12]}"


CONFLICT_START = "<<<<<<<"
CONFLICT_END = ">>>>>>>"
_MARKER_EXCERPT_CAP = 2000


def _conflicted_paths(wt: Path) -> list[str]:
    """Paths git still reports as unmerged in `wt`'s index."""
    return [
        line.strip()
        for line in _git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
        if line.strip()
    ]


def _story_touched_paths(project_root: str, story_id: str) -> list[str]:
    """Paths the STORY changed against its base commit — the only files whose
    conflict markers matter for approval.

    Same set `diff()` reports: committed story work, uncommitted edits and
    untracked files, staged into a throwaway index (the worktree's real
    index is never touched). The base is the merge-base of the project
    root's HEAD and `fubala/<story_id>`, computed in the PROJECT ROOT — in
    the worktree HEAD is the story branch itself, so the merge-base there
    would be the branch tip and every committed change would vanish. A
    missing branch means nothing to merge: diff against "HEAD" (no-op).

    Never raises: a git hiccup here must not block or crash a merge, so the
    caller falls back to "no story-touched paths" (index U-status still
    applies unconditionally)."""
    try:
        wt = worktree_path(project_root, story_id)
        if not wt.exists() or not _registered_worktree(wt):
            return []
        repo = _repo_root(project_root)
        branch = f"fubala/{story_id}"
        tip = _target_tip(repo, story_id)
        try:
            base = (
                _git(repo, "merge-base", tip, branch).strip()
                if _branch_exists(repo, branch)
                else tip
            )
        except WorkspaceError:
            base = tip
        scratch = _stage_scratch_index(wt)
        try:
            out = _git(
                wt, "diff", "--name-only", base, env={"GIT_INDEX_FILE": str(scratch)}
            )
        finally:
            _unlink_quietly(scratch)
    except WorkspaceError as e:
        log.debug("story-touched paths for %s failed: %s", story_id, e)
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _marker_paths(wt: Path, paths: list[str]) -> list[str]:
    """Files still carrying conflict markers among `paths`.

    Only the given pathspecs are scanned: a literal `<<<<<<<` line in a file
    the story never touched is pre-existing project content, not an
    unresolved conflict, and must not block approval. Paths absent from the
    worktree (deleted by the story) are skipped — `git add -A` would
    silently stage a markered file as "resolved", so for the files the story
    DID touch, marker presence matters as much as the index state (`git
    grep` exits 1 when nothing matches — expected, not an error)."""
    existing = [p for p in paths if p and (wt / p).is_file()]
    if not existing:
        return []
    try:
        out = _git(
            wt,
            "grep",
            "--untracked",
            "-lE",
            r"^\s*(<<<<<<<|>>>>>>>)",
            "--",
            *existing,
            ok_codes=(1,),
            env={"GIT_LITERAL_PATHSPECS": "1"},
        )
    except WorkspaceError as e:
        log.debug("marker scan in %s failed: %s", wt, e)
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _file_markers(wt: Path, path: str) -> list[str]:
    """The conflict-marker lines in one worktree file (empty when absent)."""
    try:
        text = (wt / path).read_text(errors="replace")
    except (OSError, IsADirectoryError):
        return []
    return [
        line
        for line in text.splitlines()
        if line.startswith(CONFLICT_START) or line.startswith(CONFLICT_END)
    ]


def _merge_markers_excerpt(wt: Path, path: str) -> str:
    """A short excerpt of the conflict markers in `path` (best-effort)."""
    markers = _file_markers(wt, path)
    if not markers:
        return ""
    excerpt = "\n".join(markers)
    if len(excerpt) > _MARKER_EXCERPT_CAP:
        excerpt = excerpt[:_MARKER_EXCERPT_CAP] + "\n[... markers truncated ...]"
    return excerpt


def markers_excerpt(project_root: str, story_id: str, path: str) -> str:
    """Public wrapper: the marker excerpt for one conflicted path."""
    wt = worktree_path(project_root, story_id)
    if not wt.exists():
        return ""
    return _merge_markers_excerpt(wt, path)


def take_in_main(project_root: str, story_id: str) -> tuple[bool, list[str]]:
    """Merge the project root's CURRENT HEAD into the story worktree.

    "Current main" is whatever HEAD the project root checkout sits on —
    resolved with `git rev-parse HEAD`, never a branch literally named
    "main" (project roots may live on `fubala/integration`, `integration`,
    ...). Runs INSIDE the worktree so the story branch takes main in, not
    the other way round.

    Returns (conflicted, paths). "Already up to date." is a clean no-op.
    A hard git failure raises WorkspaceError — a story must never continue
    (or merge) on top of an unknown state."""
    repo = _repo_root(project_root)
    wt = worktree_path(project_root, story_id)
    if not wt.exists():
        raise WorkspaceError(f"worktree for {story_id} does not exist")
    main_head = _git(repo, "rev-parse", _target_tip(repo, story_id)).strip()
    try:
        _git(
            wt,
            "-c",
            "user.name=fubala",
            "-c",
            "user.email=fubala@local",
            "merge",
            "--no-edit",
            main_head,
        )
    except WorkspaceError:
        conflicted = _conflicted_paths(wt)
        if not conflicted:
            # merge refused to start (dirty tree, unborn HEAD, ...) — never
            # guess: abort and surface the failure
            try:
                _git(wt, "merge", "--abort", ok_codes=(1, 128))
            except WorkspaceError:
                pass
            raise
        return True, conflicted
    # merge reported success — but a marker left behind by an aborted
    # earlier attempt still means "unresolved" for the caller
    return False, _conflicted_paths(wt)


_LANDED_STORY_RE = re.compile(r"\bstory ([0-9a-f]{8,})")


def landed_story_ids(
    project_root: str,
    old_base: str | None,
    story_id: str,
    extra: Iterable[str] = (),
) -> list[str]:
    """Ids of the stories that landed on main since `old_base`: read from the
    subjects of `git log <old_base>..HEAD` of the project root (`story <id>`,
    `train <batch>: story <id>`), plus `extra` (a train batch's members).
    Deduped, in order, the story itself dropped. Never raises."""
    ids: list[str] = []
    try:
        if old_base:
            repo = _repo_root(project_root)
            subjects = _git(
                repo, "log", "--format=%s", f"{old_base}..{_target_tip(repo, story_id)}"
            ).splitlines()
        else:
            subjects = []
    except WorkspaceError:
        subjects = []
    for sid in [m for s in subjects for m in _LANDED_STORY_RE.findall(s)] + list(extra):
        if sid and sid != story_id and sid not in ids:
            ids.append(sid)
    return ids


def stage0_blobs(wt: Path, rev: str | None = None) -> dict[str, str]:
    """path -> `mode sha` of the resolved entries: the index (stage 0 only,
    unmerged paths left out) or, with `rev`, that commit's tree."""
    if rev is None:
        out = _git(wt, "ls-files", "-s", "-z")
    else:
        out = _git(wt, "ls-tree", "-r", "-z", rev)
    blobs: dict[str, str] = {}
    for entry in out.split("\0"):
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        if not path or len(parts) < 3:
            continue
        if rev is None:
            if parts[2] != "0":
                continue
            blobs[path] = f"{parts[0]} {parts[1]}"
        else:
            blobs[path] = f"{parts[0]} {parts[2]}"
    return blobs


def restore_worktree(project_root: str, story_id: str) -> Path:
    """The story's worktree, rebuilt from `origin/fubala/<id>` when landing
    discarded it (per-PR delivery). A no-op while the worktree exists."""
    repo = _repo_root(project_root)
    wt = worktree_path(project_root, story_id)
    if wt.exists():
        return wt
    _exclude_worktrees_dir(repo)
    wt.parent.mkdir(parents=True, exist_ok=True)
    # a per-story remote-tracking ref, never FETCH_HEAD: the repo has one
    # FETCH_HEAD and a parallel restore of another story overwrites it
    tracking = f"refs/remotes/origin/fubala/{story_id}"
    _git(repo, "fetch", "origin", _fetch_refspec(f"fubala/{story_id}"))
    _git(repo, "worktree", "prune")
    # -B resets the branch: commits the remote copy lacks are saved first
    local = find_sha(str(repo), f"refs/heads/fubala/{story_id}")
    if local and not _is_ancestor(repo, local, tracking):
        _save_branch(repo, story_id, tracking)
    _git(repo, "worktree", "add", "-B", f"fubala/{story_id}", str(wt), tracking)
    return wt


def _is_ancestor(root: Path, old: str, new: str) -> bool:
    try:
        _git(root, "merge-base", "--is-ancestor", old, new)
    except WorkspaceError:
        return False
    return True


def _first_parent_guard_error(actual: str, expected: str) -> HeadGuardError:
    return HeadGuardError(
        f"land failed: merge-main first parent {actual} is not story head {expected}",
        expected,
        actual,
    )


def assert_first_parent(wt: Path, expected: str) -> None:
    """Raise HeadGuardError unless the worktree's HEAD is `expected` or a
    merge/commit whose first parent descends from it. Ancestry, not equality
    with HEAD^1: a tip that already is a merge commit (an earlier merge-main)
    with a local merge on top is the story's own work."""
    actual = _git(wt, "rev-parse", "HEAD").strip()
    parents = _git(wt, "rev-list", "--parents", "-n1", "HEAD").split()
    fp = parents[1] if len(parents) > 2 else actual
    if actual == expected or _is_ancestor(wt, expected, fp):
        return
    raise _first_parent_guard_error(fp, expected)


def assert_descends_from_pushed(wt: Path, tip: str, pushed_sha: str | None) -> None:
    """Raise HeadGuardError when the remote story branch `tip` does not
    descend from the sha the story pushed (a poisoned branch)."""
    if pushed_sha and not _is_ancestor(wt, pushed_sha, tip):
        raise HeadGuardError(
            "land failed: remote story branch does not descend from pushed_sha",
            pushed_sha,
            tip,
        )


def resume_pushed_worktree(
    project_root: str,
    story_id: str,
    pushed_sha: str | None,
    target_ref: str | None,
) -> tuple[bool, str | None, str]:
    """Rebuild the worktree of a push-delivery story whose landing discarded
    it, from the pushed story branch, and bring the branch onto the current
    target by a local merge (never a rebase: that would rewrite the pushed
    history and need a force-push to the open PR; never pushes).

    Returns (resumed, merged_tip, status). Status is "" when nothing was
    done (the worktree exists or there is no pushed sha), else `merged`
    (`merged_tip` is the target tip merged in: the caller re-pins its
    base_ref to it), `up_to_date`, or `conflict` (merge aborted, HEAD stays
    on the pushed branch; the land-time merge handles the conflict). Raises
    WorkspaceError when the pushed commit cannot be restored and
    HeadGuardError when the restored branch does not descend from it (the
    worktree is removed again: the next round must not reuse it unguarded)."""
    wt = worktree_path(project_root, story_id)
    if wt.exists() or not pushed_sha:
        return False, None, ""
    repo = _repo_root(project_root)
    try:
        restore_worktree(project_root, story_id)
    except WorkspaceError as e:
        try:
            _git(repo, "cat-file", "-e", f"{pushed_sha}^{{commit}}")
        except WorkspaceError:
            raise e from None
        # the remote branch is unreachable or gone, but the pushed commit is
        # in the shared object store
        _git(repo, "worktree", "prune")
        # -B resets the branch; a failed save here stops the reset
        _save_branch(repo, story_id, pushed_sha)
        _git(repo, "worktree", "add", "-B", f"fubala/{story_id}", str(wt), pushed_sha)
    try:
        assert_descends_from_pushed(wt, "HEAD", pushed_sha)
    except HeadGuardError:
        discard(project_root, story_id)
        raise
    tip, status, _ = _merge_target_into_pushed(wt, project_root, story_id, target_ref)
    return True, tip, status


def _merge_target_into_pushed(
    wt: Path, project_root: str, story_id: str, target_ref: str | None
) -> tuple[str | None, str, str]:
    """Merge the story's target tip into the worktree branch (see
    `resume_pushed_worktree`). Returns (merged_tip, status, target_sha)."""
    repo = _repo_root(project_root)
    set_story_target(project_root, story_id, target_ref)
    target_sha = _git(repo, "rev-parse", f"{_target_tip(repo, story_id)}^{{commit}}").strip()
    if _is_ancestor(wt, target_sha, "HEAD"):
        return None, "up_to_date", target_sha
    try:
        _git(
            wt,
            "-c",
            "user.name=fubala",
            "-c",
            "user.email=fubala@local",
            "merge",
            "--no-ff",
            "-m",
            f"merge {target_sha[:12]} into fubala/{story_id}",
            target_sha,
        )
    except WorkspaceError:
        conflicted = _conflicted_paths(wt)
        try:
            _git(wt, "merge", "--abort", ok_codes=(1, 128))
        except WorkspaceError as ae:
            log.debug("git merge --abort resuming %s failed: %s", story_id, ae)
        if not conflicted:
            raise
        return None, "conflict", target_sha
    return target_sha, "merged", target_sha


def realign_pushed_worktree(
    project_root: str,
    story_id: str,
    pushed_sha: str | None,
    target_ref: str | None,
    repo_row: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[bool, str | None, str, str]:
    """Realign an EXISTING worktree whose HEAD lacks the story's `pushed_sha`
    (an old reject reset it to main) onto the remote story branch, then merge
    the target in like `resume_pushed_worktree`. Own work (commits and unsaved
    files) is saved under fubala-wip/ before the reset; a clean worktree
    already on the target saves nothing. A failed save raises and leaves the
    worktree as it is. The old HEAD is returned for the audit note.

    Returns (realigned, base_to_pin, status, old_head); (False, None, "", "")
    when the worktree is missing, there is no pushed sha, or HEAD already
    contains it. `base_to_pin` is the target sha for `merged`/`up_to_date`
    and the merge-base with the target for `conflict`. Raises WorkspaceError
    (naming the sha) when the remote branch or commit is gone: no local
    fallback, never a coder round on a branch without the pushed work."""
    wt = worktree_path(project_root, story_id)
    if not wt.exists() or not pushed_sha or _is_ancestor(wt, pushed_sha, "HEAD"):
        return False, None, "", ""
    repo = _repo_root(project_root)
    old_head = _git(wt, "rev-parse", "HEAD").strip()
    branch = f"fubala/{story_id}"
    tracking = f"refs/remotes/origin/{branch}"
    try:
        _git_remote(
            repo_row,
            repo,
            "fetch",
            "origin",
            _fetch_refspec(branch),
            extra_env=extra_env,
        )
        _git(repo, "rev-parse", "--verify", "--quiet", f"{tracking}^{{commit}}")
        _git(repo, "cat-file", "-e", f"{pushed_sha}^{{commit}}")
    except WorkspaceError as e:
        raise WorkspaceError(
            f"pushed_sha {pushed_sha} unreachable: remote branch {branch} gone ({e})"
        ) from None
    assert_descends_from_pushed(wt, tracking, pushed_sha)
    root = str(repo)
    target = target_ref or "HEAD"
    branch_head = find_sha(root, f"refs/heads/{branch}")
    # None (git cannot tell) must save, never skip
    if not (
        not unsaved_paths(wt)
        and is_ancestor(root, old_head, target) is True
        and (not branch_head or is_ancestor(root, branch_head, target) is True)
    ):
        _save_branch(repo, story_id, tracking, wt)
    _git(wt, "checkout", "-f", "-B", branch, tracking)
    _git(wt, "reset", "--hard", tracking)
    tip, status, target_sha = _merge_target_into_pushed(wt, project_root, story_id, target_ref)
    base = tip
    if status == "up_to_date":
        base = target_sha
    elif status == "conflict":
        base = _git(wt, "merge-base", "HEAD", target_sha).strip()
    return True, base, status, old_head


def conflict_start_head(wt: Path, story_id: str, pushed_sha: str | None) -> str:
    """The story's own head a conflict round must start from: the remote
    story branch tip, else `pushed_sha`, else the worktree HEAD. A worktree
    behind it is fast-forwarded; one that does not descend from it raises
    HeadGuardError."""
    head = _git(wt, "rev-parse", "HEAD").strip()
    try:
        tip = _git(
            wt, "rev-parse", "-q", "--verify", f"refs/remotes/origin/fubala/{story_id}"
        ).strip()
    except WorkspaceError:
        tip = ""
    expected = tip or pushed_sha or head
    if tip:
        assert_descends_from_pushed(wt, tip, pushed_sha)
    elif pushed_sha:
        assert_descends_from_pushed(wt, head, pushed_sha)
    if head == expected:
        return head
    if _is_ancestor(wt, head, expected):
        _git(wt, "merge", "--ff-only", expected)
        return expected
    if _is_ancestor(wt, expected, head):
        return expected
    raise _first_parent_guard_error(head, expected)


def conflict_review_delta(
    project_root: str, story_id: str, start: str, files: list[str]
) -> tuple[str, str]:
    """(delta, story_diff) of a committed conflict round that began at `start`:
    what HEAD changes against the automatic merge of `start` and the target
    commit it took in (all paths), and the story's own diff of `files` (of
    every path without any)."""
    wt = restore_worktree(project_root, story_id)
    taken = _git(wt, "merge-base", target_head(project_root, story_id), "HEAD").strip()
    # exit 1: conflicts; the tree then holds the markers
    tree = _git(
        wt,
        "merge-tree",
        "--write-tree",
        "--no-messages",
        "--name-only",
        start,
        taken,
        ok_codes=(1,),
    ).split("\n", 1)[0]
    delta = _git(wt, "diff", tree, "HEAD")
    base = _git(wt, "merge-base", taken, start).strip()
    story_diff = _git(wt, "--literal-pathspecs", "diff", base, start, "--", *files)
    return delta, story_diff


def changed_files(root: Path | str, a: str, b: str) -> str:
    return _git(Path(root), "diff", "--name-only", a, b)


def verify_landed(root: Path | str, target: str, sha: str) -> list[str]:
    """Fetch origin/<target>, require sha to be its ancestor, return sha's changed files."""
    _git(Path(root), "fetch", "origin", target)
    behind = _git(Path(root), "rev-list", "--count", sha, "--not", tracking(target)).strip()
    if behind != "0":
        raise NotAncestorError(f"{sha} is not an ancestor of origin/{target}")
    return changed_files(root, f"{sha}^1", sha).split()


# ---- git proofs (finish.py): every check answers True, False or None (unknown)


def has_origin(project_root: str, remote: str = "origin") -> bool:
    """False only when git says there is no such remote (exit 2). Any other git
    failure raises WorkspaceError: never None, which would read as "no"."""
    # exit 2 prints nothing on stdout; an existing origin prints its URL
    return bool(_git(_repo_root(project_root), "remote", "get-url", remote, ok_codes=(2,)))


def _origin_known(project_root: str, remote: str = "origin") -> bool:
    """`has_origin`, with its failure named as OriginUnknown."""
    try:
        return has_origin(project_root, remote)
    except WorkspaceError as e:
        raise OriginUnknown(f"cannot tell whether origin exists: {e}") from e


def merge_blocker(project_root: str, story_id: str) -> str | None:
    """Why merge delivery may not even start; None when it may."""
    if not has_origin(project_root):
        return "no origin remote"
    if not branch_head(project_root, story_id):
        return f"branch fubala/{story_id} is missing"
    return None


def tracking(branch: str) -> str:
    """The full ref of origin's `branch`; `origin/<branch>` can name a local one."""
    return f"refs/remotes/origin/{branch}"


def _fetch_refspec(branch: str, remote: str = "origin") -> str:
    """The forced fetch refspec from <branch> to its remote-tracking ref."""
    return f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"


def fetch_branch(
    project_root: str,
    branch: str,
    repo: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> bool | None:
    """Fetch origin/<branch>. True: fetched; False: the remote has no such
    branch; None: no origin or the remote cannot be read."""
    try:
        if not has_origin(project_root):
            return None
    except WorkspaceError as e:
        log.info("fetch of %s failed: %s", branch, e)
        return None
    root = _repo_root(project_root)
    try:
        _git_remote(
            repo,
            root,
            "fetch",
            "origin",
            _fetch_refspec(branch),
            extra_env=extra_env,
        )
        return True
    except WorkspaceError as e:
        log.info("fetch of %s failed: %s", branch, e)
    try:
        listed = _git_remote(
            repo, root, "ls-remote", "origin", f"refs/heads/{branch}", extra_env=extra_env
        )
    except WorkspaceError:
        return None
    return None if listed.strip() else False


def fetch_target_strict(
    project_root: str,
    branch: str,
    repo: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> None:
    """Fetch origin/<branch> inside the push retry window; RemoteError when
    it cannot be done."""
    try:
        root = _repo_root(project_root)
    except WorkspaceError as e:
        raise RemoteError(str(e)) from e
    _with_retry(
        "fetch",
        branch,
        lambda: _git_remote(
            repo,
            root,
            "fetch",
            "origin",
            _fetch_refspec(branch),
            extra_env=extra_env,
        ),
    )


def remote_default_branch(
    project_root: str,
    repo: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> str:
    root = _repo_root(project_root)
    ref = _remote_default_ref(root, "origin", repo, extra_env)
    if ref == "refs/remotes/origin/HEAD":
        ref = _git(root, "symbolic-ref", ref).strip()
    return ref.removeprefix("refs/remotes/origin/")


def resolve_sha(project_root: str, ref: str) -> str:
    """The full commit sha of `ref`, "" when git does not have it."""
    try:
        return _git(
            _repo_root(project_root), "rev-parse", "-q", "--verify", f"{ref}^{{commit}}"
        ).strip()
    except WorkspaceError:
        return ""


def find_sha(project_root: str, ref: str) -> str:
    """resolve_sha for callers that remove code: "" only when git answered that
    there is no such commit, WorkspaceError when git could not answer."""
    root = Path(project_root)
    if ref.startswith("refs/"):
        out = _git(root, "for-each-ref", "--format=%(refname) %(objectname)", ref)
        return dict(line.split() for line in out.splitlines()).get(ref, "")
    return _git(root, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", ok_codes=(1,)).strip()


def parents(project_root: str, sha: str) -> list[str]:
    try:
        out = _git(_repo_root(project_root), "rev-list", "--parents", "-n", "1", sha)
    except WorkspaceError:
        return []
    return out.split()[1:]


def is_ancestor(project_root: str, old: str, new: str) -> bool | None:
    if not resolve_sha(project_root, old) or not resolve_sha(project_root, new):
        return None
    try:
        root = _repo_root(project_root)
        return _git(root, "rev-list", "--count", old, "--not", new).strip() == "0"
    except WorkspaceError:
        return None


def _tree(root: Path, ref: str) -> str:
    return _git(root, "rev-parse", "--verify", f"{ref}^{{tree}}").strip()


def merged_tree_matches(project_root: str, ours: str, theirs: str, result: str) -> bool | None:
    """True when git's own merge of `ours` and `theirs` has `result`'s tree;
    None when git cannot tell."""
    if not all(resolve_sha(project_root, s) for s in (ours, theirs, result)):
        return None
    root = _repo_root(project_root)
    try:
        # exit 1 is a conflict (more than the tree line follows), not an error
        lines = _git(
            root, "merge-tree", "--write-tree", ours, theirs, ok_codes=(1,)
        ).splitlines()
        return len(lines) == 1 and lines[0].strip() == _tree(root, result)
    except WorkspaceError:
        return None


def merge_base_with_target(project_root: str, story_id: str) -> str | None:
    """Merge base of the story's target tip and its branch; None on a git error."""
    try:
        repo = _repo_root(project_root)
        tip = _target_tip(repo, story_id)
        return _git(repo, "merge-base", tip, f"fubala/{story_id}").strip()
    except WorkspaceError:
        return None


def merges_cleanly(project_root: str, story_id: str) -> bool | None:
    """True when the story's target tip merges into its branch without a
    conflict and the story adds something to it (a merged tree equal to the
    target's own is False); None when git cannot tell."""
    try:
        repo = _repo_root(project_root)
        target = _git(
            repo, "rev-parse", "--verify", f"{_target_tip(repo, story_id)}^{{commit}}"
        ).strip()
        # exit 1 is a conflict (more than the tree line follows), not an error
        lines = _git(
            repo, "merge-tree", "--write-tree", target, f"fubala/{story_id}", ok_codes=(1,)
        ).splitlines()
        return len(lines) == 1 and lines[0].strip() != _tree(repo, target)
    except WorkspaceError:
        return None


def own_work(project_root: str, head: str, base_side: str) -> bool | None:
    """At least one commit of head is not on the base side, and the diff from
    their merge base to head is not empty."""
    if not resolve_sha(project_root, head) or not resolve_sha(project_root, base_side):
        return None
    root = _repo_root(project_root)
    try:
        if _git(root, "rev-list", "--count", head, "--not", base_side).strip() == "0":
            return False
        base = _git(root, "merge-base", base_side, head).strip()
        return _tree(root, base) != _tree(root, head)
    except WorkspaceError:
        return None


def _first_parent_line(root: Path, ref: str) -> set[str]:
    return set(_git(root, "rev-list", "--first-parent", ref).split())


def own_work_after_landing(
    project_root: str, head: str, target: str, base_ref: str | None
) -> bool | None:
    """Own work for a head that is already on origin/<target>, where
    `own_work` always finds nothing."""
    if not base_ref:
        return False
    if not all(resolve_sha(project_root, s) for s in (head, base_ref, tracking(target))):
        return None
    root = _repo_root(project_root)
    try:
        line = _first_parent_line(root, tracking(target))
        head = resolve_sha(project_root, head)
        if head in line:
            return False
        compare = base_ref
        for merge_sha in _git(
            root, "rev-list", "--first-parent", "--merges", f"{base_ref}..{head}"
        ).split():
            sides = parents(project_root, merge_sha)
            if len(sides) == 2 and sides[1] in line:
                compare = sides[1]
                break
        return _tree(root, head) != _tree(root, compare)
    except WorkspaceError:
        return None


def only_target_merges(
    project_root: str,
    approved: str,
    head: str,
    onto: list[str],
    recorded: set[str] | frozenset[str] = frozenset(),
) -> tuple[bool | None, list[str]]:
    """(verdict, offending shas): head equals or descends from `approved` and
    every first-parent commit between them is a clean merge of the target or
    a commit a conflict round recorded. `onto` names the target as it was
    before the landing; a merge of anything it does not hold is offending."""
    head_sha = resolve_sha(project_root, head)
    approved_sha = resolve_sha(project_root, approved)
    if not head_sha or not approved_sha:
        return None, []
    if head_sha == approved_sha:
        return True, []
    root = _repo_root(project_root)
    descends = is_ancestor(project_root, approved_sha, head_sha)
    if descends is None:
        return None, []
    if not descends:
        return False, [head_sha]
    tips = [sha for sha in (resolve_sha(project_root, ref) for ref in onto) if sha]
    if onto and not tips:
        return None, []
    bad: list[str] = []
    unknown = False
    for sha in _git(
        root, "rev-list", "--first-parent", f"{approved_sha}..{head_sha}"
    ).split():
        if sha in recorded:
            continue
        sides = parents(project_root, sha)
        if len(sides) != 2:
            bad.append(sha)
            continue
        held = [is_ancestor(project_root, sides[1], t) for t in tips]
        if True not in held:
            if None in held:
                unknown = True
            else:
                bad.append(sha)
            continue
        clean = merged_tree_matches(project_root, sides[0], sides[1], sha)
        if clean is None:
            unknown = True
        elif not clean:
            bad.append(sha)
    if bad:
        return False, bad
    return (None if unknown else True), []


def worktree_dirty(project_root: str, story_id: str) -> bool:
    """True when the story worktree holds uncommitted changes."""
    wt = worktree_path(project_root, story_id)
    if not wt.exists():
        return False
    return bool(_git(wt, "status", "--porcelain").strip())


def current_branch(project_root: str) -> str:
    """The branch the root checkout is on, "" when detached."""
    name = _git(_repo_root(project_root), "rev-parse", "--abbrev-ref", "HEAD").strip()
    return "" if name == "HEAD" else name


def merge_base_into_story(
    project_root: str,
    story_id: str,
    base: str,
    repo: Repo | None = None,
    extra_env: dict[str, str] | None = None,
    pushed_sha: str | None = None,
) -> tuple[str, str, list[str]]:
    """Merge `origin/<base>` into `origin/fubala/<id>` in the story worktree
    and push the result: the fallback for forges whose API cannot update a PR
    branch. Returns (status, sha, conflicts); status is `up_to_date`, `merged`
    or `conflict`. Never forces: a rejected push raises WorkspaceError.

    Idempotent across restarts: a merge made but never pushed is pushed
    as it is, never merged a second time."""
    wt = restore_worktree(project_root, story_id)
    branch = f"fubala/{story_id}"
    remote_branch = f"origin/{branch}"
    remote_base = tracking(base)
    _git_remote(repo, wt, "fetch", "origin", extra_env=extra_env)

    tip = _git(wt, "rev-parse", remote_branch).strip()
    assert_descends_from_pushed(wt, tip, pushed_sha)

    def is_ancestor(old: str, new: str) -> bool:
        return _is_ancestor(wt, old, new)

    def head() -> str:
        return _git(wt, "rev-parse", "HEAD").strip()

    def push() -> None:
        _git_remote(repo, wt, "push", "origin", f"HEAD:refs/heads/{branch}", extra_env=extra_env)

    if is_ancestor(remote_base, remote_branch):
        return "up_to_date", tip, []
    if is_ancestor(remote_base, "HEAD") and is_ancestor(remote_branch, "HEAD"):
        assert_first_parent(wt, tip)
        push()
        return "merged", head(), []
    try:
        _git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    except WorkspaceError:
        pass
    else:
        _git(wt, "merge", "--abort")
    if _git(wt, "status", "--porcelain").strip():
        raise WorkspaceError(f"worktree of {branch} has uncommitted changes: not merging")
    _git(wt, "checkout", "-B", branch, remote_branch)
    try:
        _git(wt, "merge", "--no-ff", remote_base, "-m", f"merge {base} into {branch}")
    except WorkspaceError as e:
        conflicts = [
            line.strip()
            for line in _git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
            if line.strip()
        ]
        try:
            _git(wt, "merge", "--abort")
        except WorkspaceError as ae:
            log.debug("git merge --abort merging %s into %s failed: %s", base, branch, ae)
        if not conflicts:
            raise WorkspaceError(f"merge of {base} into {branch} failed: {e}") from e
        return "conflict", head(), conflicts
    assert_first_parent(wt, tip)
    push()
    return "merged", head(), []


def behind_main(project_root: str, story_id: str) -> bool:
    """True when the project root's HEAD is not an ancestor of the story
    branch, i.e. main moved past what the story has taken in."""
    repo = _repo_root(project_root)
    main_head = _git(repo, "rev-parse", _target_tip(repo, story_id)).strip()
    try:
        _git(repo, "merge-base", "--is-ancestor", main_head, f"fubala/{story_id}")
    except WorkspaceError:
        return True
    return False


def unmerged(
    project_root: str, story_id: str, conflicted_paths: list[str] | None = None
) -> list[str]:
    """Paths still unresolved after a coder resolution round: unmerged in
    the index OR still carrying conflict markers in the worktree files.

    An index-level resolution (`git add`) with markers still in the file,
    and a file edited clean but not yet `git add`-ed, both count as
    unresolved — `workspaces.commit`'s `add -A` would otherwise stage
    markers as a resolution.

    Marker scanning is scoped to the files the STORY touched plus whatever
    `conflicted_paths` the take-in reported: a literal `<<<<<<<` line in an
    untouched main file is pre-existing project content, not a conflict
    this story must resolve. Index U-status applies unconditionally."""
    wt = worktree_path(project_root, story_id)
    if not wt.exists():
        return []
    index_unmerged = _conflicted_paths(wt)
    scan = set(_story_touched_paths(project_root, story_id))
    scan.update(p for p in (conflicted_paths or []) if p)
    marker_paths = _marker_paths(wt, sorted(scan))
    unresolved: list[str] = []
    seen: set[str] = set()
    for p in [*index_unmerged, *marker_paths]:
        if p and p not in seen:
            seen.add(p)
            unresolved.append(p)
    return unresolved


def diff_file_stats(diff: str) -> list[tuple[str, int, int]]:
    """Per-file added/removed line counts parsed from a unified diff
    (`diff --git a/… b/…` sections; +/- lines, excluding +++/---). Renames
    and binary entries yield approximate counts — review aid only."""
    files: list[tuple[str, int, int]] = []
    path: str | None = None
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            if path is not None:
                files.append((path, added, removed))
            _, _, rest = line.partition(" b/")
            path = rest or line[len("diff --git "):]
            added = removed = 0
        elif path is not None:
            if line.startswith("+") and not line.startswith("+++"):
                added += 1
            elif line.startswith("-") and not line.startswith("---"):
                removed += 1
    if path is not None:
        files.append((path, added, removed))
    return files


def diff(
    project_root: str,
    story_id: str,
    base_ref: str | None = None,
    max_chars: int | None = 60_000,
) -> str:
    """Unified diff of the worktree against its base commit.

    Includes both committed and uncommitted changes: diff from base_ref to
    the staged worktree. Without base_ref, falls back to workdir vs HEAD.
    Capped at max_chars by default with a clear truncation notice; pass
    max_chars=None for the complete uncapped diff.
    """
    wt = worktree_path(project_root, story_id)
    if not wt.exists() or not _registered_worktree(wt):
        return ""
    scratch = _stage_scratch_index(wt)
    try:
        against = _diff_base(project_root, story_id, base_ref)
        # same throwaway index: the freshly staged (possibly untracked)
        # files are what the diff must compare against the base commit
        raw = _git(wt, "diff", against, env={"GIT_INDEX_FILE": str(scratch)})
        if max_chars is not None and len(raw) > max_chars:
            return raw[:max_chars] + f"\n\n[... diff truncated at {max_chars} characters ...]\n"
        return raw
    finally:
        _unlink_quietly(scratch)


def merge_review(
    project_root: str, story_id: str, base_ref: str | None, diff_text: str
) -> tuple[str, list[str]] | None:
    """For a merge story (the branch took in the default branch on top of its
    target): the part of `diff_text` the merge itself decided, and the paths
    taken over unchanged from one parent. None for any other story, and when
    git cannot tell: the caller then reviews the full diff.

    Decided: conflicted, or different from both parents, or different from
    git's own merge of the two."""
    try:
        repo = _repo_root(project_root)
        target = _target_tip(repo, story_id)
        if target == "HEAD":
            return None
        wt = worktree_path(project_root, story_id)
        epic = _diff_base(project_root, story_id, base_ref)
        default = (
            "refs/remotes/origin/HEAD" if target.startswith("refs/remotes/") else "HEAD"
        )
        main = _git(repo, "merge-base", default, f"fubala/{story_id}").strip()
        if _git(repo, "rev-list", "--count", main, "--not", epic).strip() == "0":
            return None
        scratch = _stage_scratch_index(wt)
        try:
            result = _git(wt, "write-tree", env={"GIT_INDEX_FILE": str(scratch)}).strip()
        finally:
            _unlink_quietly(scratch)

        def differs(tree: str) -> set[str]:
            """Paths whose mode or blob (or presence) differs from the result."""
            out = _git(
                repo, "diff-tree", "-r", "-z", "--no-renames", "--name-only", tree, result
            )
            return {p for p in out.split("\0") if p}

        # exit 1 means conflicts: the tree line, then the conflicted paths
        merged = _git(
            repo, "merge-tree", "--write-tree", "-z", "--name-only", "--no-messages",
            epic, main, ok_codes=(1,),
        ).split("\0")  # fmt: skip
        changed = differs(epic)
        decided = {p for p in merged[1:] if p}
        decided |= (changed & differs(main)) | differs(merged[0])
        parts = []
        for block in re.split(r"(?m)^(?=diff --git )", diff_text):
            paths = _header_paths(block)
            if not paths or any(p not in changed or p in decided for p in paths):
                parts.append(block)
        # a decided path equal to the epic side has no block of its own
        for path in sorted(decided - changed):
            block = _git(
                repo, "--literal-pathspecs", "diff", "--no-renames", main, result, "--", path
            )
            head, _, rest = block.partition("\n")
            parts.append(
                f"{head}\nvs main (the result equals the epic side)\n{rest}"
                if block
                else f"diff --git a/{path} b/{path}\n"
                "conflict with no difference to show: read this file\n"
            )
        return "".join(parts), sorted(changed - decided)
    except WorkspaceError as e:
        log.warning("classifying the merge of %s failed: %s", story_id, e)
        return None


def _header_paths(block: str) -> list[str]:
    """Both paths of a block's `diff --git` header; empty when unparsable."""
    m = re.search(
        r'(?m)^diff --git ("a/(?:[^"\\]|\\.)*"|a/.*?) ("b/(?:[^"\\]|\\.)*"|b/.*)$', block
    )
    return [_unescape_porcelain_path(side)[2:] for side in m.groups()] if m else []


def diff_added_paths(diff_text: str) -> list[str]:
    """Added file paths from a unified diff (pure — no git, no worktree).

    Only genuinely ADDED paths count: `+++ b/<path>` lines whose counterpart
    `---` side is `/dev/null` (renames/modifications are not mass additions).
    Used by the vendored-dependency guard over the base_ref diff."""
    added: list[str] = []
    old_side: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            old_side = None  # new file section
        elif line.startswith("--- "):
            old_side = line[4:].strip()
        elif line.startswith("+++ "):
            if old_side == "/dev/null":
                added.append(_strip_ab_prefix(line[4:].strip()))
            old_side = None
    return added


def _strip_ab_prefix(path: str) -> str:
    return path[2:] if path.startswith(("a/", "b/")) else path


def _diff_base(project_root: str, story_id: str, base_ref: str | None) -> str:
    """What `diff` compares the worktree against.

    With a pinned base_ref and an existing story branch, the base is the
    merge-base of the project root's HEAD and that branch — computed in the
    PROJECT ROOT, never inside the worktree (there HEAD is the story branch
    itself, so the merge-base is its own tip and every diff would come back
    empty: "coder produced no changes"). After take_in_main this is current
    main, so main's own progress never leaks into the story's diff; with no
    merge taken in it equals the fork point, preserving the old behavior.
    Any git hiccup falls back to the raw pin."""
    if not base_ref:
        return "HEAD"
    repo = _repo_root(project_root)
    branch = f"fubala/{story_id}"
    try:
        if not _branch_exists(repo, branch):
            return base_ref
        base = _git(repo, "merge-base", _target_tip(repo, story_id), branch).strip()
    except WorkspaceError:
        return base_ref
    return base or base_ref


def _stage_scratch_index(wt: Path) -> Path:
    """Stage everything into a throwaway index so diffs include untracked
    files WITHOUT writing the worktree's shared index.lock — a poll of
    GET /stories/{id} must never race the coder's commit in the same
    worktree, and must never leave the board's read as a side effect.

    The scratch index starts FILLED (a copy of the real index, else
    `read-tree HEAD`), never empty: `add -A` into an empty index treats
    tracked files that match .gitignore as ignored and leaves them out, so
    the diff reported them as deleted (homelab2 `.playwright-mcp/`). A
    filled index keeps them tracked. The real index is only read: git
    writes it by atomic rename, so a plain copy is consistent and takes no
    index.lock.

    Returns the scratch index path: callers diff against it, then remove it."""
    scratch = _scratch_index_path(wt)
    _unlink_quietly(scratch)
    env = {"GIT_INDEX_FILE": str(scratch)}
    seeded = False
    try:
        real = Path(_git(wt, "rev-parse", "--git-path", "index").strip())
        if not real.is_absolute():
            real = wt / real
        shutil.copyfile(real, scratch)
        seeded = True
    except (OSError, WorkspaceError) as e:
        log.debug("copying real index for %s failed: %s", wt, e)
    if not seeded:
        _unlink_quietly(scratch)
        try:
            _git(wt, "read-tree", "HEAD", env=env)
        except WorkspaceError as e:
            log.debug("read-tree HEAD for %s failed (unborn?): %s", wt, e)
    _git(wt, "add", "-A", env=env)
    return scratch


def _unlink_quietly(path: Path) -> None:
    """Remove a scratch file if present; absence or failure is non-fatal."""
    try:
        path.unlink()
    except OSError as e:
        log.debug("removing %s failed: %s", path, e)


def _scratch_index_path(wt: Path) -> Path:
    """Where the throwaway index lives.

    A linked worktree's `.git` is a FILE (the gitdir pointer), not a
    directory — so `wt/.git/anything` fails with "Not a directory". The
    scratch index must sit inside the real git dir instead, which
    --absolute-git-dir reports for both main checkouts and worktrees.

    UNIQUE PER CALL, never one shared name: the board poll (capped
    `code_diff` on GET /stories/{id}) and the code reviewer (uncapped diff
    in `Runner._run_code_review`) stage into a scratch index from different
    threads over the same worktree. With a single fixed path, one caller's
    `_unlink_quietly` landed between the other's `add -A` and its `diff`,
    so git compared the base commit against a missing (read: empty) index —
    every tracked file showed as deleted, the "diff" collapsed to a few
    hundred chars, and the reviewer silently reviewed one chunk of nothing.
    Per-call names keep concurrent diffs independent; each call still
    removes only its own file."""
    git_dir = _git(wt, "rev-parse", "--absolute-git-dir").strip()
    return Path(git_dir) / f"fubala-scratch-index-{os.getpid()}-{next(_SCRATCH_SEQ)}"



def _registered_worktree(wt: Path) -> bool:
    """True only if wt is a live git worktree whose top-level is itself —
    protects against committing/diffing in the MAIN checkout when a
    worktree was removed mid-run (the 005 incident: a story commit landed
    on main with the operator's uncommitted files)."""
    try:
        top = _git(wt, "rev-parse", "--show-toplevel").strip()
    except WorkspaceError:
        return False
    return Path(top).resolve() == wt.resolve()


def _unescape_porcelain_path(raw: str) -> str:
    """Undo git's quoted-path encoding (`"a b/\303\251.txt"` → `a b/é.txt`).

    git quotes any path containing non-ASCII (or quotes/backslashes/control
    chars) and octal-escapes the high bytes; a literal parse would hand the
    guard a path git then fails to unstage."""
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return raw
    try:
        return codecs.decode(raw[1:-1], "unicode_escape").encode("latin-1").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return raw


def staged_paths(porcelain: str) -> list[str]:
    """Paths with STAGED changes from `git status --porcelain` output.

    Pure (no git, no worktree): line XY + space + path (+ ` -> ` + dst for
    renames). Only index-side codes count — X is the index status, Y the
    worktree's; `??` (untracked) is not staged, ` M` (worktree-only edit)
    is not either. Untracked-but-unstaged artefacts are therefore invisible
    here, which is exactly the contract: the guard is pre-commit only."""
    out: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        x, y = line[0], line[1]
        if x in (" ", "?", "!"):
            continue
        path = _unescape_porcelain_path(line[3:])
        if y in ("C", "R"):
            path = path.split(" -> ")[0]
        out.append(path)
    # de-duplicate (a rename can appear with both sides parsed) while
        # keeping a stable order for the note/callers
    seen: set[str] = set()
    unique: list[str] = []
    for p in out:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def artefact_matches(paths: list[str]) -> list[str]:
    """Subset of `paths` whose components look like build artefacts.

    Pure: `build`, `dist`, `.venv` match whole components anywhere in the
    path; `*.egg-info` matches a component ENDING in `.egg-info`. So
    `build/lib/x.py` and `pkg.egg-info/PKG-INFO` are artefacts, while
    `src/dist_helper.py`, `dist_utils/x.py` and `tools/build.py` are not —
    substring matching would eat legitimate files."""
    matched: list[str] = []
    for path in paths:
        parts = PurePosixPath(path).parts
        if any(
            seg in ARTEFACT_NAMES
            or (bool(ARTEFACT_SUFFIXES) and seg.endswith(ARTEFACT_SUFFIXES))
            for seg in parts
        ):
            matched.append(path)
    return matched


GitFn = Callable[..., str]
"""`git(*args, ok_codes=())` -> stdout, raising WorkspaceError: the local
`_git` bound to a worktree, or a worker pod's `PodExecutor.git`."""


def _local_git(wt: Path) -> GitFn:
    def git(*args: str, ok_codes: tuple[int, ...] = ()) -> str:
        return _git(wt, *args, ok_codes=ok_codes)

    return git


def _rm_cached_batches(git: GitFn, paths: list[str]) -> None:
    """`git rm -r -f -q --cached -- <paths>` in batches — the exact unstage.

    `--cached` untracks from the index alone and leaves the worktree file
    on disk; `-f` only overrides the "differs from HEAD" safety check (a
    freshly regenerated artefact always differs). Used INSTEAD of `git
    reset --`: reset restores the HEAD entry, so an artefact a previous
    coder round already committed (the ems worktrees bbac771/4d74aba shape)
    would stay tracked forever; rm --cached drops it and the commit then
    records the deletion. It also works on an unborn branch, where reset
    has no HEAD to reset to."""
    for start in range(0, len(paths), UNSTAGE_BATCH):
        batch = paths[start : start + UNSTAGE_BATCH]
        try:
            git(
                "rm",
                "-r",
                "-f",
                "-q",
                "--cached",
                "--",
                *batch,
                ok_codes=(1, 128),
            )
        except WorkspaceError as e:
            log.warning("rm --cached of %s failed: %s", batch[:3], e)


def _tracked_artefact_roots(git: GitFn) -> list[str]:
    """Artefact paths ALREADY in the index before this round's `add -A`.

    `git ls-files` lists index entries, so a `build/lib/...` a previous
    coder round committed shows up here even though `git status` reports
    it as clean (unchanged) — the guard over `staged_paths` alone would
    never see it and the artefact would stay tracked forever. Returns the
    exact tracked paths (not just roots) so `rm --cached` can batch them.
    """
    try:
        out = git("ls-files", "-z").split("\0")
    except UndecodableOutput:
        raise
    except WorkspaceError as e:
        log.debug("ls-files failed: %s", e)
        return []
    return artefact_matches([p for p in out if p])


def _base_tracked(project_root: str, story_id: str, base_ref: str | None, wt: Path) -> set[str]:
    """Paths tracked at the story's base: the guard never drops these.

    Union of the trees of `base_ref`, the `_diff_base` merge-base and (mid
    merge) MERGE_HEAD. Always read locally, never through a pod's git. No
    `base_ref` means the merge-base of the root HEAD and the story branch.
    Any lookup failure falls back to the worktree HEAD tree: when in doubt,
    delete nothing that is already tracked."""

    def tree(where: Path, ref: str) -> set[str]:
        out = _git(where, "ls-tree", "-r", "--name-only", "-z", ref)
        return {p for p in out.split("\0") if p}

    try:
        repo = _repo_root(project_root)
        if base_ref is None:
            base_ref = _git(
                repo, "merge-base", _target_tip(repo, story_id), f"fubala/{story_id}"
            ).strip()
        paths = tree(wt, base_ref) | tree(wt, _diff_base(project_root, story_id, base_ref))
        try:
            merge_head = _git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD").strip()
        except WorkspaceError:
            merge_head = ""
        if merge_head:
            paths |= tree(wt, merge_head)
        return paths
    except UndecodableOutput:
        raise
    except WorkspaceError as e:
        log.debug("base tree lookup for %s failed: %s", story_id, e)
    try:
        return tree(wt, "HEAD")
    except UndecodableOutput:
        raise
    except WorkspaceError:
        return set()


def _refuse_base_artefact_deletions(git: GitFn, protected: set[str], base: str) -> None:
    """Raise when base-tracked artefact paths are missing from the index."""
    try:
        index = {p for p in git("ls-files", "-z").split("\0") if p}
    except UndecodableOutput:
        raise
    except WorkspaceError as e:
        log.debug("ls-files failed: %s", e)
        return
    missing = sorted(set(artefact_matches(sorted(protected))) - index)
    if not missing:
        return
    shown = " ".join(missing[:20])
    rest = f" (and {len(missing) - 20} more)" if len(missing) > 20 else ""
    raise ArtefactDeletionRefused(
        f"refusing to commit: {len(missing)} artefact path(s) tracked at the story's "
        f"base would be deleted: {shown}{rest}. Restore them in the story worktree "
        f"with `git checkout {base} -- <paths>` and commit."
    )


def _unstage_paths(git: GitFn, paths: list[str]) -> list[str]:
    """Remove artefact paths from the index (worktree files untouched).

    Batching keeps pathspec lists bounded — a setuptools `build/lib` tree
    can hold thousands of files. Failures are logged, never raised: a
    warning note is the right response, a failed story is not."""
    if not paths:
        return []
    _rm_cached_batches(git, paths)
    return list(paths)


def commit(
    project_root: str,
    story_id: str,
    message: str,
    on_artefacts: Callable[[list[str]], None] | None = None,
    git: GitFn | None = None,
    *,
    base_ref: str | None = None,
) -> str:
    """Commit any pending worktree changes onto the story branch.

    `git` (worker pods): run every git command through this callable instead
    of the local worktree (a pod's `PodExecutor.git`); the artefact guard is
    the same either way. The local worktree must still be registered.

    ARTEFACT GUARD: after `add -A` and before committing, staged paths
    matching `ARTEFACT_PATTERNS` (build/, dist/, .venv/, *.egg-info/ — as
    whole path components, at any depth) are unstaged in batches. The
    worktree files stay on disk; only the commit is kept clean. When
    nothing but artefacts were staged, the staged set is empty afterwards
    and the commit is skipped exactly as before. `on_artefacts` (optional,
    runner passes a StoryNote writer) hears the unstaged paths. Paths
    tracked at the story's base (`base_ref`, see `_base_tracked`) are never
    unstaged; a commit that would drop one raises ArtefactDeletionRefused."""
    wt = worktree_path(project_root, story_id)
    if not wt.exists() or not _registered_worktree(wt):
        return ""
    protected = _base_tracked(project_root, story_id, base_ref, wt)
    if git is None:
        git = _local_git(wt)
    git("add", "-A")
    status = git("status", "--porcelain").strip()
    reported: list[str] = []
    # (1) artefacts sitting in the index — which, because `add -A` just ran,
    # covers BOTH a tree this round produced and one an earlier coder round
    # already committed (the bbac771/4d74aba shape: `git status` shows it as
    # clean/unchanged, so the staged-paths guard alone would never see it and
    # it would stay tracked forever). `ls-files` reads the index directly.
    # This runs BEFORE the empty-status bail: a round whose only "change" is
    # a tracked artefact still has to untrack it, otherwise the artefact
    # would ride along in every future commit.
    tracked = [p for p in _tracked_artefact_roots(git) if p not in protected]
    if tracked:
        reported.extend(_unstage_paths(git, tracked))
        # the unstage registers index deletions: refresh so the emptiness
        # check below and the returned status reflect the real staged set
        status = git("status", "--porcelain").strip()
    _refuse_base_artefact_deletions(git, protected, base_ref or "<base>")
    if not status and not reported:
        return ""
    # (2) anything still staged that matches the patterns
    still_staged = staged_paths(git("status", "--porcelain"))
    reported.extend(
        _unstage_paths(git, [p for p in artefact_matches(still_staged) if p not in protected])
    )
    if reported:
        # de-duplicate while keeping a stable order for the note
        seen_paths: set[str] = set()
        unique = [p for p in reported if not (p in seen_paths or seen_paths.add(p))]
        if on_artefacts is not None:
            try:
                on_artefacts(unique)
            except Exception:  # noqa: BLE001 — a note must never fail a commit
                log.exception("artefact-note callback failed")
        # After the unstage the artefacts are UNTRACKED (`??`) in the
        # worktree, so status can be non-empty while nothing is staged —
        # `git commit` would then die on "nothing added to commit". Decide
        # on the STAGED set, not on the raw porcelain text.
        if not staged_paths(git("status", "--porcelain")):
            return ""
    marked = _staged_marker_files(git)
    if marked:
        raise ConflictMarkersRefused("conflict markers in " + ", ".join(marked))
    git("-c", "user.name=fubala", "-c", "user.email=fubala@local", "commit", "-qm", message)
    return status


def _branch_exists(repo: Path, branch: str) -> bool:
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", branch)
    except WorkspaceError:
        return False
    return True


def branch_head(project_root: str, story_id: str) -> str:
    """The story branch's current commit, or "" when the branch is gone.

    A human rejecting at the code gate pins this so the rerun can tell a
    no-op coder round (no new non-merge commits) from a real one. A missing
    branch (discarded worktree, rebuilt repo) reads as "" — callers must
    treat that as "any commit counts", never a no-op."""
    repo = _repo_root(project_root)
    branch = f"fubala/{story_id}"
    if not _branch_exists(repo, branch):
        return ""
    try:
        return _git(repo, "rev-parse", branch).strip()
    except WorkspaceError:
        return ""


def branch_contains(project_root: str, story_id: str, sha: str) -> bool:
    """Whether the story branch's tip contains commit `sha`. Never raises."""
    try:
        repo = _repo_root(project_root)
        branch = f"fubala/{story_id}"
        return _branch_exists(repo, branch) and _is_ancestor(repo, sha, branch)
    except WorkspaceError:
        return False


def head_branch(project_root: str, story_id: str) -> str:
    """The worktree HEAD's branch name — "" when detached or worktree gone.

    The code-review gate compares this to fubala/<story_id>: a coder that
    left the worktree on another branch (the ext/* incident) has commits the
    story branch will not carry, and review should say so while the diff —
    read from the worktree FILES — still shows the change. Never raises: a
    git hiccup reads as "no branch", and the gate is advisory."""
    try:
        wt = worktree_path(project_root, story_id)
    except WorkspaceError:
        return ""
    if not wt.exists() or not _registered_worktree(wt):
        return ""
    try:
        out = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except WorkspaceError:
        return ""
    return "" if out == "HEAD" else out


def commits_since(project_root: str, story_id: str, since_ref: str) -> int:
    """Non-merge first-parent commits on the story branch after `since_ref`.

    `--first-parent` walks the story branch's own line only, so main's own
    progress — reachable through the take-in MERGE commit but not authored
    on this branch — is never counted as coder work (AC4). Coder, fix and
    retry rounds land as ordinary commits directly on the branch, so
    `--no-merges` then counts exactly "work the agent did" without matching
    commit messages. An empty or unknown `since_ref` (missing branch at
    reject time, rebuilt worktree) returns 1: never false-park a story for
    a base we cannot resolve."""
    repo = _repo_root(project_root)
    branch = f"fubala/{story_id}"
    if not _branch_exists(repo, branch):
        # the branch itself is gone: there is nothing to count against, and
        # a rebuilt worktree re-pins base_ref anyway — fail open
        return 1
    since = (since_ref or "").strip()
    if not since:
        return 1
    try:
        out = _git(
            repo,
            "rev-list",
            "--count",
            "--first-parent",
            "--no-merges",
            f"{since}..{branch}",
            ok_codes=(1, 128),
        ).strip()
    except WorkspaceError:
        return 1
    try:
        return int(out)
    except ValueError:
        return 1


def _is_merged(repo: Path, branch: str) -> bool:
    """True when branch is already reachable from HEAD."""
    try:
        _git(repo, "merge-base", "--is-ancestor", branch, "HEAD")
    except WorkspaceError:
        return False
    return True


def _target_worktree(repo: Path, target: str) -> Path:
    """The worktree holding `target` checked out, created when missing."""
    wt = repo / WORKTREE_DIR / "_target" / target
    if not wt.exists():
        _exclude_worktrees_dir(repo)
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", str(wt), target)
    return wt


def merge(
    project_root: str,
    story_id: str,
    target: str | None = None,
    check: Callable[[str], None] | None = None,
) -> str:
    """Merge the story branch back into the main checkout (--no-ff).

    With `target`, merge into the dedicated worktree
    `.fubala-worktrees/_target/<target>` instead and never touch the root
    checkout. That worktree holds `target` checked out, so `git checkout
    <target>` elsewhere fails; the worktree stays until someone removes it by hand
    (`git worktree remove`).

    Idempotent: a branch that is missing or already merged means this
    story was merged before (and its worktree discarded) — report
    "already merged" instead of failing a retried approve. A conflicting
    merge is aborted, so the main checkout keeps neither MERGE_HEAD nor a
    half-staged index."""
    root = _repo_root(project_root)
    repo = _target_worktree(root, target) if target else root
    base_name = target or "main"
    branch = f"fubala/{story_id}"
    # Never silently merged: unmerged paths or leftover markers in the story
    # worktree would be staged as "resolved" by commit()'s `git add -A` and
    # land on main with `<<<<<<<` hunks in them. Refuse before that happens —
    # the approve endpoint surfaces this to the operator instead.
    unresolved = unmerged(project_root, story_id)
    if unresolved:
        raise WorkspaceError(
            f"merge with {base_name} has conflicts — resolve before approving: "
            + ", ".join(unresolved)
        )
    # commit FIRST: until the worktree's work is committed, the branch tip
    # is the fork point itself and would trivially read as "merged"
    commit(project_root, story_id, f"story {story_id}: executed changes")
    if check is not None:
        check(branch_head(project_root, story_id))
    if not _branch_exists(root, branch) or _is_merged(repo, branch):
        log.info("merge story %s skipped: branch %s missing or already merged", story_id, branch)
        return "already merged"
    try:
        output = _git(repo, "merge", "--no-ff", branch, "-m", f"merge story {story_id}")
    except WorkspaceError as e:
        # (a) best-effort: which files conflicted
        conflicts: list[str] = []
        try:
            conflicts = [
                line.strip()
                for line in _git(repo, "diff", "--name-only", "--diff-filter=U").splitlines()
                if line.strip()
            ]
        except WorkspaceError as ce:
            log.debug("listing conflicted files for story %s failed: %s", story_id, ce)
        # (b) best-effort: undo the half-merge (fails with "no merge to
        # abort" when git refused to start at all, e.g. dirty tree)
        try:
            _git(repo, "merge", "--abort")
        except WorkspaceError as ae:
            log.debug("git merge --abort for story %s failed: %s", story_id, ae)
        # (c) sanity: main must be clean again — warn only, operator dirt
        # that predates the merge is not ours to fail on
        try:
            residue = _git(repo, "status", "--porcelain").strip()
        except WorkspaceError:
            residue = ""
        if residue:
            log.warning(
                "main checkout not clean after aborting merge of story %s:\n%s",
                story_id,
                residue,
            )
        detail = str(e)
        if conflicts:
            detail += f"; conflicting files: {', '.join(conflicts)}"
        detail += " — resolve the conflict manually or discard the story"
        raise WorkspaceError(detail) from e
    return output.strip()


class SyncStatus(str):
    """`merged`, `up_to_date` or `conflict`; `default_sha` is the default-branch
    tip that was (or would have been) merged."""

    default_sha: str = ""


def promote_snapshot(
    project_root: str,
    target: str,
    *,
    delivery: str | None,
    repo_row: Repo | None = None,
) -> dict:
    """Read-only drift snapshot of the prototype branch against the default
    branch: `sha` (target head), `stat` (`diff --stat <default>...<t>`),
    `drift` (`log --oneline <base>..<default>`) and `both` (files changed on
    both sides since `base`, the merge base). A sync-main merge moves the
    merge base, so `base` covers "since branched" and "since last sync".
    Resolves both tips like `sync_main_into_target`; never writes."""
    root = _repo_root(project_root)
    ref = target_ref(target, delivery)
    if ref is None:
        raise WorkspaceError("no target branch")
    if delivery == ProjectDelivery.PUSH:
        _git_remote(repo_row, root, "fetch", "origin")
        default_ref = _remote_default_ref(root, "origin", repo_row)
        if not default_ref:
            raise WorkspaceError("origin's default branch is unresolved")
    else:
        default_ref = "HEAD"
    try:
        sha = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    except WorkspaceError:
        raise WorkspaceError(f"target branch {target} does not exist yet") from None
    default_sha = _git(root, "rev-parse", "--verify", f"{default_ref}^{{commit}}").strip()
    base = _git(root, "merge-base", default_sha, sha).strip()

    def names(tip: str) -> set[str]:
        return {
            line.strip()
            for line in _git(root, "diff", "--name-only", f"{base}..{tip}").splitlines()
            if line.strip()
        }

    return {
        "sha": sha,
        "default_sha": default_sha,
        "stat": _git(root, "diff", "--stat", f"{default_sha}...{sha}").strip(),
        "drift": _git(root, "log", "--oneline", f"{base}..{default_sha}").strip(),
        "both": sorted(names(default_sha) & names(sha)),
    }


def sync_main_into_target(
    project_root: str,
    target: str,
    *,
    delivery: str | None,
    repo_row: Repo | None = None,
) -> tuple[SyncStatus, str, list[str]]:
    """Merge the default-branch tip into the prototype branch, on demand.

    Returns (status, sha, conflicts): status `merged`, `up_to_date` or
    `conflict`; sha is the branch tip afterwards. A conflicting merge is
    aborted and leaves the branch unchanged. Never creates the branch and
    never writes the default branch. Push delivery resets the target
    worktree to origin/<t> (origin is authoritative), merges the remote
    default tip and pushes on a clean merge; a rejected push raises.

    Not locked: the target worktree is shared with `merge`, so a concurrent
    merge-delivery approve can race a sync (accepted for v1)."""
    if repo_row is not None and not repo_row.write_allowed:
        raise WorkspaceError(
            f"sync refused: repo {repo_row.name} is read-only (write_allowed=false)"
        )
    root = _repo_root(project_root)
    push_delivery = delivery == ProjectDelivery.PUSH
    ref = target_ref(target, delivery)
    assert ref is not None
    if push_delivery:
        _git_remote(repo_row, root, "fetch", "origin")
        default_ref = _remote_default_ref(root, "origin", repo_row)
        if not default_ref:
            raise WorkspaceError("origin's default branch is unresolved")
        default_name = default_ref[len("refs/remotes/") :]
    else:
        default_ref = "HEAD"
        try:
            default_name = _git(root, "symbolic-ref", "--short", "HEAD").strip() or "HEAD"
        except WorkspaceError:
            default_name = "HEAD"
    try:
        _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except WorkspaceError:
        raise WorkspaceError(f"target branch {target} does not exist yet") from None
    default_sha = _git(root, "rev-parse", "--verify", f"{default_ref}^{{commit}}").strip()

    def result(status: str, sha: str, conflicts: list[str]):
        out = SyncStatus(status)
        out.default_sha = default_sha
        return out, sha, conflicts

    if push_delivery:
        wt = root / WORKTREE_DIR / "_target" / target
        if not wt.exists():
            _exclude_worktrees_dir(root)
            wt.parent.mkdir(parents=True, exist_ok=True)
            _git(root, "worktree", "add", "--detach", str(wt), ref)
        _git(wt, "reset", "--hard", ref)
    else:
        wt = _target_worktree(root, target)
    try:
        _git(wt, "merge-base", "--is-ancestor", default_sha, "HEAD")
        return result("up_to_date", _git(wt, "rev-parse", "HEAD").strip(), [])
    except WorkspaceError:
        pass
    try:
        _git(wt, "merge", "--no-ff", default_sha, "-m", f"merge {default_name} into {target}")
    except WorkspaceError as e:
        conflicts: list[str] = []
        try:
            conflicts = [
                line.strip()
                for line in _git(wt, "diff", "--name-only", "--diff-filter=U").splitlines()
                if line.strip()
            ]
        except WorkspaceError as ce:
            log.debug("listing conflicted files syncing %s failed: %s", target, ce)
        try:
            _git(wt, "merge", "--abort")
        except WorkspaceError as ae:
            log.debug("git merge --abort syncing %s failed: %s", target, ae)
        if not conflicts:
            raise WorkspaceError(f"sync of {default_name} into {target} failed: {e}") from e
        return result("conflict", _git(wt, "rev-parse", "HEAD").strip(), conflicts)
    sha = _git(wt, "rev-parse", "HEAD").strip()
    if push_delivery:
        _git_remote(repo_row, wt, "push", "origin", f"HEAD:refs/heads/{target}")
        _git_remote(repo_row, root, "fetch", "origin", target)
    return result("merged", sha, [])


# git push stderr markers that mean "the transport died", not "git refused":
# DNS, TCP connect, reset and route failures are all worth another attempt,
# while a rejected refspec or a missing remote is a permanent error.
_PUSH_TRANSIENT_MARKERS: tuple[str, ...] = (
    "could not resolve host",
    "connection was reset",
    "failed to connect",
    "timed out",
    "route to host",
)
# same bounded policy as the PR client (app/pr.py) so both halves of the
# landing step spend the same window before a story is declared failed
PUSH_MAX_ATTEMPTS = max(1, int(os.environ.get("FUBALA_PUSH_MAX_ATTEMPTS", "3")))
PUSH_BACKOFF_BASE = max(0.0, float(os.environ.get("FUBALA_PUSH_BACKOFF_BASE", "1.0")))
PUSH_RETRY_WINDOW = max(0.0, float(os.environ.get("FUBALA_PUSH_RETRY_WINDOW", "30.0")))


def _is_transient_push_failure(stderr: str) -> bool:
    """True when git's own error text names a network-shaped failure."""
    lowered = stderr.lower()
    return any(marker in lowered for marker in _PUSH_TRANSIENT_MARKERS)


class PushedSha(str):
    """The sha `push` delivered, plus how it relates to the story branch.

    It IS the plain sha — equality, truthiness and JSON all keep working —
    but it carries what the approve path wants to note when the coder had
    left the worktree on some other branch: `adopted` (the story branch had
    to be moved onto the worktree HEAD first) and `head_branch` (the branch
    the worktree was actually on, "" when detached)."""

    adopted: bool = False
    head_branch: str = ""


def _with_retry(label: str, branch: str, op):
    """Run a remote git call inside the push retry window; transient failures
    retry, anything else (and an exhausted window) raises RemoteError."""
    last_error = ""
    deadline = time.monotonic() + PUSH_RETRY_WINDOW
    for attempt in range(1, PUSH_MAX_ATTEMPTS + 1):
        try:
            return op()
        except WorkspaceError as e:
            message = str(e)
            if not _is_transient_push_failure(message):
                raise RemoteError(message) from e
            last_error = message
            if attempt >= PUSH_MAX_ATTEMPTS:
                break
            # only an exhausted WINDOW stops the retrying: a zero backoff
            # base must retry at once, not give up after the first attempt
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = min(PUSH_BACKOFF_BASE * (2 ** (attempt - 1)), remaining)
            log.warning(
                "%s of %s failed transiently (attempt %d/%d): %s — retrying in %.1fs",
                label,
                branch,
                attempt,
                PUSH_MAX_ATTEMPTS,
                message,
                delay,
            )
            if delay > 0:
                time.sleep(delay)
    raise RemoteError(
        f"transient network error ({attempt}): git {label} {branch}: {last_error}"
    )


def push(
    project_root: str,
    story_id: str,
    remote: str = "origin",
    base_ref: str | None = None,
    repo: Repo | None = None,
    verify_tree: str | None = None,
    extra_env: dict[str, str] | None = None,
    expected_remote: str | None = None,
    check: Callable[[str], None] | None = None,
) -> str:
    """Push the story's work to the remote; returns the pushed sha.

    Delivery mode "push": the worktree's committed HEAD (work committed
    first, exactly as merge does) is pushed to `remote` as
    refs/heads/fubala/<id>. The pushed sha is INVARIANTLY the worktree HEAD
    at approve time — whatever branch the coder left checked out, its tip is
    what the reviewer saw (diff reads the worktree files) and what must
    land. When `fubala/<id>` does not already point at that commit the
    branch is adopted first: `git branch [-f] fubala/<id> <head>` from the
    project root, which is safe exactly because the ref is not checked out
    anywhere when it diverged; when the worktree still sits on
    `fubala/<id>` the tips match and nothing is ever forced. The returned
    PushedSha carries `adopted`/`head_branch` so the caller can note it.

    `base_ref` (the story's PINNED fork point, never current main) guards
    the empty push: a HEAD that is an ancestor of (or equal to) the base
    adds no story work, and pushing it would land nothing while reporting
    success — refuse loudly instead. A branch cut from NEWER main plus one
    commit is a valid push, not "empty", which is why the comparison is
    against the pin.

    The remote ref is only overwritten when it is absent, equals the pushed
    head, equals `expected_remote` (the sha Fubala last pushed) or is an
    ancestor of the head; any other tip holds commits Fubala did not write
    and raises ForeignCommitsError with the remote untouched.

    The main checkout's working tree is never touched — no merge, no reset
    — so this is safe to run while a human works in the root.

    Unlike merge, a missing/unregistered worktree is an error, not "already
    done": there is no idempotent local state to observe, and silently
    reporting success would hide a story whose branch never existed.

    Transport-marker failures (DNS, reset, connect, timeout, route) are
    retried with the same bounded policy as the PR client; on exhaustion the
    WorkspaceError message is prefixed `transient network error (N attempts)`
    so story.error says "transient" on both halves of the landing step.
    """
    if repo is not None and not repo.write_allowed:
        raise WorkspaceError(
            f"push refused: repo {repo.name} is read-only (write_allowed=false)"
        )
    repo_row = repo
    repo = _repo_root(project_root)
    branch = f"fubala/{story_id}"
    wt = worktree_path(project_root, story_id)
    if not wt.exists() or not _registered_worktree(wt):
        raise WorkspaceError(
            f"worktree for {story_id} does not exist — nothing to push"
        )
    # commit FIRST (same contract as merge): until the worktree's work is
    # committed, the branch tip is the fork point and would push nothing.
    before = _git(wt, "rev-parse", "HEAD").strip()
    commit(project_root, story_id, f"story {story_id}: executed changes")
    head = _git(wt, "rev-parse", "HEAD").strip()
    if verify_tree and head != before:
        if worktree_tree(wt) != verify_tree:
            raise WorkspaceError("tree changed after verify; re-run verify")
    if base_ref:
        try:
            _git(repo, "merge-base", "--is-ancestor", head, base_ref)
        except WorkspaceError:
            pass  # not an ancestor: there IS story work beyond the base
        else:
            raise NoOwnWorkError(
                f"push refused: {head} adds nothing beyond base {base_ref} — "
                "no story work to land"
            )
    # the caller's own-work check: after the commit, before the remote changes
    if check is not None:
        check(head)
    # adopt the worktree HEAD onto the story branch when it is not there
    # already (a coder that committed on another branch, or a branch that
    # lost its worktree). tip == head — the normal checkout — skips the
    # force entirely: a checked-out ref must never be forced.
    tip = branch_head(project_root, story_id)
    adopted = tip != head
    if adopted:
        _git(repo, *(["branch", "-f", branch, head] if tip else ["branch", branch, head]))
    on_branch = ""
    try:
        on_branch = _git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip()
    except WorkspaceError:
        pass
    # Force the remote ref to the local branch (a re-run story pushes a
    # rewritten branch), but only over a tip Fubala wrote: absent, the head,
    # the last pushed sha, or an ancestor of the head. Anything else is a
    # foreign commit and is never overwritten.
    def with_retry(label: str, op):
        return _with_retry(label, branch, op)

    # fail closed: a tip we could not read is never forced over
    ls = with_retry(
        "ls-remote",
        lambda: _git_remote(
            repo_row, repo, "ls-remote", remote, f"refs/heads/{branch}", extra_env=extra_env
        ),
    ).split()
    remote_tip = ls[0] if ls else ""
    if remote_tip and remote_tip not in (head, expected_remote):
        with_retry(
            "fetch",
            lambda: _git_remote(
                repo_row,
                repo,
                "fetch",
                remote,
                _fetch_refspec(branch, remote),
                extra_env=extra_env,
            ),
        )
        if not _is_ancestor(repo, remote_tip, head):
            raise ForeignCommitsError(
                f"remote {branch} tip {remote_tip} has commits not in local head {head}",
                remote_tip,
                head,
            )
    with_retry(
        "push",
        lambda: _git_remote(
            repo_row,
            repo,
            "push",
            "--force",
            remote,
            f"{branch}:refs/heads/{branch}",
            extra_env=extra_env,
        ),
    )
    result = PushedSha(head)
    result.adopted = adopted
    result.head_branch = "" if on_branch == "HEAD" else on_branch
    return result


def push_round(
    project_root: str,
    story_id: str,
    ref: str,
    head: str,
    known: Iterable[str] = (),
    repo: Repo | None = None,
    extra_env: dict[str, str] | None = None,
) -> None:
    """Push `head` to origin's `ref` inside the push retry window.

    A remote tip that is no ancestor of `head` is replaced only when Fubala
    pushed it (`known`), and only after it is saved under fubala-wip/. Any
    other tip raises ForeignCommitsError with the remote untouched."""
    root = _repo_root(project_root)

    def remote(label: str, *args: str) -> str:
        return _with_retry(
            label, ref, lambda: _git_remote(repo, root, *args, extra_env=extra_env)
        )

    listed = remote("ls-remote", "ls-remote", "origin", f"refs/heads/{ref}").split()
    tip = listed[0] if listed else ""
    if tip == head:
        return
    lease: tuple[str, ...] = ()
    if tip:
        remote("fetch", "fetch", "origin", _fetch_refspec(ref))
        if not _is_ancestor(root, tip, head):
            if tip not in known:
                raise ForeignCommitsError(
                    f"remote {ref} tip {tip} has commits not in local head {head}", tip, head
                )
            saved = f"refs/heads/fubala-wip/{story_id}-{tip[:12]}"
            remote("push", "push", "origin", f"{tip}:{saved}")
            lease = (f"--force-with-lease=refs/heads/{ref}:{tip}",)
    remote("push", "push", *lease, "origin", f"{head}:refs/heads/{ref}")


def discard(project_root: str, story_id: str) -> None:
    """Drop the worktree (wherever it lives) and branch; the story's changes
    evaporate."""
    repo = _repo_root(project_root)
    branch = f"fubala/{story_id}"
    # current in-repo location and the legacy parent-of-repo one, for stories
    # created before the move
    for wt in (
        repo / WORKTREE_DIR / story_id,
        repo.parent / WORKTREE_DIR / story_id,
    ):
        if wt.exists():
            try:
                _git(repo, "worktree", "remove", "--force", str(wt))
            except WorkspaceError:
                pass  # stale metadata; branch cleanup below still runs
    try:
        _git(repo, "branch", "-D", branch)
    except WorkspaceError:
        pass  # branch may not exist; discard is best-effort


def changes_exist(project_root: str, story_id: str, base_ref: str | None = None) -> bool:
    return bool(diff(project_root, story_id, base_ref).strip())


SNAPSHOT_REF_PREFIX = "refs/fubala-snapshot/"
_SNAPSHOT_IDENT = {
    "GIT_AUTHOR_NAME": "fubala",
    "GIT_AUTHOR_EMAIL": "fubala@localhost",
    "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
    "GIT_COMMITTER_NAME": "fubala",
    "GIT_COMMITTER_EMAIL": "fubala@localhost",
    "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
}


def snapshot_bundle(
    worktree: Path | str,
    story_id: str,
    since: str | None = None,
    extra_parent: str | None = None,
    target_ref: str | None = None,
    default_ref: str | None = None,
) -> tuple[bytes, str]:
    """Bundle the worktree's current state, uncommitted and untracked included.

    Returns ``(bundle_bytes, sha)``: `sha` is a snapshot commit (parent HEAD,
    tree = everything `git add -A` sees) reachable in the bundle as
    ``refs/fubala-snapshot/<story_id>``. With `since` (a sha the receiver
    already has) only ``since..`` is bundled; when that leaves nothing new the
    bytes are empty and the receiver just checks `sha` out again.

    Nothing is pushed and nothing the board relies on is touched: the commit is
    built through a COPY of the index (GIT_INDEX_FILE), the temporary ref is
    removed in `finally`, and HEAD, the real index and the files stay as they
    were. The fixed author/committer (and date) make equal trees give equal
    shas, which is what makes the "nothing new" case detectable.

    `extra_parent` (a pending MERGE_HEAD) becomes a second parent of the
    snapshot, so the receiver gets that side's commits in the bundle too.

    `target_ref` (refs/remotes/origin/<t>) rides along in a full bundle so the
    receiver can diff against the target. `default_ref` (see
    `pod_default_ref`) rides along the same way, so a story on a prototype
    branch can also merge the default branch.
    """
    wt = Path(worktree)
    ref = f"{SNAPSHOT_REF_PREFIX}{story_id}"
    scratch = _scratch_index_path(wt)
    bundle = scratch.with_name(scratch.name + ".bundle")
    env = {"GIT_INDEX_FILE": str(scratch), **_SNAPSHOT_IDENT}
    ref_made = False
    try:
        try:
            real = Path(_git(wt, "rev-parse", "--git-path", "index").strip())
            if not real.is_absolute():
                real = wt / real
            shutil.copyfile(real, scratch)
        except OSError:
            # no index yet (fresh checkout): the add below fills it
            _unlink_quietly(scratch)
        _git(wt, "add", "-A", env=env)
        tree = _git(wt, "write-tree", env=env).strip()
        parents = ["-p", "HEAD"] + (["-p", extra_parent] if extra_parent else [])
        sha = _git(
            wt, "commit-tree", tree, *parents, "-m", f"fubala snapshot {story_id}",
            env=env,
        ).strip()
        _git(wt, "update-ref", ref, sha)
        ref_made = True
        if since and since == sha:
            return b"", sha
        args = ["bundle", "create", str(bundle), ref]
        full = True
        if since:
            try:
                _git(wt, "cat-file", "-e", f"{since}^{{commit}}")
                args.append(f"^{since}")
                full = False
            except WorkspaceError:
                pass  # the base is gone locally: send a full bundle
        if full and target_ref:
            args.append(target_ref)
        if full and default_ref:
            args.append(default_ref)
        _git(wt, *args)
        return bundle.read_bytes(), sha
    except OSError as e:
        raise WorkspaceError(f"snapshot bundle failed: {e}") from e
    finally:
        if ref_made:
            try:
                _git(wt, "update-ref", "-d", ref)
            except WorkspaceError as e:
                log.debug("removing %s failed: %s", ref, e)
        _unlink_quietly(scratch)
        _unlink_quietly(bundle)


def _pod_target_tip(wt: Path, story_id: str) -> str:
    """The story's target as origin's tracking ref, "" without a target."""
    tip = _target_tip(wt, story_id)
    if tip == "HEAD":
        return ""
    if tip.startswith("refs/heads/"):
        return tracking(tip.removeprefix("refs/heads/"))
    return tip


def pod_target_ref(worktree: Path | str, story_id: str) -> str | None:
    """refs/remotes/origin/<t> of the story's target when it resolves in the
    worktree's repo, else None. The pod checkout has no remote, so this ref is
    shipped in the bundle."""
    wt = Path(worktree)
    tip = _pod_target_tip(wt, story_id)
    try:
        if tip.startswith("refs/remotes/origin/"):
            ref = tip
        else:
            ref = _git(wt, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD").strip()
        _git(wt, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except WorkspaceError:
        return None
    return ref or None


def pod_default_ref(worktree: Path | str, story_id: str) -> str | None:
    """refs/remotes/origin/<default> for a story whose target is another
    branch, when it resolves in the worktree's repo, else None. Shipped in the
    bundle next to the target ref. No network: pod sync must not depend on the
    remote."""
    wt = Path(worktree)
    tip = _pod_target_tip(wt, story_id)
    if not tip:
        return None
    try:
        ref = _git(wt, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD").strip()
        _git(wt, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except WorkspaceError:
        return None
    return ref if ref != tip else None


PULL_REF_PREFIX = "refs/fubala-pull/"


def unsaved_paths(worktree: Path | str) -> list[str]:
    """Uncommitted paths of a worktree that are no build artefacts."""
    out = _git(Path(worktree), "status", "--porcelain", "--untracked-files=all")
    paths = {
        _unescape_porcelain_path(line[3:].split(" -> ")[-1]) for line in out.splitlines()
    }
    return sorted(paths - set(artefact_matches(list(paths))))


def worktree_head(worktree: Path | str) -> str:
    return _git(Path(worktree), "rev-parse", "HEAD").strip()


def worktree_tree(worktree: Path | str) -> str:
    return _git(Path(worktree), "rev-parse", "HEAD^{tree}").strip()


def working_tree_hash(worktree: Path | str) -> str:
    """Tree id of the files as they are now, uncommitted and untracked
    included; HEAD, the real index and the files stay untouched."""
    wt = Path(worktree)
    scratch = _stage_scratch_index(wt)
    try:
        return _git(wt, "write-tree", env={"GIT_INDEX_FILE": str(scratch)}).strip()
    finally:
        _unlink_quietly(scratch)


def merge_in_progress(worktree: Path | str) -> bool:
    """True while a merge (MERGE_HEAD) is pending in the worktree."""
    return merge_head_sha(worktree) is not None


def merge_head_sha(worktree: Path | str) -> str | None:
    """The pending MERGE_HEAD sha of the worktree, None without a merge."""
    try:
        return _git(Path(worktree), "rev-parse", "-q", "--verify", "MERGE_HEAD").strip()
    except WorkspaceError:
        return None


SAVED_REF_PREFIX = "refs/fubala-saved/"


def _save_uncommitted(wt: Path, merge_head: str) -> str | None:
    """Commit the work tree to refs/fubala-saved/<story_id>/<sha12> when it
    holds more than the pending merge's own content; HEAD, the index and the
    files stay untouched. Returns the ref, or None when nothing was saved."""
    try:
        # exit 1: conflicts; the tree then holds the markers
        merged = _git(wt, "merge-tree", "--write-tree", "HEAD", merge_head, ok_codes=(1,))
        if working_tree_hash(wt) == merged.split()[0]:
            return None
    except (WorkspaceError, OSError, IndexError) as e:
        log.warning("comparing %s with its merge failed, saving it: %s", wt, e)
    try:
        tree = working_tree_hash(wt)
        sha = _git(
            wt,
            "commit-tree",
            tree,
            "-p",
            "HEAD",
            "-m",
            f"fubala: uncommitted work of {wt.name}",
            env=_SNAPSHOT_IDENT,
        ).strip()
        ref = f"{SAVED_REF_PREFIX}{wt.name}/{sha[:12]}"
        _git(wt, "update-ref", ref, sha)
    except (WorkspaceError, OSError) as e:
        raise WorkSaveFailed(f"uncommitted work could not be saved: {e}") from e
    return ref


def abort_merge(
    worktree: Path | str,
    *,
    on_fallback: Callable[[str, str], None] | None = None,
    on_saved: Callable[[str], None] | None = None,
) -> bool:
    """Clear a pending merge; True when it was cleared, False without one.

    `merge --abort` refuses a half merge whose paths are also dirty in the
    work tree ("Entry ... not uptodate"). Fall back to `reset --merge`, then
    to `reset --hard HEAD` + `clean -fd`, only inside a linked story worktree.
    `on_fallback(used, error)` is told which fallback ran.

    Uncommitted work is first saved to a ref (`on_saved(ref)`); when that
    fails, WorkSaveFailed is raised and nothing is reset."""
    wt = Path(worktree)
    merge_head = merge_head_sha(wt)
    if merge_head is None:
        return False
    saved = _save_uncommitted(wt, merge_head)
    if saved is not None and on_saved is not None:
        on_saved(saved)
    try:
        _git(wt, "merge", "--abort")
        return True
    except WorkspaceError as first:
        err = first
    try:
        _git(wt, "reset", "--merge")
        used = "reset --merge"
    except WorkspaceError:
        if wt.resolve().parent.name != WORKTREE_DIR or _git(
            wt, "rev-parse", "--git-dir"
        ).strip() == _git(wt, "rev-parse", "--git-common-dir").strip():
            raise err from None
        _git(wt, "reset", "-q", "--hard", "HEAD")
        _git(wt, "clean", "-fd")
        used = "reset --hard + clean"
    log.warning("abort_merge %s: merge --abort failed, used %s: %s", wt, used, str(err)[:200])
    if on_fallback is not None:
        on_fallback(used, str(err))
    if merge_in_progress(wt):
        raise WorkspaceError(f"merge still pending in {wt} after {used}")
    return True


def pull_bundle(
    worktree: Path | str, story_id: str, bundle: bytes, start: str, new: str
) -> None:
    """Fast-forward the worktree from `start` to `new` with a bundle of
    `start..new` (a worker pod's commits).

    The bundle is fetched into a temporary ref; local HEAD must still be
    `start` and `start` an ancestor of `new`. Then `reset --hard new`: plain
    `merge --ff-only` refuses while the same files are still dirty locally
    (the uncommitted work the pod just committed). The temporary ref is
    removed; no other ref changes."""
    wt = Path(worktree)
    ref = f"{PULL_REF_PREFIX}{story_id}"
    fd, name = tempfile.mkstemp(prefix="fubala-pull-", suffix=".bundle")
    path = Path(name)
    ref_made = False
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(bundle)
        _git(wt, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(path), f"+HEAD:{ref}")
        ref_made = True
        fetched = _git(wt, "rev-parse", ref).strip()
        if fetched != new:
            raise WorkspaceError(f"pulled bundle head {fetched[:12]} != {new[:12]}")
        head_now = worktree_head(wt)
        if head_now != start:
            raise WorkspaceError(
                f"local HEAD moved during the pod run ({head_now[:12]} != {start[:12]})"
            )
        _git(wt, "merge-base", "--is-ancestor", start, new)
        _git(wt, "reset", "-q", "--hard", new)
    except OSError as e:
        raise WorkspaceError(f"pull bundle failed: {e}") from e
    finally:
        if ref_made:
            try:
                _git(wt, "update-ref", "-d", ref)
            except WorkspaceError as e:
                log.debug("removing %s failed: %s", ref, e)
        _unlink_quietly(path)
