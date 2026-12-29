"""GitHub forge (REST v3, github.com and GitHub Enterprise): push auth,
opening, finding, reading and listing pull requests, their files, diffs,
statuses and required contexts, commenting, closing, merging (`merge_pull`),
branch update, merged check and delete, and finding and rerunning workflow
runs. `failed_job_logs_with_run`, `expired_build_policies` and
`requeue_policy_evaluation` still raise ForgeUnsupported and send no request.

The token only ever lives in memory and in the Authorization header of a
request or a git env var: never in argv, a URL, a log line or an error."""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from . import forge_http, pr
from .forge import ForgeUnsupported, SubjectMatcher

API_VERSION = "2022-11-28"
PUBLIC_API_HOST = "api.github.com"
PUBLIC_WEB_ORIGIN = "https://github.com"
ALREADY_EXISTS = "A pull request already exists"
MERGE_METHODS = frozenset({"merge", "squash", "rebase"})
_UP_TO_DATE_RE = re.compile(r"no new commits|up to date", re.IGNORECASE)
_MERGE_RE = re.compile(r"^Merge pull request #(?P<pr>\d+) from [^/\s]+/fubala/(?P<ref>\S+)$")
_SQUASH_RE = re.compile(r"^(?P<title>.+) \(#(?P<pr>\d+)\)$")


class _StoryMatcher:
    """The first of the merge-commit and squash patterns that matches."""

    def match(self, subject: str) -> re.Match[str] | None:
        return _MERGE_RE.match(subject) or _SQUASH_RE.match(subject)


def _web_origin(api_base: str) -> str:
    base = api_base.rstrip("/")
    if urllib.parse.urlsplit(base).hostname == PUBLIC_API_HOST:
        return PUBLIC_WEB_ORIGIN
    return base.removesuffix("/api/v3")


def _already_exists(detail: str) -> bool:
    try:
        errors = json.loads(detail).get("errors")
    except (ValueError, AttributeError):
        return False
    return isinstance(errors, list) and any(
        isinstance(err, dict) and str(err.get("message", "")).startswith(ALREADY_EXISTS)
        for err in errors
    )


def _is_conflict(code: int, detail: str) -> bool:
    return code == 422 and _already_exists(detail)


def _call(
    url: str,
    token: str,
    method: str,
    payload: bytes | None,
    timeout: float | None,
    is_conflict: Callable[[int, str], bool] = _is_conflict,
) -> Any:
    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "Content-Type": "application/json",
        },
        method=method,
    )
    return forge_http.send(request, method, url, timeout, "GitHub", is_conflict)[0]


def _call_text(url: str, token: str, max_bytes: int, timeout: float | None) -> str:
    """The first `max_bytes` of a diff response, as text."""
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.diff",
            "X-GitHub-Api-Version": API_VERSION,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=pr._timeout(timeout)) as response:
            return response.read(max_bytes).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        forge_http.raise_http_error(e, "GET", url, "GitHub", _is_conflict)
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", None) or e
        raise pr.TransientPullRequestError(f"cannot reach {url}: {reason}") from None


def _pulls_url(base_url: str, repo: str) -> str:
    return f"{base_url.rstrip('/')}/repos/{repo}/pulls"


def _check_run_state(run: dict) -> str:
    if run.get("status") != "completed":
        return "pending"
    conclusion = run.get("conclusion")
    if conclusion in ("success", "neutral", "skipped"):
        return "success"
    if conclusion in ("failure", "timed_out", "action_required"):
        return "failure"
    return "error"  # cancelled, stale


class GitHubForge:
    supports_train = False
    supports_land_job_off = False

    def __init__(self, merge_method: str = "merge") -> None:
        if merge_method not in MERGE_METHODS:
            raise ValueError(f"unknown GitHub merge method: {merge_method!r}")
        self.merge_method = merge_method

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
        url = _pulls_url(base_url, repo)
        payload = json.dumps(
            {"title": title, "body": body, "head": head, "base": base_branch}
        ).encode("utf-8")

        def _attempt() -> tuple[str | None, int]:
            parsed = _call(url, token, "POST", payload, timeout)
            number = parsed.get("number") if isinstance(parsed, dict) else None
            if number is None:
                raise pr.PullRequestError("GitHub response had no pull request number")
            return parsed.get("html_url"), int(number)

        return pr._with_retries(_attempt, f"PR create for {repo}")

    def find_open_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        timeout: float | None = None,
    ) -> tuple[str, int] | None:
        owner = repo.partition("/")[0]
        query = urllib.parse.urlencode(
            {"state": "open", "head": f"{owner}:{head}", "per_page": 100}
        )
        url = f"{_pulls_url(base_url, repo)}?{query}"
        parsed = _call(url, token, "GET", None, timeout)
        if not isinstance(parsed, list):
            raise pr.PullRequestError(f"GitHub returned no pull request list for {url}")
        for entry in parsed:
            if (
                isinstance(entry, dict)
                and (entry.get("head") or {}).get("ref") == head
                and entry.get("number") is not None
            ):
                return str(entry.get("html_url")), int(entry["number"])
        return None

    def get_pull(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> dict:
        url = f"{_pulls_url(base_url, repo)}/{int(index)}"
        parsed = _call(url, token, "GET", None, timeout)
        if not isinstance(parsed, dict):
            raise pr.PullRequestError(f"GitHub returned no pull request object for {url}")
        merged = bool(parsed.get("merged"))
        return {
            "merged": merged,
            "mergeable": parsed.get("mergeable"),
            "state": "open" if parsed.get("state") == "open" else "closed",
            "head_sha": (parsed.get("head") or {}).get("sha"),
            # GitHub also sets merge_commit_sha to the test-merge commit
            "merge_commit_sha": parsed.get("merge_commit_sha") if merged else None,
            "base_ref": (parsed.get("base") or {}).get("ref"),
            "merge_base": None,
        }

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
        origin = (web_base or _web_origin(api_base)).rstrip("/")
        return f"{origin}/{repo}/pull/{index}"

    def push_env(self, api_base: str, token: str) -> dict[str, str]:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{_web_origin(api_base)}/.extraheader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }

    def ci_paths(self) -> tuple[str, ...]:
        return (".github/",)

    def merge_subject_patterns(self) -> tuple[SubjectMatcher, re.Pattern[str]]:
        # the matcher duck-types re.Pattern.match; m.re is the pattern that matched
        return _StoryMatcher(), re.compile(r"(?!)")

    def pull_files(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> list[str]:
        """Changed file paths of a pull request: at most 30 pages of 100."""
        names: list[str] = []
        for page in range(1, 31):
            url = f"{_pulls_url(base_url, repo)}/{int(index)}/files?per_page=100&page={page}"
            parsed = _call(url, token, "GET", None, timeout)
            if not isinstance(parsed, list):
                return []
            names.extend(
                str(e["filename"]) for e in parsed if isinstance(e, dict) and e.get("filename")
            )
            if len(parsed) < 100:
                break
        return names

    def required_contexts(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> list[str] | None:
        """Required status check contexts of a branch, or None for "all green".

        The union of `contexts[]` and `checks[].context`. The result does not
        depend on `strict`: an up-to-date requirement is enforced by the
        runner's behind check (branch_head vs compare_merge_base, then
        update_branch), the same for every forge."""
        quoted = urllib.parse.quote(str(branch), safe="")
        url = (
            f"{base_url.rstrip('/')}/repos/{repo}/branches/{quoted}"
            "/protection/required_status_checks"
        )
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError:
            return None
        if not isinstance(parsed, dict):
            return None
        found: list[str] = []
        for context in parsed.get("contexts") or []:
            found.append(str(context))
        for check in parsed.get("checks") or []:
            if isinstance(check, dict) and check.get("context"):
                found.append(str(check["context"]))
        return list(dict.fromkeys(found)) or None

    def branch_head(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> str | None:
        quoted = urllib.parse.quote(str(branch), safe="")
        url = f"{base_url.rstrip('/')}/repos/{repo}/branches/{quoted}"
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError:
            return None
        commit = parsed.get("commit") if isinstance(parsed, dict) else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        return str(sha) if sha else None

    def compare_merge_base(
        self,
        base_url: str,
        repo: str,
        token: str,
        base: str,
        head: str,
        timeout: float | None = None,
    ) -> str | None:
        q = urllib.parse.quote
        spec = f"{q(str(base), safe='')}...{q(str(head), safe='')}"
        url = f"{base_url.rstrip('/')}/repos/{repo}/compare/{spec}"
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError:
            return None
        commit = parsed.get("merge_base_commit") if isinstance(parsed, dict) else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        return str(sha) if sha else None

    def all_statuses(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> list:
        """Legacy commit statuses plus the latest check runs, one entry each.

        Reads at most 100 of each. A check run's name is its context."""
        root = f"{base_url.rstrip('/')}/repos/{repo}/commits/{sha}"
        legacy = _call(f"{root}/statuses?per_page=100", token, "GET", None, timeout)
        runs = _call(f"{root}/check-runs?filter=latest&per_page=100", token, "GET", None, timeout)
        entries: list[dict] = []
        for s in legacy if isinstance(legacy, list) else []:
            if isinstance(s, dict):
                entries.append({
                    "id": s.get("id"),
                    "context": s.get("context"),
                    "status": s.get("state"),
                    "description": s.get("description"),
                    "target_url": s.get("target_url"),
                    "updated_at": s.get("updated_at") or s.get("created_at"),
                })
        for run in (runs.get("check_runs") if isinstance(runs, dict) else None) or []:
            if isinstance(run, dict):
                entries.append({
                    "id": run.get("id"),
                    "context": run.get("name"),
                    "status": _check_run_state(run),
                    "description": (run.get("output") or {}).get("title")
                    or run.get("conclusion"),
                    "target_url": run.get("html_url"),
                    "updated_at": run.get("completed_at") or run.get("started_at"),
                })
        return entries

    def combined_status(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> str | None:
        states = pr.latest_context_states(self.all_statuses(base_url, repo, token, sha, timeout))
        if not states:
            return None
        values = set(states.values())
        if values & {"failure", "error"}:
            return "failure"
        return "pending" if "pending" in values else "success"

    def status_description(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> str | None:
        entries = self.all_statuses(base_url, repo, token, sha, timeout)
        for context, state in pr.latest_context_states(entries).items():
            if state not in ("success", "pending"):
                for e in entries:
                    if (e.get("context") or "default") == context and e.get("status") == state:
                        return str(e.get("description") or state)
        return self.combined_status(base_url, repo, token, sha, timeout)

    def list_open_pulls(
        self, base_url: str, repo: str, token: str, timeout: float | None = None
    ) -> list[dict]:
        pulls: list[dict] = []
        for page in range(1, pr.MAX_PAGES + 1):
            url = f"{_pulls_url(base_url, repo)}?state=open&per_page=100&page={page}"
            parsed = _call(url, token, "GET", None, timeout)
            if not isinstance(parsed, list):
                break
            for entry in parsed:
                if not isinstance(entry, dict) or entry.get("number") is None:
                    continue
                head = entry.get("head") if isinstance(entry.get("head"), dict) else {}
                pulls.append(
                    {
                        "number": int(entry["number"]),
                        "title": str(entry.get("title") or ""),
                        "head_ref": str(head.get("ref") or ""),
                        "head_sha": str(head.get("sha") or ""),
                        "created_at": entry.get("created_at"),
                    }
                )
            if len(parsed) < 100:
                break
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
        return _call_text(f"{_pulls_url(base_url, repo)}/{int(index)}", token, max_bytes, timeout)

    def failed_job_logs_with_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported(
            "github: failed_job_logs_with_run not supported "
            "(job logs redirect to a storage host the token must not follow)"
        )

    def create_pull_comment(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        body: str,
        timeout: float | None = None,
    ) -> None:
        url = f"{base_url.rstrip('/')}/repos/{repo}/issues/{int(index)}/comments"
        payload = json.dumps({"body": body}).encode("utf-8")
        pr._with_retries(
            lambda: _call(url, token, "POST", payload, timeout),
            f"PR comment for {repo}#{index}",
        )

    def close_pull(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> None:
        url = f"{_pulls_url(base_url, repo)}/{int(index)}"
        payload = json.dumps({"state": "closed"}).encode("utf-8")
        pr._with_retries(
            lambda: _call(url, token, "PATCH", payload, timeout),
            f"PR close for {repo}#{index}",
        )

    def expired_build_policies(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("github: expired_build_policies not supported yet")

    def requeue_policy_evaluation(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("github: requeue_policy_evaluation not supported yet")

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
        """Merge a pull request, pinned to `head_sha`. `force` is accepted and
        ignored. Single shot: 405 is a conflict, 409 is transient, an answer
        saying the PR is already merged is success."""
        url = f"{_pulls_url(base_url, repo)}/{int(index)}/merge"
        payload = json.dumps({"merge_method": self.merge_method, "sha": head_sha}).encode("utf-8")
        try:
            _call(url, token, "PUT", payload, timeout, lambda code, _: code == 405)
        except pr.PullRequestError as e:
            text = str(e)
            if "already merged" in text.lower():
                return
            if "GitHub returned 409" in text:
                raise pr.TransientPullRequestError(text) from None
            raise

    def update_branch(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> None:
        url = f"{_pulls_url(base_url, repo)}/{int(index)}/update-branch"

        def _attempt() -> None:
            try:
                _call(url, token, "PUT", b"{}", timeout)
            except pr.PullRequestError as e:
                if "GitHub returned 422" in str(e) and _UP_TO_DATE_RE.search(str(e)):
                    raise pr.PullRequestUpToDateError(str(e)) from None
                raise

        pr._with_retries(_attempt, f"PR update for {repo}#{index}")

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
        if pr_index is not None:
            info = self.get_pull(base_url, repo, token, pr_index, timeout)
            if info["merged"]:
                return True, info["merge_commit_sha"]
        q = urllib.parse.quote
        spec = f"{q(str(base), safe='')}...{q(str(head), safe='')}"
        url = f"{base_url.rstrip('/')}/repos/{repo}/compare/{spec}"
        parsed = _call(url, token, "GET", None, timeout)
        if isinstance(parsed, dict) and parsed.get("ahead_by") == 0:
            return True, None
        return False, None

    def delete_branch(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> None:
        quoted = urllib.parse.quote(str(branch), safe="")
        url = f"{base_url.rstrip('/')}/repos/{repo}/git/refs/heads/{quoted}"
        try:
            _call(url, token, "DELETE", None, timeout)
        except pr.PullRequestError as e:
            text = str(e)
            if "GitHub returned 404" in text or (
                "GitHub returned 422" in text and "Reference does not exist" in text
            ):
                return
            raise

    def find_latest_workflow_run(
        self, base_url: str, repo: str, token: str, head_sha: str, timeout: float | None = None
    ) -> int | None:
        query = urllib.parse.urlencode({"head_sha": head_sha, "per_page": 100})
        url = f"{base_url.rstrip('/')}/repos/{repo}/actions/runs?{query}"
        parsed = _call(url, token, "GET", None, timeout)
        entries = parsed.get("workflow_runs") if isinstance(parsed, dict) else None
        best: int | None = None
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or entry.get("head_sha") != head_sha:
                continue
            run_id = entry.get("id")
            if isinstance(run_id, int) and (best is None or run_id > best):
                best = run_id
        return best

    def workflow_run(
        self, base_url: str, repo: str, token: str, run_id: int, timeout: float | None = None
    ) -> dict | None:
        url = f"{base_url.rstrip('/')}/repos/{repo}/actions/runs/{int(run_id)}"
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError as e:
            if getattr(e, "http_status", None) == 404:
                return None
            raise
        return pr.run_facts(parsed)

    def rerun_workflow_run(
        self, base_url: str, repo: str, token: str, run_id: int, timeout: float | None = None
    ) -> None:
        url = f"{base_url.rstrip('/')}/repos/{repo}/actions/runs/{int(run_id)}/rerun-failed-jobs"
        _call(url, token, "POST", None, timeout)
