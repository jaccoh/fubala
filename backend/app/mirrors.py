"""Bare mirror per repo, with story pins and per-process credentials."""

import contextlib
import logging
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

from .guardrails import redact_secrets
from .models import Repo, RepoCredKind, RepoStatus
from .workspaces import WorkspaceError, scrub_child_env

log = logging.getLogger(__name__)

_PIN_PREFIX = "refs/fubala/pins/"
_ASKPASS = """#!/bin/sh
case "$1" in
  Username*) printf '%s\\n' 'fubala' ;;
  *) printf '%s\\n' {token} ;;
esac
"""


def mirror_path(repo: Repo) -> Path:
    from .runner import config_data_dir  # lazy: runner imports this module

    return config_data_dir() / "mirrors" / f"{repo.id}.git"


def _write_private(path: Path, text: str, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


@contextlib.contextmanager
def credential_env(repo: Repo) -> Iterator[tuple[dict[str, str], list[str]]]:
    """Per-call credential env overlay and the secrets to redact.

    Empty for RepoCredKind.NONE; WorkspaceError when the creds cannot be read.
    The 0700 tmp dir holding the askpass script or ssh key goes on exit."""
    from . import secretbox

    overlay: dict[str, str] = {}
    secrets: list[str] = []
    tmp: str | None = None
    try:
        if repo.cred_kind in (RepoCredKind.TOKEN, RepoCredKind.SSH):
            try:
                if repo.cred_kind == RepoCredKind.TOKEN:
                    token = secretbox.decrypt(repo.cred_blob or "")
                    secrets.append(token)
                else:
                    ssh = secretbox.open_ssh(repo.cred_blob or "")
                    key = str(ssh.get("private_key", ""))
                    if key and not key.endswith("\n"):
                        key += "\n"
                    secrets.append(key.strip())
                    known_hosts = str(ssh.get("known_hosts", ""))
            except Exception:
                raise WorkspaceError(f"credentials of repo {repo.name} cannot be read") from None
            tmp = tempfile.mkdtemp(prefix="fubala-git-")
            os.chmod(tmp, 0o700)
            if repo.cred_kind == RepoCredKind.TOKEN:
                script = Path(tmp) / "askpass.sh"
                _write_private(script, _ASKPASS.format(token=shlex.quote(token)), 0o700)
                overlay["GIT_ASKPASS"] = str(script)
            else:
                key_file = Path(tmp) / "id_key"
                kh_file = Path(tmp) / "known_hosts"
                _write_private(key_file, key, 0o600)
                _write_private(kh_file, known_hosts, 0o600)
                overlay["GIT_SSH_COMMAND"] = (
                    f"ssh -i {shlex.quote(str(key_file))} -o IdentitiesOnly=yes"
                    f" -o UserKnownHostsFile={shlex.quote(str(kh_file))}"
                    " -o StrictHostKeyChecking=yes"
                )
        yield overlay, secrets
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _on_gitea_host(clone_url: str) -> bool:
    url = clone_url.lower()
    public = os.environ.get("GIT_PUBLIC_HOST", "").strip().lower()
    internal = os.environ.get("GIT_INTERNAL_URL", "").strip().lower().rstrip("/")
    if public and url.startswith(f"https://{public}/"):
        return True
    return bool(internal) and url.startswith(f"{internal}/")


def _git_argv(repo: Repo, args: list[str]) -> list[str]:
    """Keep the entrypoint's URL-scoped Gitea helper only for credential-less Gitea repos."""
    if repo.cred_kind == RepoCredKind.NONE and _on_gitea_host(repo.clone_url):
        return ["git", *args]
    return ["git", "-c", "credential.helper=", *args]


def _git(repo: Repo, args: list[str], *, auth: bool = False, cwd: Path | None = None) -> str:
    env = dict(scrub_child_env(dict(os.environ), git=True) or {})
    env["GIT_TERMINAL_PROMPT"] = "0"
    with credential_env(repo) if auth else contextlib.nullcontext(({}, [])) as (overlay, secrets):
        env.update(overlay)
        proc = subprocess.run(
            _git_argv(repo, args),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            text = (proc.stderr or proc.stdout or "").strip()
            for secret in secrets:
                if secret:
                    text = text.replace(secret, "[REDACTED]")
            text = redact_secrets(text)
            log.warning("git %s failed for repo %s: %s", args[0], repo.name, text)
            raise WorkspaceError(f"git {args[0]} failed for repo {repo.name}: {text}")
        return proc.stdout


def ensure(repo: Repo) -> Path:
    path = mirror_path(repo)
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".{repo.id}-", dir=path.parent))
    try:
        _git(repo, ["clone", "--bare", repo.clone_url, str(tmp / "m.git")], auth=True)
        (tmp / "m.git").rename(path)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return path


def _has_ref(repo: Repo, path: Path, ref: str) -> bool:
    try:
        _git(repo, ["rev-parse", "--verify", "--quiet", ref], cwd=path)
    except WorkspaceError:
        return False
    return True


def fetch(repo: Repo) -> Path:
    path = ensure(repo)
    _git(
        repo,
        [
            "fetch",
            "--prune",
            repo.clone_url,
            "+refs/heads/*:refs/heads/*",
            "+refs/tags/*:refs/tags/*",
        ],
        auth=True,
        cwd=path,
    )
    if not _has_ref(repo, path, f"refs/heads/{repo.default_branch}"):
        repo.status = RepoStatus.DEFAULT_BRANCH_MISSING
    elif repo.status == RepoStatus.DEFAULT_BRANCH_MISSING:
        repo.status = RepoStatus.ACTIVE
    return path


def _pin_ref(repo: Repo, path: Path, story_id: str) -> str:
    ref = f"{_PIN_PREFIX}{story_id}"
    try:
        _git(repo, ["check-ref-format", ref], cwd=path)
    except WorkspaceError:
        raise WorkspaceError(f"invalid story id for a pin: {story_id!r}") from None
    return ref


def pin(repo: Repo, story_id: str, ref: str | None = None) -> str:
    path = ensure(repo)
    pin_ref = _pin_ref(repo, path, story_id)
    if ref is None:
        try:
            sha = _git(
                repo,
                ["rev-parse", "--verify", f"refs/heads/{repo.default_branch}^{{commit}}"],
                cwd=path,
            )
        except WorkspaceError:
            raise WorkspaceError(
                f"repo {repo.name}: branch {repo.default_branch} not found in the mirror"
                f" ({RepoStatus.DEFAULT_BRANCH_MISSING})"
            ) from None
    else:
        sha = _git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=path)
    sha = sha.strip()
    _git(repo, ["update-ref", pin_ref, sha], cwd=path)
    return sha


def unpin(repo: Repo, story_id: str) -> None:
    path = ensure(repo)
    pin_ref = _pin_ref(repo, path, story_id)
    if _has_ref(repo, path, pin_ref):
        _git(repo, ["update-ref", "-d", pin_ref], cwd=path)


def checkout_root(repo: Repo, root: str | Path, *, detect_branch: bool = False) -> str | None:
    """Clone the repo's default branch from its mirror into a missing `root`.

    The checkout is built in a `.fubala-clone-*` temp dir next to `root` and
    renamed into place, so `root` never exists half-filled. Returns the HEAD
    SHA, or None when `root` appeared meanwhile (left untouched).
    `detect_branch`: take default_branch from the mirror's HEAD (new repos)."""
    root = Path(root)
    path = fetch(repo)
    if detect_branch:
        try:
            head = _git(repo, ["symbolic-ref", "HEAD"], cwd=path).strip()
            repo.default_branch = head.removeprefix("refs/heads/") or "main"
        except WorkspaceError:
            repo.default_branch = "main"
        if _has_ref(repo, path, f"refs/heads/{repo.default_branch}"):
            repo.status = RepoStatus.ACTIVE
    branch = repo.default_branch
    root.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".fubala-clone-{root.name}-", dir=root.parent))
    try:
        work = tmp / "checkout"
        _git(repo, ["clone", "-q", "--branch", branch, str(path), str(work)])
        _git(repo, ["remote", "set-url", "origin", repo.clone_url], cwd=work)
        _git(
            repo,
            ["symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{branch}"],
            cwd=work,
        )
        sha = _git(repo, ["rev-parse", "HEAD"], cwd=work).strip()
        if root.exists():
            return None
        try:
            work.rename(root)
        except OSError as e:
            if root.exists():
                return None
            raise WorkspaceError(f"cannot move the checkout to {root}: {e}") from None
        return sha
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
