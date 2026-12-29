"""Per-project forge: the pull-request operations story delivery needs.

`forge_for(project)` is the only way runner.py and routers/stories.py reach a
forge. There are four implementations: `GiteaForge` (Gitea), which delegates
one-to-one to pr.py, `AzureDevOpsForge` (azure_devops.py), `BitbucketForge`
(bitbucket.py) and `GitHubForge` (github.py). `forge_for` selects one of
them by `project.forge` (None or `gitea`, `azure_devops`, `bitbucket`,
`github`) and raises `ForgeUnsupported` for any other value.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Protocol

from . import forge_errors, pr
from .pr import latest_context_states as latest_context_states

# subject of a Gitea merge commit, as written by the API and the land job
GITEA_MERGE_SUBJECT = re.compile(
    r"^Merge pull request '(?P<title>.*)' \(#(?P<pr>\d+)\) from fubala/(?P<ref>\S+) into "
)
# the same for a train batch PR: the branch is train/<TrainBatch.id>
GITEA_TRAIN_MERGE_SUBJECT = re.compile(
    r"^Merge pull request '(?P<title>.*)' \(#(?P<pr>\d+)\) from train/(?P<ref>\S+) into "
)


class ForgeUnsupported(Exception):
    """The project names a forge this build has no implementation for."""


class SubjectMatcher(Protocol):
    """Anything with a `match(subject)` that returns a real `re.Match` or None."""

    def match(self, subject: str, /) -> re.Match[str] | None: ...


def touches_ci_paths(files: Iterable[str], ci_paths: tuple[str, ...]) -> bool:
    """A `d/` entry matches the bare name `d` and anything under `d/`; any other
    entry matches only that exact path."""
    for f in files:
        for p in ci_paths:
            if p.endswith("/"):
                if f == p[:-1] or f.startswith(p):
                    return True
            elif f == p:
                return True
    return False


class Forge(Protocol):
    supports_train: bool
    supports_land_job_off: bool

    def ci_paths(self) -> tuple[str, ...]:
        """Protected CI paths: an entry ending in `/` is a directory, any other
        entry is an exact file path."""
        ...

    def create_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        base_branch: str,
        title: str,
        body: str = "",
        timeout: float | None = None
    ) -> tuple[str | None, int]: ...

    def public_pr_url(
        self,
        html_url: str | None,
        *,
        api_base: str,
        web_base: str | None,
        repo: str,
        index: int
    ) -> str: ...

    def get_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        timeout: float | None = None
    ) -> dict: ...

    def find_open_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        timeout: float | None = None
    ) -> tuple[str, int] | None: ...

    def pull_files(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        timeout: float | None = None
    ) -> list[str]: ...

    def list_open_pulls(
        self,
        base_url: str,
        repo: str,
        token: str,
        timeout: float | None = None
    ) -> list[dict]: ...

    def pull_diff(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        max_bytes: int,
        timeout: float | None = None
    ) -> str: ...

    def update_branch(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        timeout: float | None = None
    ) -> None: ...

    def find_latest_workflow_run(
        self,
        base_url: str,
        repo: str,
        token: str,
        head_sha: str,
        timeout: float | None = None
    ) -> int | None: ...

    def workflow_run(
        self,
        base_url: str,
        repo: str,
        token: str,
        run_id: int,
        timeout: float | None = None
    ) -> dict | None: ...

    def rerun_workflow_run(
        self,
        base_url: str,
        repo: str,
        token: str,
        run_id: int,
        timeout: float | None = None
    ) -> None: ...

    def required_contexts(
        self,
        base_url: str,
        repo: str,
        token: str,
        branch: str,
        timeout: float | None = None
    ) -> list[str] | None: ...

    def failed_job_logs_with_run(
        self,
        base_url: str,
        repo: str,
        token: str,
        head_sha: str,
        timeout: float | None = None
    ) -> tuple[str | None, int | None]: ...

    def create_pull_comment(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        body: str,
        timeout: float | None = None
    ) -> None: ...

    def close_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        timeout: float | None = None
    ) -> None: ...

    def branch_head(
        self,
        base_url: str,
        repo: str,
        token: str,
        branch: str,
        timeout: float | None = None
    ) -> str | None: ...

    def branch_merged(
        self,
        base_url: str,
        repo: str,
        token: str,
        head: str,
        base: str,
        *,
        pr_index: int | None = None,
        timeout: float | None = None
    ) -> tuple[bool, str | None]: ...

    def combined_status(
        self,
        base_url: str,
        repo: str,
        token: str,
        sha: str,
        timeout: float | None = None
    ) -> str | None: ...

    def all_statuses(
        self,
        base_url: str,
        repo: str,
        token: str,
        sha: str,
        timeout: float | None = None
    ) -> list: ...

    def merge_pull(
        self,
        base_url: str,
        repo: str,
        token: str,
        index: int,
        head_sha: str,
        timeout: float | None = None,
        *,
        force: bool = False
    ) -> None: ...

    def compare_merge_base(
        self,
        base_url: str,
        repo: str,
        token: str,
        base: str,
        head: str,
        timeout: float | None = None
    ) -> str | None: ...

    def status_description(
        self,
        base_url: str,
        repo: str,
        token: str,
        sha: str,
        timeout: float | None = None
    ) -> str | None: ...

    def expired_build_policies(
        self,
        base_url: str,
        repo: str,
        token: str,
        sha: str,
        timeout: float | None = None
    ) -> list[dict]: ...

    def requeue_policy_evaluation(
        self,
        base_url: str,
        repo: str,
        token: str,
        evaluation_id: str,
        timeout: float | None = None
    ) -> None: ...

    def delete_branch(
        self,
        base_url: str,
        repo: str,
        token: str,
        branch: str,
        timeout: float | None = None
    ) -> None:
        """Delete a branch on the remote. A 404 (already gone) is success."""
        ...

    def merge_subject_patterns(self) -> tuple[SubjectMatcher, re.Pattern[str]]:
        """(story_re, train_re) for the first-parent merge subjects. Groups:
        `pr`, `title` (only when the subject carries it) and, when the subject
        carries it, `ref` (story or batch id)."""
        ...

    def push_env(self, api_base: str, token: str) -> dict[str, str] | None:
        """Extra git env for workspaces.push, or None when the remote already has auth."""
        ...


class GiteaForge:
    """Delegates to the pr.py function of the same name. The function is looked
    up on the module at call time, so tests that replace `pr.<name>` still
    take effect. No retries, no wrapping, no exception handling."""

    supports_train = True
    supports_land_job_off = True

    def ci_paths(self) -> tuple[str, ...]:
        return (".gitea/",)

    def delete_branch(self, *args: Any, **kwargs: Any) -> Any:
        return pr.delete_branch(*args, **kwargs)

    def create_pull(self, *args: Any, **kwargs: Any) -> Any:
        return pr.create_pull(*args, **kwargs)

    def public_pr_url(self, *args: Any, **kwargs: Any) -> Any:
        return pr.public_pr_url(*args, **kwargs)

    def get_pull(self, *args: Any, **kwargs: Any) -> Any:
        return pr.get_pull(*args, **kwargs)

    def find_open_pull(self, *args: Any, **kwargs: Any) -> Any:
        return pr.find_open_pull(*args, **kwargs)

    def pull_files(self, *args: Any, **kwargs: Any) -> Any:
        return pr.pull_files(*args, **kwargs)

    def list_open_pulls(self, *args: Any, **kwargs: Any) -> Any:
        return pr.list_open_pulls(*args, **kwargs)

    def pull_diff(self, *args: Any, **kwargs: Any) -> Any:
        return pr.pull_diff(*args, **kwargs)

    def update_branch(self, *args: Any, **kwargs: Any) -> Any:
        return pr.update_branch(*args, **kwargs)

    def find_latest_workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        return pr.find_latest_workflow_run(*args, **kwargs)

    def workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        return pr.workflow_run(*args, **kwargs)

    def rerun_workflow_run(self, *args: Any, **kwargs: Any) -> Any:
        return pr.rerun_workflow_run(*args, **kwargs)

    def required_contexts(self, *args: Any, **kwargs: Any) -> Any:
        return pr.required_contexts(*args, **kwargs)

    def failed_job_logs_with_run(self, *args: Any, **kwargs: Any) -> Any:
        return pr.failed_job_logs_with_run(*args, **kwargs)

    def create_pull_comment(self, *args: Any, **kwargs: Any) -> Any:
        return pr.create_pull_comment(*args, **kwargs)

    def close_pull(self, *args: Any, **kwargs: Any) -> Any:
        return pr.close_pull(*args, **kwargs)

    def branch_head(self, *args: Any, **kwargs: Any) -> Any:
        return pr.branch_head(*args, **kwargs)

    def branch_merged(self, *args: Any, **kwargs: Any) -> Any:
        return pr.branch_merged(*args, **kwargs)

    def combined_status(self, *args: Any, **kwargs: Any) -> Any:
        return pr.combined_status(*args, **kwargs)

    def all_statuses(self, *args: Any, **kwargs: Any) -> Any:
        return pr.all_statuses(*args, **kwargs)

    def merge_pull(self, *args: Any, **kwargs: Any) -> Any:
        return pr.merge_pull(*args, **kwargs)

    def compare_merge_base(self, *args: Any, **kwargs: Any) -> Any:
        return pr.compare_merge_base(*args, **kwargs)

    def status_description(self, *args: Any, **kwargs: Any) -> Any:
        return pr.status_description(*args, **kwargs)

    def expired_build_policies(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("gitea: expired_build_policies not supported")

    def requeue_policy_evaluation(self, *args: Any, **kwargs: Any) -> Any:
        raise ForgeUnsupported("gitea: requeue_policy_evaluation not supported")

    def push_env(self, *args: Any, **kwargs: Any) -> None:
        return None

    def merge_subject_patterns(self) -> tuple[SubjectMatcher, re.Pattern[str]]:
        return GITEA_MERGE_SUBJECT, GITEA_TRAIN_MERGE_SUBJECT


def forge_for(project: Any) -> Forge:
    forge = getattr(project, "forge", None)
    if forge is None or forge == "gitea":
        return GiteaForge()
    if forge == "azure_devops":
        from .azure_devops import AzureDevOpsForge

        return AzureDevOpsForge()
    if forge == "bitbucket":
        from .bitbucket import BitbucketForge

        return BitbucketForge()
    if forge == "github":
        from .github import GitHubForge

        return GitHubForge()
    raise ForgeUnsupported(f"unsupported forge: {forge!r}")


def project_push_env(project: Any) -> dict[str, str] | None:
    """Push env for a project from its token file; None without a token or forge."""
    if not getattr(project, "pr_token_file", None):
        return None
    try:
        return (
            forge_for(project).push_env(
                project.pr_api_base or "", forge_errors.read_token(project.pr_token_file)
            )
            or None
        )
    except (ForgeUnsupported, forge_errors.PullRequestError):
        return None
