"""Forge-neutral pull request errors and token reading (stdlib only)."""


class PullRequestError(Exception):
    """User-presentable PR failure (message goes to story.error — must never
    contain the token). `http_status` and `body` (capped at _BODY_CAP) are
    set when the failure is an HTTP answer from the forge."""

    http_status: int | None = None
    body: str | None = None


class ProtectedFilesError(PullRequestError):
    """The forge refused the merge because it touches protected files (or the
    token's account may not merge; Gitea answers 405): a force_merge by an
    allowed account is the way through."""


class PullRequestConflictError(PullRequestError):
    """The forge answered 409 Conflict (e.g. Gitea) — for create_pull this
    means a pull request for this head already exists. Callers catch this subclass to
    adopt the existing PR instead of failing the story."""


class TransientPullRequestError(PullRequestError):
    """A transport-shaped failure worth retrying: URLError, OSError, HTTP 5xx
    or 429. Raising the plain parent class means "permanent" — a 4xx
    (auth rejected, bad payload, 404…) is never retried."""


class PullRequestUpToDateError(PullRequestError):
    """The branch-update POST hit a forge's "branch is already up to date"
    answer (Gitea misuses a 500 with "HeadBranch of PR <index> is up to
    date"): the PR branch already contains everything in its base, so there
    is nothing to merge. Deliberately NOT a
    TransientPullRequestError — retrying cannot change this answer, so
    _with_retries propagates it on the first attempt and the caller (the
    retry-land recovery) re-runs CI on the unchanged head instead."""


def read_token(token_file: str) -> str:
    """Read the API token from its file, without ever echoing it back."""
    try:
        with open(token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError as e:
        raise PullRequestError(
            f"cannot read token file {token_file}: {e.strerror or e}"
        ) from e
    if not token:
        raise PullRequestError(f"token file {token_file} is empty")
    return token
