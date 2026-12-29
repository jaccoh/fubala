"""Azure DevOps forge: open or find a pull request, and the env that lets
`workspaces.push` authenticate with a PAT. Everything else is a later child.

The PAT only ever lives in memory and in the Authorization header of a
request or a git env var: never in argv, a URL, a log line or an error."""

from __future__ import annotations

import base64
import difflib
import json
import re
import urllib.parse
import urllib.request
from typing import Any

from . import forge_http, pr
from .forge import ForgeUnsupported, SubjectMatcher

API_VERSION = "7.1"
LIST_PAGE_SIZE = 100
MAX_PAGES = 10
# the policy evaluations API is preview-only
POLICY_API_VERSION = "7.1-preview.1"

# Forge protocol methods that raise ForgeUnsupported on purpose; every other
# protocol method is a real implementation.
UNSUPPORTED = frozenset(
    {
        "update_branch",
        "find_latest_workflow_run",
        "rerun_workflow_run",
        "workflow_run",
        "all_statuses",
        "failed_job_logs_with_run",
    }
)

# (org, repo, head sha) -> (pull request id, project id). The land poller
# passes only the commit to the status calls but always runs get_pull first
# in the same poll; a restart empties this and the next poll refills it.
_PR_BY_COMMIT: dict[tuple[str, str, str], tuple[int, str]] = {}


_BUILD_POLICY = "0609b952-1397-4640-95ec-e00a01b2c241"
_STATUS_POLICY = "cbdc66da-9728-4af8-aada-9a5a32e4a226"


def _in_scope(scope: dict, repo_id: str, ref: str) -> bool:
    if scope.get("repositoryId") and str(scope["repositoryId"]).lower() != repo_id.lower():
        return False
    name = scope.get("refName")
    if not name:
        return True
    if scope.get("matchKind") == "Prefix":
        return ref.startswith(str(name))
    return name == ref


def _basic(pat: str) -> str:
    return "Basic " + base64.b64encode(f":{pat}".encode()).decode("ascii")


def _repo_parts(repo: str) -> tuple[str, str]:
    project, _, name = str(repo).partition("/")
    return urllib.parse.quote(project, safe=""), urllib.parse.quote(name, safe="")


def _is_conflict(code: int, detail: str) -> bool:
    return code == 409 or "TF401179" in detail


def _request(
    url: str, pat: str, method: str, payload: bytes | None, timeout: float | None
) -> tuple[Any, str | None]:
    """(parsed JSON, x-ms-continuationtoken header) of one request."""
    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": _basic(pat),
        },
        method=method,
    )
    parsed, headers = forge_http.send(request, method, url, timeout, "Azure DevOps", _is_conflict)
    cont = headers.get("x-ms-continuationtoken") if headers is not None else None
    return parsed, cont or None


def _call(url: str, pat: str, method: str, payload: bytes | None, timeout: float | None) -> Any:
    return _request(url, pat, method, payload, timeout)[0]


def _call_paged(url: str, pat: str, timeout: float | None) -> list:
    """The joined `value` lists of a GET, following the continuation token."""
    values: list = []
    token: str | None = None
    for _ in range(MAX_PAGES):
        page_url = url
        if token:
            page_url += "&continuationToken=" + urllib.parse.quote(token, safe="")
        parsed, token = _request(page_url, pat, "GET", None, timeout)
        page = parsed.get("value") if isinstance(parsed, dict) else None
        values.extend(page if isinstance(page, list) else [])
        if not token:
            return values
    raise pr.PullRequestError("policy list truncated")


def _web_url(org: str, project: str, repo: str, entry: dict, pr_id: int) -> str:
    href = ((entry.get("_links") or {}).get("web") or {}).get("href")
    return str(href) if href else f"{org}/{project}/_git/{repo}/pullrequest/{pr_id}"


class AzureDevOpsForge:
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
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        url = (
            f"{org}/{project}/_apis/git/repositories/{name}"
            f"/pullrequests?api-version={API_VERSION}"
        )
        payload = json.dumps(
            {
                "sourceRefName": f"refs/heads/{head}",
                "targetRefName": f"refs/heads/{base_branch}",
                "title": title,
                "description": body,
            }
        ).encode("utf-8")

        def _attempt() -> tuple[str | None, int]:
            parsed = _call(url, token, "POST", payload, timeout)
            pr_id = parsed.get("pullRequestId") if isinstance(parsed, dict) else None
            if pr_id is None:
                raise pr.PullRequestError("Azure DevOps response had no pullRequestId")
            return _web_url(org, project, name, parsed, int(pr_id)), int(pr_id)

        return pr._with_retries(_attempt, f"PR create for {repo}")

    def find_open_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        timeout: float | None = None,
    ) -> tuple[str, int] | None:
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        ref = urllib.parse.quote(f"refs/heads/{head}", safe="/")
        url = (
            f"{org}/{project}/_apis/git/repositories/{name}/pullrequests"
            f"?searchCriteria.sourceRefName={ref}&searchCriteria.status=active"
            f"&api-version={API_VERSION}"
        )
        parsed = _call(url, token, "GET", None, timeout)
        values = parsed.get("value") if isinstance(parsed, dict) else None
        if not isinstance(values, list):
            raise pr.PullRequestError(f"Azure DevOps returned no pull request list for {url}")
        for entry in values:
            if isinstance(entry, dict) and entry.get("pullRequestId") is not None:
                pr_id = int(entry["pullRequestId"])
                return _web_url(org, project, name, entry, pr_id), pr_id
        return None

    def get_pull(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> dict:
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        url = (
            f"{org}/{project}/_apis/git/repositories/{name}/pullrequests/{index}"
            f"?api-version={API_VERSION}"
        )
        parsed = _call(url, token, "GET", None, timeout)
        if not isinstance(parsed, dict):
            raise pr.PullRequestError(f"Azure DevOps returned no pull request object for {url}")
        status = parsed.get("status")
        completed = status == "completed"
        merge_status = parsed.get("mergeStatus")
        head_sha = (parsed.get("lastMergeSourceCommit") or {}).get("commitId")
        project_id = ((parsed.get("repository") or {}).get("project") or {}).get("id")
        if head_sha and project_id:
            _PR_BY_COMMIT[(org, str(repo), str(head_sha))] = (int(index), str(project_id))
        target = parsed.get("targetRefName")
        return {
            "merged": completed,
            "mergeable": {"conflicts": False, "succeeded": True}.get(merge_status),
            "state": "open" if status == "active" else "closed",
            "head_sha": head_sha,
            "merge_commit_sha": (
                (parsed.get("lastMergeCommit") or {}).get("commitId") if completed else None
            ),
            "base_ref": str(target).removeprefix("refs/heads/") if target else None,
            "merge_base": None,
        }

    def _checks(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None
    ) -> tuple[str | None, str | None]:
        """(verdict, failure description) from PR statuses and policy evaluations."""
        org = base_url.rstrip("/")
        found = _PR_BY_COMMIT.get((org, str(repo), str(sha)))
        if found is None:
            return None, None
        pr_id, project_id = found
        project, name = _repo_parts(repo)
        pull = f"{org}/{project}/_apis/git/repositories/{name}/pullrequests/{pr_id}"
        artifact = f"vstfs:///CodeReview/CodeReviewId/{project_id}/{pr_id}"
        policy_url = (
            f"{org}/{project}/_apis/policy/evaluations?artifactId="
            f"{artifact}&api-version={POLICY_API_VERSION}"
        )
        status_url = f"{pull}/statuses?api-version={API_VERSION}"
        statuses = _call(status_url, token, "GET", None, timeout)
        policies = _call(policy_url, token, "GET", None, timeout)
        results: list[tuple[str, str]] = []  # (verdict, name)
        status_list = (statuses.get("value") if isinstance(statuses, dict) else None) or []
        latest: dict[tuple, tuple[tuple, dict]] = {}  # context -> (rank, entry)
        for entry in status_list:
            if not isinstance(entry, dict):
                continue
            ctx = entry.get("context") or {}
            key = (ctx.get("genre"), ctx.get("name"))
            rank = (
                entry.get("iterationId") if entry.get("iterationId") is not None else -1,
                str(entry.get("creationDate") or ""),
                entry.get("id") if entry.get("id") is not None else -1,
            )
            if key not in latest or rank > latest[key][0]:
                latest[key] = (rank, entry)
        for _, entry in latest.values():
            ctx = entry.get("context") or {}
            label = "/".join(str(ctx[k]) for k in ("genre", "name") if ctx.get(k)) or "status"
            state = entry.get("state")
            if state in ("failed", "error"):
                results.append(("failure", label))
            elif state == "pending":
                results.append(("pending", label))
            elif state == "succeeded":
                results.append(("success", label))
        policy_list = (policies.get("value") if isinstance(policies, dict) else None) or []
        for entry in policy_list:
            if not isinstance(entry, dict):
                continue
            config = entry.get("configuration") or {}
            label = str(((config.get("type") or {}).get("displayName")) or "policy")
            state = entry.get("status")
            if state in ("rejected", "broken"):
                if config.get("isBlocking"):
                    results.append(("failure", label))
            elif state in ("queued", "running"):
                results.append(("pending", label))
            elif state == "approved":
                results.append(("success", label))
        for verdict in ("failure", "pending"):
            for got, label in results:
                if got == verdict:
                    return verdict, label
        return ("success", None) if results else (None, None)

    def expired_build_policies(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> list[dict]:
        """Blocking build evaluations that expired (queued, `isExpired`) on sha's PR."""
        org = base_url.rstrip("/")
        found = _PR_BY_COMMIT.get((org, str(repo), str(sha)))
        if found is None:
            return []
        pr_id, project_id = found
        project, _ = _repo_parts(repo)
        artifact = f"vstfs:///CodeReview/CodeReviewId/{project_id}/{pr_id}"
        policy_url = (
            f"{org}/{project}/_apis/policy/evaluations?artifactId="
            f"{artifact}&api-version={POLICY_API_VERSION}"
        )
        policies = _call(policy_url, token, "GET", None, timeout)
        policy_list = (policies.get("value") if isinstance(policies, dict) else None) or []
        expired: list[dict] = []
        for entry in policy_list:
            if not isinstance(entry, dict) or entry.get("status") != "queued":
                continue
            config = entry.get("configuration") or {}
            context = entry.get("context") or {}
            if not config.get("isBlocking") or not context.get("isExpired"):
                continue
            expired.append(
                {
                    "evaluation_id": str(entry.get("evaluationId")),
                    "policy_name": str(((config.get("type") or {}).get("displayName")) or "policy"),
                    "build_definition_id": (config.get("settings") or {}).get("buildDefinitionId"),
                }
            )
        return expired

    def requeue_policy_evaluation(
        self, base_url: str, repo: str, token: str, evaluation_id: str, timeout: float | None = None
    ) -> None:
        """The 'Queue' action: one PATCH, no retry loop."""
        project, _ = _repo_parts(repo)
        url = (
            f"{base_url.rstrip('/')}/{project}/_apis/policy/evaluations/"
            f"{urllib.parse.quote(str(evaluation_id), safe='')}?api-version={POLICY_API_VERSION}"
        )
        _call(url, token, "PATCH", None, timeout)

    def combined_status(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> str | None:
        return self._checks(base_url, repo, token, sha, timeout)[0]

    def status_description(
        self, base_url: str, repo: str, token: str, sha: str, timeout: float | None = None
    ) -> str | None:
        verdict, label = self._checks(base_url, repo, token, sha, timeout)
        return f"azure_devops check failed: {label}" if verdict == "failure" else None

    def pull_files(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> list[str]:
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        pull = f"{org}/{project}/_apis/git/repositories/{name}/pullrequests/{int(index)}"
        parsed = _call(f"{pull}/iterations?api-version={API_VERSION}", token, "GET", None, timeout)
        values = parsed.get("value") if isinstance(parsed, dict) else None
        ids = [
            e["id"]
            for e in (values if isinstance(values, list) else [])
            if isinstance(e, dict) and isinstance(e.get("id"), int)
        ]
        if not ids:
            return []
        url = f"{pull}/iterations/{max(ids)}/changes?api-version={API_VERSION}"
        parsed = _call(url, token, "GET", None, timeout)
        entries = parsed.get("changeEntries") if isinstance(parsed, dict) else None
        paths: list[str] = []
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict):
                continue
            item = entry.get("item")
            path = item.get("path") if isinstance(item, dict) else None
            if isinstance(path, str) and path:
                paths.append(path.removeprefix("/"))
        return paths

    def list_open_pulls(
        self, base_url: str, repo: str, token: str, timeout: float | None = None
    ) -> list[dict]:
        """Every active pull request of the repo, at most MAX_PAGES pages of 100."""
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        pulls: list[dict] = []
        for page in range(MAX_PAGES):
            url = (
                f"{org}/{project}/_apis/git/repositories/{name}/pullrequests"
                f"?searchCriteria.status=active&$top={LIST_PAGE_SIZE}"
                f"&$skip={page * LIST_PAGE_SIZE}&api-version={API_VERSION}"
            )
            parsed = _call(url, token, "GET", None, timeout)
            values = parsed.get("value") if isinstance(parsed, dict) else None
            if not isinstance(values, list):
                raise pr.PullRequestError(f"Azure DevOps returned no pull request list for {url}")
            for entry in values:
                if not isinstance(entry, dict) or entry.get("pullRequestId") is None:
                    continue
                pr_id = int(entry["pullRequestId"])
                head_sha = str((entry.get("lastMergeSourceCommit") or {}).get("commitId") or "")
                project_id = ((entry.get("repository") or {}).get("project") or {}).get("id")
                if head_sha and project_id:
                    _PR_BY_COMMIT[(org, str(repo), head_sha)] = (pr_id, str(project_id))
                pulls.append(
                    {
                        "number": pr_id,
                        "title": str(entry.get("title") or ""),
                        "head_ref": str(entry.get("sourceRefName") or "").removeprefix(
                            "refs/heads/"
                        ),
                        "head_sha": head_sha,
                        "created_at": entry.get("creationDate"),
                    }
                )
            if len(values) < LIST_PAGE_SIZE:
                break
        return pulls

    def _item(
        self, base_url: str, repo: str, token: str, path: str, sha: str, timeout: float | None
    ) -> str:
        """The text of `path` at commit `sha`; "" when the file is not there."""
        project, name = _repo_parts(repo)
        url = (
            f"{base_url.rstrip('/')}/{project}/_apis/git/repositories/{name}/items"
            f"?path={urllib.parse.quote('/' + path, safe='/')}"
            f"&versionDescriptor.version={urllib.parse.quote(str(sha), safe='')}"
            f"&versionDescriptor.versionType=commit&includeContent=true"
            f"&api-version={API_VERSION}"
        )
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError as e:
            if " returned 404 " in str(e):
                return ""
            raise
        content = parsed.get("content") if isinstance(parsed, dict) else None
        return content if isinstance(content, str) else ""

    def pull_diff(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        max_bytes: int,
        timeout: float | None = None,
    ) -> str:
        """A unified diff of the PR's files between the merge base and the head,
        built from two item GETs per file; no more files are fetched once
        `max_bytes` is reached."""
        pull = self.get_pull(base_url, repo, token, index, timeout)
        head, base_ref = pull.get("head_sha"), pull.get("base_ref")
        if not head or not base_ref:
            raise pr.PullRequestError(
                f"azure_devops: pull request {index} has no head commit or target branch"
            )
        base = self.compare_merge_base(base_url, repo, token, base_ref, head, timeout)
        if not base:
            raise pr.PullRequestError(f"azure_devops: no merge base for pull request {index}")
        out: list[str] = []
        size = 0
        for path in self.pull_files(base_url, repo, token, index, timeout):
            if size >= max_bytes:
                break
            old = self._item(base_url, repo, token, path, base, timeout)
            new = self._item(base_url, repo, token, path, head, timeout)
            lines = difflib.unified_diff(
                old.splitlines(keepends=True),
                new.splitlines(keepends=True),
                f"a/{path}",
                f"b/{path}",
            )
            text = f"diff --git a/{path} b/{path}\n" + "".join(
                line if line.endswith("\n") else line + "\n" for line in lines
            )
            out.append(text)
            size += len(text.encode("utf-8"))
        return "".join(out)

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
        """Request completion (squash, delete the source branch), pinned to head_sha.

        Completion is asynchronous: success here means the request was accepted,
        only get_pull reporting completed means merged. A PR that is already
        completed is a no-op. Never sets bypassPolicy: force is unsupported."""
        if force:
            raise pr.PullRequestError("azure_devops: force merge not supported")
        if self.get_pull(base_url, repo, token, index, timeout).get("merged"):
            return
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        url = (
            f"{org}/{project}/_apis/git/repositories/{name}/pullrequests/{int(index)}"
            f"?api-version={API_VERSION}"
        )
        payload = json.dumps(
            {
                "status": "completed",
                "lastMergeSourceCommit": {"commitId": head_sha},
                "completionOptions": {"mergeStrategy": "squash", "deleteSourceBranch": True},
            }
        ).encode("utf-8")
        try:
            _call(url, token, "PATCH", payload, timeout)
        except pr.PullRequestError as e:
            try:
                if self.get_pull(base_url, repo, token, index, timeout).get("merged"):
                    return
            except pr.PullRequestError:
                pass
            if " returned 403 " in str(e):
                raise pr.ProtectedFilesError(str(e)) from e
            raise

    def create_pull_comment(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        body: str,
        timeout: float | None = None,
    ) -> None:
        """Post one comment as a new (active) thread on the PR."""
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        url = (
            f"{org}/{project}/_apis/git/repositories/{name}/pullrequests/{int(index)}/threads"
            f"?api-version={API_VERSION}"
        )
        payload = json.dumps(
            {"comments": [{"parentCommentId": 0, "content": body, "commentType": 1}], "status": 1}
        ).encode("utf-8")
        pr._with_retries(
            lambda: _call(url, token, "POST", payload, timeout), f"PR comment for {repo}"
        )

    def close_pull(
        self, base_url: str, repo: str, token: str, index: int, timeout: float | None = None
    ) -> None:
        """Abandon the PR without merging."""
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        url = (
            f"{org}/{project}/_apis/git/repositories/{name}/pullrequests/{int(index)}"
            f"?api-version={API_VERSION}"
        )
        payload = json.dumps({"status": "abandoned"}).encode("utf-8")
        pr._with_retries(
            lambda: _call(url, token, "PATCH", payload, timeout), f"PR abandon for {repo}"
        )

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
        project, name = _repo_parts(repo)
        return _web_url(api_base.rstrip("/"), project, name, {}, int(index))

    def branch_head(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> str | None:
        """The objectId `refs/heads/<branch>` points at, or None (also on error)."""
        project, name = _repo_parts(repo)
        filt = urllib.parse.quote(f"heads/{branch}", safe="/")
        url = (
            f"{base_url.rstrip('/')}/{project}/_apis/git/repositories/{name}/refs"
            f"?filter={filt}&api-version={API_VERSION}"
        )
        try:
            parsed = _call(url, token, "GET", None, timeout)
        except pr.PullRequestError:
            return None
        values = parsed.get("value") if isinstance(parsed, dict) else None
        for entry in values if isinstance(values, list) else []:
            if isinstance(entry, dict) and entry.get("name") == f"refs/heads/{branch}":
                oid = entry.get("objectId")
                return str(oid) if oid else None
        return None

    def _diff(
        self, base_url: str, repo: str, token: str, base: str, head: str, timeout: float | None
    ) -> dict:
        project, name = _repo_parts(repo)

        def _version(key: str, ref: str) -> str:
            kind = "commit" if re.fullmatch(r"[0-9a-fA-F]{40}", str(ref)) else "branch"
            return f"{key}={urllib.parse.quote(str(ref), safe='/')}&{key}Type={kind}"

        url = (
            f"{base_url.rstrip('/')}/{project}/_apis/git/repositories/{name}/diffs/commits"
            f"?{_version('baseVersion', base)}&{_version('targetVersion', head)}"
            f"&api-version={API_VERSION}"
        )
        parsed = _call(url, token, "GET", None, timeout)
        if not isinstance(parsed, dict):
            raise pr.PullRequestError(f"Azure DevOps returned no diff object for {url}")
        return parsed

    def compare_merge_base(
        self,
        base_url: str,
        repo: str,
        token: str,
        base: str,
        head: str,
        timeout: float | None = None,
    ) -> str | None:
        try:
            common = self._diff(base_url, repo, token, base, head, timeout).get("commonCommit")
        except pr.PullRequestError:
            return None
        return str(common) if common else None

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
        # ADO completes with squash: the head commit never lands inside base,
        # so a completed PR is the proof of a merge.
        if pr_index is not None:
            pulled = self.get_pull(base_url, repo, token, pr_index, timeout)
            if pulled.get("merged"):
                return True, pulled.get("merge_commit_sha")
        parsed = self._diff(base_url, repo, token, base, head, timeout)
        try:
            ahead = int(parsed.get("aheadCount"))
        except (TypeError, ValueError):
            raise pr.PullRequestError("Azure DevOps diff had no aheadCount") from None
        return ahead == 0, None

    def all_statuses(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: all_statuses not supported")

    def delete_branch(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> None:
        tip = self.branch_head(base_url, repo, token, branch, timeout)
        if tip is None:
            return  # already gone counts as success
        project, name = _repo_parts(repo)
        url = (
            f"{base_url.rstrip('/')}/{project}/_apis/git/repositories/{name}/refs"
            f"?api-version={API_VERSION}"
        )
        body = [{"name": f"refs/heads/{branch}", "oldObjectId": tip, "newObjectId": "0" * 40}]
        parsed = _call(url, token, "POST", json.dumps(body).encode(), timeout)
        values = parsed.get("value") if isinstance(parsed, dict) else None
        for entry in values if isinstance(values, list) else []:
            if isinstance(entry, dict) and not entry.get("success"):
                raise pr.PullRequestError(
                    f"Azure DevOps could not delete branch {branch}: "
                    f"{entry.get('updateStatus') or 'unknown status'}"
                )

    def update_branch(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: update_branch not supported")

    def find_latest_workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: find_latest_workflow_run not supported")

    def workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: workflow_run not supported")

    def rerun_workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: rerun_workflow_run not supported")

    def required_contexts(
        self, base_url: str, repo: str, token: str, branch: str, timeout: float | None = None
    ) -> list[str] | None:
        org = base_url.rstrip("/")
        project, name = _repo_parts(repo)
        try:
            info = _call(
                f"{org}/{project}/_apis/git/repositories/{name}?api-version={API_VERSION}",
                token, "GET", None, timeout,
            )
            repo_id = info.get("id") if isinstance(info, dict) else None
            if not repo_id:
                return None
            policies = _call_paged(
                f"{org}/{project}/_apis/policy/configurations?api-version={API_VERSION}",
                token, timeout,
            )
        except pr.PullRequestError:
            return None
        ref = f"refs/heads/{branch}"
        names: list[str] = []
        for policy in policies:
            if not isinstance(policy, dict):
                continue
            if not (policy.get("isEnabled") and policy.get("isBlocking")):
                continue
            ptype = policy.get("type") or {}
            kind = ptype.get("id")
            if kind not in (_BUILD_POLICY, _STATUS_POLICY):
                continue
            settings = policy.get("settings") or {}
            scopes = settings.get("scope")
            if not any(
                isinstance(sc, dict) and _in_scope(sc, str(repo_id), ref)
                for sc in (scopes if isinstance(scopes, list) else [])
            ):
                continue
            if kind == _STATUS_POLICY:
                label = "/".join(
                    str(settings[k]) for k in ("statusGenre", "statusName") if settings.get(k)
                )
            else:
                label = str(settings.get("displayName") or ptype.get("displayName") or "")
            if label and label not in names:
                names.append(label)
        return names or None

    def failed_job_logs_with_run(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: failed_job_logs_with_run not supported")

    def failed_job_logs(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("azure_devops: failed_job_logs not supported")

    def push_env(self, org_url: str, pat: str) -> dict[str, str]:
        return {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{org_url.rstrip('/')}.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: {_basic(pat)}",
        }

    def merge_subject_patterns(self) -> tuple[SubjectMatcher, re.Pattern[str]]:
        # squash-complete subject; it has no story id, and ADO has no merge train
        return re.compile(r"^Merged PR (?P<pr>\d+): (?P<title>.*)"), re.compile(r"(?!)")

    def ci_paths(self) -> tuple[str, ...]:
        return ("azure-pipelines.yml", ".azure-pipelines/")

    def __getattr__(self, op: str) -> Any:
        if op.startswith("_"):
            raise AttributeError(op)

        def _unsupported(*args: Any, **kwargs: Any) -> Any:
            raise ForgeUnsupported(f"azure_devops: {op} not implemented yet")

        return _unsupported
