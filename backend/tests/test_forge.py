"""Forge abstraction: forge_for, GiteaForge pass-through, train_ready, migration."""

from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlmodel import SQLModel

from app import pr
from app.forge import ForgeUnsupported, GiteaForge, forge_for, project_push_env
from app.main import _migrate
from app.models import Project, ProjectDelivery
from app.train import landing_tested, train_ready

OPS = (
    "create_pull", "public_pr_url", "get_pull", "find_open_pull", "pull_files",
    "update_branch", "find_latest_workflow_run", "rerun_workflow_run",
    "create_pull_comment", "close_pull", "branch_head", "branch_merged",
    "combined_status", "all_statuses", "merge_pull", "compare_merge_base",
    "status_description",
)


def _push_project(**kw) -> Project:
    return Project(
        name="p", root="/tmp/p", delivery=ProjectDelivery.PUSH,
        pr_api_base="https://git.example/api/v1", pr_repo="o/r",
        pr_base_branch="main", pr_token_file="/tmp/token", **kw,
    )


def test_forge_for_none_and_gitea_give_gitea_forge():
    assert isinstance(forge_for(Project(name="p", root="/tmp/p")), GiteaForge)
    assert isinstance(forge_for(Project(name="p", root="/tmp/p", forge="gitea")), GiteaForge)


def test_forge_for_unknown_forge_raises():
    with pytest.raises(ForgeUnsupported):
        forge_for(Project(name="p", root="/tmp/p", forge="gitlab"))


@pytest.mark.parametrize("op", OPS)
def test_gitea_forge_passes_arguments_and_result_through(monkeypatch, op):
    calls = []
    sentinel = object()

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return sentinel

    monkeypatch.setattr(pr, op, fake)
    result = getattr(GiteaForge(), op)("a", 1, key="v")
    assert result is sentinel
    assert calls == [(("a", 1), {"key": "v"})]


def test_pull_request_error_reaches_the_caller_unchanged(monkeypatch):
    error = pr.PullRequestError("boom")

    def fake(*args, **kwargs):
        raise error

    monkeypatch.setattr(pr, "get_pull", fake)
    with pytest.raises(pr.PullRequestError) as raised:
        forge_for(Project(name="p", root="/tmp/p")).get_pull("b", "r", "t", 1)
    assert raised.value is error


def test_train_ready_depends_on_forge():
    assert train_ready(_push_project(forge=None)) is True
    assert train_ready(_push_project(forge="gitea")) is True
    assert train_ready(_push_project(forge="azure_devops")) is False
    assert train_ready(_push_project(forge="nope")) is False


@pytest.mark.parametrize(
    ("merge_train", "forge", "tested"),
    [(True, "gitea", True), (True, "azure_devops", False), (False, "azure_devops", True)],
)
def test_landing_tested_with_and_without_the_train(merge_train, forge, tested):
    project = _push_project(merge_train=merge_train, forge=forge)
    assert landing_tested(project) is tested


def test_supports_train_capability():
    from app.azure_devops import AzureDevOpsForge

    assert GiteaForge.supports_train is True
    assert AzureDevOpsForge.supports_train is False


def test_forge_for_github():
    from app.github import GitHubForge

    assert isinstance(forge_for(Project(name="g", root="/tmp", forge="github")), GitHubForge)


def test_supports_land_job_off_capability():
    from app.azure_devops import AzureDevOpsForge
    from app.bitbucket import BitbucketForge
    from app.github import GitHubForge

    assert GiteaForge.supports_land_job_off is True
    assert AzureDevOpsForge.supports_land_job_off is False
    assert BitbucketForge.supports_land_job_off is False
    assert GitHubForge.supports_land_job_off is False


def test_gitea_delete_branch_delegates(monkeypatch):
    calls = []
    monkeypatch.setattr(pr, "delete_branch", lambda *a, **k: calls.append((a, k)))
    GiteaForge().delete_branch("b", "o/r", "t", "br")
    assert calls == [(("b", "o/r", "t", "br"), {})]


def test_migrate_adds_forge_column_and_old_rows_read_none(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    now = "2026-10-01 00:00:00"
    with engine.begin() as conn:
        for column in ("forge", "default_gate_spec", "default_gate_code", "protected_globs",
                       "frozen_globs", "regenerate_on_conflict", "auto_max_diff_lines"):
            conn.execute(text(f"ALTER TABLE projects DROP COLUMN {column}"))
        conn.execute(text(
            "INSERT INTO projects (id, name, root, extra_paths, enabled, created_at, updated_at) "
            f"VALUES ('p1', 'old', '/tmp/p1', '[]', 1, '{now}', '{now}')"
        ))
    assert "forge" not in {c["name"] for c in inspect(engine).get_columns("projects")}

    _migrate(engine)

    assert "forge" in {c["name"] for c in inspect(engine).get_columns("projects")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT forge FROM projects WHERE id = 'p1'")).scalar() is None


def test_merge_subject_patterns_gitea_and_azure_devops():
    story_re, train_re = GiteaForge().merge_subject_patterns()
    m = story_re.match("Merge pull request 'T' (#7) from fubala/abc into main")
    assert (m["title"], m["pr"], m["ref"]) == ("T", "7", "abc")
    m = train_re.match("Merge pull request 'T' (#7) from train/xyz into main")
    assert (m["title"], m["pr"], m["ref"]) == ("T", "7", "xyz")
    assert story_re.match("Merge pull request 'T' (#7) from train/xyz into main") is None

    story_re, train_re = forge_for(
        Project(name="p", root="/tmp/p", forge="azure_devops")
    ).merge_subject_patterns()
    m = story_re.match("Merged PR 42: Some title")
    assert (m["pr"], m["title"]) == ("42", "Some title")
    assert "ref" not in story_re.groupindex
    assert train_re.match("Merged PR 42: Some title") is None


def test_gitea_push_env_is_none():
    assert GiteaForge().push_env("x", "t") is None


def test_forge_for_azure_devops_push_env_matches_adapter():
    from app.azure_devops import AzureDevOpsForge

    org, pat = "https://dev.azure.com/acme", "pat"
    got = forge_for(_push_project(forge="azure_devops")).push_env(org, pat)
    assert got == AzureDevOpsForge().push_env(org, pat)


def _push_ns(tmp_path, token="tok", **kw):
    token_file = tmp_path / "token"
    if token is not None:
        token_file.write_text(token)
    base = {
        "forge": "github",
        "pr_api_base": "https://api.github.com",
        "pr_token_file": str(token_file),
    }
    return SimpleNamespace(**{**base, **kw})


def test_project_push_env_no_token_file_is_none(tmp_path):
    assert project_push_env(_push_ns(tmp_path, pr_token_file=None)) is None


def test_project_push_env_unsupported_forge_is_none(tmp_path):
    assert project_push_env(_push_ns(tmp_path, forge="gitlab")) is None


def test_project_push_env_missing_or_empty_token_is_none(tmp_path):
    assert project_push_env(_push_ns(tmp_path, token=None)) is None
    assert project_push_env(_push_ns(tmp_path, token="")) is None


def test_project_push_env_gitea_is_none(tmp_path):
    assert project_push_env(_push_ns(tmp_path, forge="gitea")) is None


def test_project_push_env_returns_forge_dict(tmp_path):
    from app.github import GitHubForge

    got = project_push_env(_push_ns(tmp_path))
    assert got
    assert got == GitHubForge().push_env("https://api.github.com", "tok")
