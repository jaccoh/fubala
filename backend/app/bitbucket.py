"""Bitbucket Cloud forge (REST 2.0): push, open, find and read pull requests,
build statuses, the changed-file list (`pull_files`, fail closed), merge
(including the async 202 merge task), `branch_merged`, `delete_branch`,
decline (`close_pull`), comments, the open-pull listing and `pull_diff`.
update_branch and the workflow-run calls are unsupported for good (Bitbucket
Cloud has no such API).

Token-file contents: `user:api_token` (an Atlassian API token) is Basic for
REST and push; anything else is an access token, Bearer for REST and Basic
`x-token-auth:<token>` for push. The token only ever lives in memory and in
the Authorization header of a request or a git env var: never in argv, a URL,
a log line or an error."""

from __future__ import annotations

import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import forge_http, pr
from .forge import ForgeUnsupported, SubjectMatcher

MAX_PAGES = 10
MERGE_TASK_POLLS = 10
MERGE_TASK_INTERVAL = 1.0
DEFAULT_WEB_BASE = "https://bitbucket.org"
API_HOST = "api.bitbucket.org"


def _basic(user_token: str) -> str:
    return "Basic " + base64.b64encode(user_token.encode()).decode("ascii")


def _rest_auth(token: str) -> str:
    token = token.strip()
    return _basic(token) if ":" in token else f"Bearer {token}"


def _push_auth(token: str) -> str:
    token = token.strip()
    return _basic(token if ":" in token else f"x-token-auth:{token}")


def _repo_url(base_url: str, repo: str) -> str:
    ws, _, slug = str(repo).partition("/")
    return (
        f"{base_url.rstrip('/')}/2.0/repositories/"
        f"{urllib.parse.quote(ws, safe='')}/{urllib.parse.quote(slug, safe='')}"
    )


def _is_conflict(code: int, detail: str) -> bool:
    return code == 409


def _call(url: str, token: str, method: str, payload: bytes | None, timeout: float | None) -> Any:
    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": _rest_auth(token),
        },
        method=method,
    )
    return forge_http.send(request, method, url, timeout, "Bitbucket", _is_conflict)[0]


def _same_origin(url: str, api_base: str) -> bool:
    def origin(u: str) -> tuple[str, str, int | None] | None:
        try:
            parts = urllib.parse.urlsplit(u)
            scheme = parts.scheme.lower()
            port = parts.port or {"http": 80, "https": 443}.get(scheme)
        except ValueError:
            return None
        return (scheme, (parts.hostname or "").lower(), port) if parts.hostname else None

    mine = origin(str(url))
    return mine is not None and mine == origin(str(api_base))


def _get_paged(url: str, token: str, api_base: str, timeout: float | None) -> list:
    """The `values` of a paged GET, following `next` only on the API origin."""
    out: list = []
    nxt: str | None = url
    for _ in range(MAX_PAGES):
        parsed = _call(nxt, token, "GET", None, timeout)
        values = parsed.get("values") if isinstance(parsed, dict) else None
        if not isinstance(values, list):
            return out
        out.extend(values)
        nxt = parsed.get("next")
        if not nxt or not _same_origin(str(nxt), api_base):
            break
    return out


_STATE_MAP = {
    "SUCCESSFUL": "success",
    "INPROGRESS": "pending",
    "FAILED": "failure",
    # a stopped build never proves green
    "STOPPED": "failure",
}


def _latest_entries(entries: list[dict]) -> list[dict]:
    best: dict[str, dict] = {}
    for entry in entries:
        context = str(entry.get("context") or "default")
        if context not in best or str(entry.get("updated_at") or "") > str(
            best[context].get("updated_at") or ""
        ):
            best[context] = entry
    return list(best.values())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _get_no_redirect(url: str, token: str, timeout: float | None) -> tuple[int, str | None, Any]:
    """GET that never follows a redirect: (status, Location, parsed body) for
    2xx and 3xx answers; anything else raises."""
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "Authorization": _rest_auth(token)},
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=pr._timeout(timeout)) as response:
            status = response.status
            location = response.headers.get("Location")
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            return e.code, e.headers.get("Location") if e.headers else None, None
        forge_http.raise_http_error(e, "GET", url, "Bitbucket", _is_conflict)
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", None) or e
        raise pr.TransientPullRequestError(f"cannot reach {url}: {reason}") from None
    try:
        return status, location, json.loads(raw)
    except ValueError:
        return status, location, None


def _get_text_no_redirect(
    url: str, token: str, timeout: float | None, max_bytes: int
) -> tuple[int, str | None, str]:
    """GET that never follows a redirect: (status, Location, at most
    `max_bytes` of the body as text) for 2xx and 3xx answers; anything else
    raises."""
    request = urllib.request.Request(
        url, headers={"Authorization": _rest_auth(token)}, method="GET"
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=pr._timeout(timeout)) as response:
            status = response.status
            location = response.headers.get("Location")
            raw = response.read(max(int(max_bytes), 0))
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            return e.code, e.headers.get("Location") if e.headers else None, ""
        forge_http.raise_http_error(e, "GET", url, "Bitbucket", _is_conflict)
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", None) or e
        raise pr.TransientPullRequestError(f"cannot reach {url}: {reason}") from None
    return status, location, raw.decode("utf-8", "replace")


def _post(
    url: str, token: str, payload: dict, timeout: float | None
) -> tuple[int, str | None, Any]:
    """POST JSON without following a redirect: (status, Location, parsed body)
    for 2xx answers; anything else raises."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": _rest_auth(token),
        },
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=pr._timeout(timeout)) as response:
            status = response.status
            location = response.headers.get("Location")
            raw = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        forge_http.raise_http_error(e, "POST", url, "Bitbucket", _is_conflict)
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", None) or e
        raise pr.TransientPullRequestError(f"cannot reach {url}: {reason}") from None
    try:
        return status, location, json.loads(raw)
    except ValueError:
        return status, location, None


def _html_url(entry: dict) -> str | None:
    href = (((entry.get("links") or {}).get("html")) or {}).get("href")
    return str(href) if href else None


def _pull_info(entry: dict, head_sha: str | None) -> dict:
    state = entry.get("state")
    return {
        "merged": state == "MERGED",
        "mergeable": None,  # Bitbucket has no mergeable flag
        "state": "open" if state == "OPEN" else "closed",
        "head_sha": head_sha,
        "merge_commit_sha": (entry.get("merge_commit") or {}).get("hash"),
        "base_ref": ((entry.get("destination") or {}).get("branch") or {}).get("name"),
        "merge_base": None,
    }


class BitbucketForge:
    supports_train = False
    supports_land_job_off = False

    def create_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        base_branch: str,
        title: str,
        body: str = "",
        timeout: float | None = None,
    ) -> tuple[str | None, int]:
        url = f"{_repo_url(base_url, repo)}/pullrequests"
        payload = json.dumps(
            {
                "title": title,
                "description": body,
                "source": {"branch": {"name": head}},
                "destination": {"branch": {"name": base_branch}},
            }
        ).encode("utf-8")

        def _attempt() -> tuple[str | None, int]:
            parsed = _call(url, token, "POST", payload, timeout)
            pr_id = parsed.get("id") if isinstance(parsed, dict) else None
            if pr_id is None:
                raise pr.PullRequestError("Bitbucket response had no pull request id")
            return _html_url(parsed), int(pr_id)

        return pr._with_retries(_attempt, f"PR create for {repo}")

    def find_open_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        timeout: float | None = None,
    ) -> tuple[str, int] | None:
        base = _repo_url(base_url, repo)
        origin = base_url.rstrip("/")
        query = urllib.parse.urlencode(
            {"state": "OPEN", "q": 'source.branch.name="' + head.replace('"', '\\"') + '"'}
        )
        url: str | None = f"{base}/pullrequests?{query}"
        for _ in range(MAX_PAGES):
            parsed = _call(url, token, "GET", None, timeout)
            values = parsed.get("values") if isinstance(parsed, dict) else None
            if not isinstance(values, list):
                raise pr.PullRequestError(f"Bitbucket returned no pull request list for {url}")
            for entry in values:
                if not isinstance(entry, dict) or entry.get("id") is None:
                    continue
                source = ((entry.get("source") or {}).get("branch") or {}).get("name")
                if source == head:
                    pr_id = int(entry["id"])
                    return _html_url(entry) or f"{base}/pullrequests/{pr_id}", pr_id
            url = parsed.get("next")
            # never send the token to a host other than the configured API origin
            if not url or not str(url).startswith(origin + "/"):
                return None
        return None

    def get_pull(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> dict:
        base = _repo_url(base_url, repo)
        url = f"{base}/pullrequests/{int(index)}"
        parsed = _call(url, token, "GET", None, timeout)
        if not isinstance(parsed, dict):
            raise pr.PullRequestError(f"Bitbucket returned no pull request object for {url}")
        head_sha = ((parsed.get("source") or {}).get("commit") or {}).get("hash")
        if head_sha and len(str(head_sha)) < 40:
            # the poller compares head_sha to pushed_sha, so it needs the full hash
            commit_url = f"{base}/commit/{urllib.parse.quote(str(head_sha), safe='')}"
            commit = _call(commit_url, token, "GET", None, timeout)
            full = commit.get("hash") if isinstance(commit, dict) else None
            if not full:
                raise pr.PullRequestError(f"Bitbucket returned no commit hash for {commit_url}")
            head_sha = full
        return _pull_info(parsed, head_sha)

    def public_pr_url(
        self,
        html_url: str | None,
        *,
        api_base: str,
        web_base: str | None,
        repo: str,
        index: int,
    ) -> str:
        if html_url:
            return html_url
        return f"{(web_base or DEFAULT_WEB_BASE).rstrip('/')}/{repo}/pull-requests/{int(index)}"

    def push_env(self, api_base: str, token: str) -> dict[str, str]:
        origin = api_base.rstrip("/")
        if urllib.parse.urlsplit(origin).hostname == API_HOST:
            origin = DEFAULT_WEB_BASE
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{origin}.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: {_push_auth(token)}",
        }

    def ci_paths(self) -> tuple[str, ...]:
        return ("bitbucket-pipelines.yml",)

    def merge_subject_patterns(self) -> tuple[SubjectMatcher, re.Pattern[str]]:
        # the default merge subject carries no title; Bitbucket has no merge train
        return (
            re.compile(r"^Merged in fubala/(?P<ref>\S+) \(pull request #(?P<pr>\d+)\)"),
            re.compile(r"(?!)"),
        )

    def pull_files(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> list[str]:
        """Changed paths (new and old) from the diffstat. Fails closed: any
        redirect, page or body problem raises, never `[]` or a partial list."""
        url: str | None = f"{_repo_url(base_url, repo)}/pullrequests/{int(index)}/diffstat"
        paths: list[str] = []
        for _ in range(MAX_PAGES):
            hops = 0
            while True:
                status, location, parsed = _get_no_redirect(str(url), token, timeout)
                if not 300 <= status < 400:
                    break
                if hops >= 2:
                    raise pr.PullRequestError(f"Bitbucket diffstat redirected too often for {url}")
                target = urllib.parse.urljoin(str(url), location) if location else None
                if not target or not _same_origin(target, base_url):
                    raise pr.PullRequestError(
                        f"Bitbucket diffstat redirect for {url} has no same-origin Location"
                    )
                hops += 1
                url = target
            if not 200 <= status < 300:
                raise pr.PullRequestError(f"Bitbucket returned {status} for {url}")
            values = parsed.get("values") if isinstance(parsed, dict) else None
            if not isinstance(values, list):
                raise pr.PullRequestError(f"Bitbucket returned no diffstat list for {url}")
            for entry in values:
                found = False
                new_path = old_path = None
                if isinstance(entry, dict):
                    new_path = (entry.get("new") or {}).get("path")
                    old_path = (entry.get("old") or {}).get("path")
                for path in (new_path, old_path):
                    if path:
                        found = True
                        if path not in paths:
                            paths.append(str(path))
                if not found:
                    raise pr.PullRequestError(f"Bitbucket diffstat entry has no path for {url}")
            url = parsed.get("next")
            if not url:
                return paths
            if not _same_origin(str(url), base_url):
                raise pr.PullRequestError("Bitbucket diffstat next page is on a foreign origin")
        raise pr.PullRequestError(f"Bitbucket diffstat has more than {MAX_PAGES} pages")

    def branch_head(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> str | None:
        quoted = urllib.parse.quote(str(branch), safe="/")
        url = f"{_repo_url(base_url, repo)}/refs/branches/{quoted}"
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError:
            return None
        target = parsed.get("target") if isinstance(parsed, dict) else None
        sha = target.get("hash") if isinstance(target, dict) else None
        return str(sha) if sha else None

    def all_statuses(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> list:
        url = f"{_repo_url(base_url, repo)}/commit/{urllib.parse.quote(str(sha), safe='')}/statuses"
        out = []
        for entry in _get_paged(url, token, base_url, timeout):
            if not isinstance(entry, dict):
                continue
            mapped = _STATE_MAP.get(str(entry.get("state")))
            if mapped is None:
                continue
            out.append(
                {
                    "context": entry.get("key"),
                    "status": mapped,
                    "description": entry.get("description"),
                    "name": entry.get("name"),
                    "created_at": entry.get("created_on"),
                    "updated_at": entry.get("updated_on"),
                    "id": None,
                }
            )
        return out

    def combined_status(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> str | None:
        latest = _latest_entries(self.all_statuses(base_url, repo, token, sha, timeout))
        states = {e["status"] for e in latest}
        if not states:
            return None
        if "failure" in states:
            return "failure"
        return "pending" if "pending" in states else "success"

    def status_description(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> str | None:
        for entry in _latest_entries(self.all_statuses(base_url, repo, token, sha, timeout)):
            if entry["status"] == "failure":
                text = entry.get("description") or entry.get("name") or entry.get("context")
                return str(text) if text else None
        return None

    def compare_merge_base(
        self, base_url: str, repo: str, token: str, base: str, head: str,
        timeout: float | None = None,
    ) -> str | None:
        quote = urllib.parse.quote
        spec = f"{quote(str(base), safe='/')}..{quote(str(head), safe='/')}"
        url = f"{_repo_url(base_url, repo)}/merge-base/{spec}"
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError:
            return None
        sha = parsed.get("hash") if isinstance(parsed, dict) else None
        return str(sha) if sha else None

    def list_open_pulls(
        self, base_url: str, repo: str, token: str, timeout: float | None = None
    ) -> list[dict]:
        url = f"{_repo_url(base_url, repo)}/pullrequests?state=OPEN&pagelen=50"
        pulls: list[dict] = []
        for entry in _get_paged(url, token, base_url, timeout):
            if not isinstance(entry, dict) or entry.get("id") is None:
                continue
            source = entry.get("source") or {}
            pulls.append(
                {
                    "number": entry["id"],
                    "title": entry.get("title"),
                    "head_ref": (source.get("branch") or {}).get("name"),
                    "head_sha": (source.get("commit") or {}).get("hash"),
                    "created_at": entry.get("created_on"),
                }
            )
        return pulls

    def pull_diff(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        max_bytes: int,
        timeout: float | None = None,
    ) -> str:
        url = f"{_repo_url(base_url, repo)}/pullrequests/{int(index)}/diff"
        hops = 0
        while True:
            status, location, text = _get_text_no_redirect(url, token, timeout, max_bytes)
            if not 300 <= status < 400:
                break
            if hops >= 2:
                raise pr.PullRequestError(f"Bitbucket diff redirected too often for {url}")
            target = urllib.parse.urljoin(url, location) if location else None
            if not target or not _same_origin(target, base_url):
                raise pr.PullRequestError(
                    f"Bitbucket diff redirect for {url} has no same-origin Location"
                )
            hops += 1
            url = target
        if not 200 <= status < 300:
            raise pr.PullRequestError(f"Bitbucket returned {status} for {url}")
        return text

    def required_contexts(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("bitbucket: required_contexts not implemented")

    def failed_job_logs_with_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("bitbucket: failed_job_logs_with_run not implemented")

    def failed_job_logs(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("bitbucket: failed_job_logs not implemented")

    def create_pull_comment(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        body: str,
        timeout: float | None = None,
    ) -> None:
        url = f"{_repo_url(base_url, repo)}/pullrequests/{int(index)}/comments"
        payload = json.dumps({"content": {"raw": body}}).encode("utf-8")
        pr._with_retries(
            lambda: _call(url, token, "POST", payload, timeout), f"PR comment for {repo}#{index}"
        )

    def close_pull(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> None:
        """Decline the pull request. No GET first; an already-merged PR is a
        non-2xx answer and surfaces as PullRequestError, as on Gitea."""
        url = f"{_repo_url(base_url, repo)}/pullrequests/{int(index)}/decline"
        pr._with_retries(
            lambda: _call(url, token, "POST", b"{}", timeout), f"PR close for {repo}#{index}"
        )

    def expired_build_policies(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("bitbucket: expired_build_policies not implemented")

    def requeue_policy_evaluation(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("bitbucket: requeue_policy_evaluation not implemented")

    def workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("bitbucket: workflow_run not implemented")

    def update_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported(
            "bitbucket: update_branch not supported (Bitbucket Cloud has no update-branch API)"
        )

    def find_latest_workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported(
            "bitbucket: find_latest_workflow_run not supported "
            "(Bitbucket Cloud has no workflow-run API)"
        )

    def rerun_workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported(
            "bitbucket: rerun_workflow_run not supported (Bitbucket Cloud has no workflow-run API)"
        )

    def branch_merged(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        base: str,
        *,
        pr_index: int | None = None,
        timeout: float | None = None,
    ) -> tuple[bool, str | None]:
        """Is `head` contained in `base`? -> (contained, merge_sha|None).

        Contained when the merge base of base..head is `head` itself. A lookup
        error propagates: an unprovable answer is never False."""
        quote = urllib.parse.quote
        spec = f"{quote(str(base), safe='/')}..{quote(str(head), safe='/')}"
        url = f"{_repo_url(base_url, repo)}/merge-base/{spec}"
        parsed = _call(url, token, "GET", None, timeout)
        found = parsed.get("hash") if isinstance(parsed, dict) else None
        if not found or str(found) != str(head):
            return False, None
        merge_sha: str | None = None
        if pr_index is not None:
            try:
                info = self.get_pull(base_url, repo, token, int(pr_index), timeout)
            except pr.PullRequestError:
                info = {}
            sha = info.get("merge_commit_sha")
            merge_sha = str(sha) if sha else None
        return True, merge_sha

    def merge_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        head_sha: str,
        timeout: float | None = None,
        *,
        force: bool = False,
    ) -> None:
        """Merge a pull request with a merge commit.

        Bitbucket has no head guard on merge, so the head is checked first
        (a moved head raises PullRequestError and sends no POST; the gap to
        the POST stays open). `force` is ignored. A 202 answer is a merge
        task that is polled, never read as a conflict. Single shot POST."""
        base = _repo_url(base_url, repo)
        entry = _call(f"{base}/pullrequests/{int(index)}", token, "GET", None, timeout)
        if not isinstance(entry, dict):
            raise pr.PullRequestError(
                f"Bitbucket returned no pull request object for #{int(index)}"
            )
        if entry.get("state") == "MERGED":
            return
        source = (((entry.get("source") or {}).get("branch") or {}).get("name")) or ""
        if not source:
            raise pr.PullRequestError(f"pull request #{int(index)} has no source branch name")
        found = ((entry.get("source") or {}).get("commit") or {}).get("hash")
        if found and len(str(found)) < 40:
            commit = _call(
                f"{base}/commit/{urllib.parse.quote(str(found), safe='')}",
                token, "GET", None, timeout,
            )
            found = commit.get("hash") if isinstance(commit, dict) else None
        if found != head_sha:
            raise pr.PullRequestError(
                f"pull request #{int(index)} head moved: expected {head_sha}, found {found}"
            )
        payload = {
            "type": "pullrequest",
            "merge_strategy": "merge_commit",
            "close_source_branch": False,
            "message": f"Merged in {source} (pull request #{int(index)})\n\nHead: {head_sha}",
        }
        try:
            status, location, _ = _post(
                f"{base}/pullrequests/{int(index)}/merge", token, payload, timeout
            )
        except pr.PullRequestError as e:
            code = getattr(e, "http_status", None)
            text = f"{e} {getattr(e, 'body', '')}".lower()
            if code is not None and 400 <= code < 500:
                if "already merged" in text:
                    return
                if "conflict" in text and not isinstance(e, pr.PullRequestConflictError):
                    raise pr._with_http(
                        pr.PullRequestConflictError(str(e)), code, getattr(e, "body", "")
                    ) from None
            raise
        if status != 202:
            return
        if location and _same_origin(location, base_url):
            for _ in range(MERGE_TASK_POLLS):
                task = _call(location, token, "GET", None, timeout)
                state = str(task.get("task_status") if isinstance(task, dict) else "").upper()
                if state == "SUCCESS":
                    return
                if state not in ("PENDING", "ACCEPTED", "RUNNING", ""):
                    detail = " ".join(json.dumps(task).split())[: pr._BODY_CAP]
                    raise pr.PullRequestError(f"Bitbucket merge task failed: {detail}")
                time.sleep(MERGE_TASK_INTERVAL)
        if self.get_pull(base_url, repo, token, index, timeout).get("merged"):
            return
        raise pr.TransientPullRequestError("merge task still pending")

    def delete_branch(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> None:
        """Delete a branch on the remote. A 404 (already gone) is success."""
        quoted = urllib.parse.quote(str(branch), safe="")
        url = f"{_repo_url(base_url, repo)}/refs/branches/{quoted}"
        try:
            _call(url, token, "DELETE", None, timeout)
        except pr.PullRequestError as e:
            if getattr(e, "http_status", None) == 404:
                return
            raise
