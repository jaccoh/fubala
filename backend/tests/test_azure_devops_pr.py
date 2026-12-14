"""Azure DevOps forge: PR create/find over a stubbed HTTP layer, and a PAT push
whose secret only travels through the environment."""

import base64
import io
import json
import logging
import subprocess
import urllib.error
import urllib.request

import pytest

from app import pr, workspaces
from app.azure_devops import AzureDevOpsForge
from app.forge import forge_for
from app.models import Project

ORG = "https://dev.azure.com/acme"
PAT = "s3cr3t-pat-value"
B64 = base64.b64encode(f":{PAT}".encode()).decode()
PULLS = f"{ORG}/proj/_apis/git/repositories/my%20repo/pullrequests"


class _Resp:
    def __init__(self, body):
        self._raw = json.dumps(body).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _stub(monkeypatch, outcome):
    seen = []

    def fake(request, timeout=None):
        seen.append(request)
        if isinstance(outcome, BaseException):
            raise outcome
        return _Resp(outcome)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return seen


def _http_error(code, body=b"{}"):
    return urllib.error.HTTPError(
        PULLS, code, "Reason", {"Authorization": f"Basic {B64}"}, io.BytesIO(body)
    )


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    monkeypatch.setattr(pr, "PR_BACKOFF_BASE", 0.0)


def test_create_pull_sends_documented_request(monkeypatch):
    seen = _stub(monkeypatch, {"pullRequestId": 7, "_links": {"web": {"href": "https://w/7"}}})
    result = AzureDevOpsForge().create_pull(
        ORG + "/", "proj/my repo", PAT, "fubala/x", "main", "T", "B"
    )
    assert result == ("https://w/7", 7)
    (req,) = seen
    assert req.full_url == f"{PULLS}?api-version=7.1"
    assert req.get_method() == "POST"
    assert req.get_header("Authorization") == f"Basic {B64}"
    assert json.loads(req.data) == {
        "sourceRefName": "refs/heads/fubala/x",
        "targetRefName": "refs/heads/main",
        "title": "T",
        "description": "B",
    }


def test_create_pull_builds_web_url_when_links_missing(monkeypatch):
    _stub(monkeypatch, {"pullRequestId": 9})
    url, pr_id = AzureDevOpsForge().create_pull(ORG, "proj/repo", PAT, "h", "main", "T")
    assert (url, pr_id) == (f"{ORG}/proj/_git/repo/pullrequest/9", 9)


@pytest.mark.parametrize(
    "error",
    [_http_error(409), _http_error(400, b'{"message": "TF401179: active PR exists"}')],
)
def test_conflict_maps_to_conflict_error(monkeypatch, error):
    _stub(monkeypatch, error)
    with pytest.raises(pr.PullRequestConflictError):
        AzureDevOpsForge().create_pull(ORG, "proj/repo", PAT, "h", "main", "T")


def test_find_open_pull_returns_active_pr(monkeypatch):
    seen = _stub(
        monkeypatch,
        {"value": [{"pullRequestId": 4, "_links": {"web": {"href": "https://w/4"}}}]},
    )
    assert AzureDevOpsForge().find_open_pull(ORG, "proj/repo", PAT, "fubala/x") == (
        "https://w/4",
        4,
    )
    (req,) = seen
    assert req.get_method() == "GET"
    assert req.full_url == (
        f"{ORG}/proj/_apis/git/repositories/repo/pullrequests"
        "?searchCriteria.sourceRefName=refs/heads/fubala/x"
        "&searchCriteria.status=active&api-version=7.1"
    )


def test_find_open_pull_none_when_empty(monkeypatch):
    _stub(monkeypatch, {"value": []})
    assert AzureDevOpsForge().find_open_pull(ORG, "proj/repo", PAT, "h") is None


def test_forge_for_returns_azure_devops_forge():
    assert isinstance(
        forge_for(Project(name="p", root="/tmp/p", forge="azure_devops")), AzureDevOpsForge
    )


def test_push_env_shape():
    assert AzureDevOpsForge().push_env(ORG + "/", PAT) == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{ORG}.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {B64}",
    }


def test_push_keeps_pat_out_of_argv_and_remote_url(tmp_path, monkeypatch):
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
    wt, _base, _new = workspaces.create(str(repo), "s1")
    (wt / "f.py").write_text("X = 1\n")

    calls = []
    real_run = subprocess.run

    def spy(args, **kwargs):
        calls.append((list(args), kwargs.get("env")))
        return real_run(args, **kwargs)

    monkeypatch.setattr(workspaces.subprocess, "run", spy)
    forge = AzureDevOpsForge()
    workspaces.push(str(repo), "s1", extra_env=forge.push_env(ORG, PAT))

    pushes = [(a, e) for a, e in calls if "push" in a]
    assert pushes
    for argv, env in pushes:
        assert PAT not in " ".join(argv) and B64 not in " ".join(argv)
        assert env["GIT_CONFIG_COUNT"] == "1"
        assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {B64}"
    remote_url = real_run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"], capture_output=True, text=True
    ).stdout
    assert PAT not in remote_url and B64 not in remote_url
    assert real_run(
        ["git", "-C", str(bare), "rev-parse", "refs/heads/fubala/s1"], capture_output=True
    ).returncode == 0


@pytest.mark.parametrize(
    "error",
    [_http_error(401), _http_error(500), urllib.error.URLError("connection refused")],
    ids=["401", "500", "transport"],
)
def test_errors_never_leak_the_pat(monkeypatch, caplog, error):
    _stub(monkeypatch, error)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(pr.PullRequestError) as info:
        AzureDevOpsForge().create_pull(ORG, "proj/repo", PAT, "h", "main", "T")
    texts = [str(info.value), caplog.text]
    cause = info.value.__cause__
    while cause is not None:
        texts.append(str(cause))
        cause = cause.__cause__
    for text in texts:
        assert PAT not in text and B64 not in text
