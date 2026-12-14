"""Project forge field and Azure DevOps validation."""

import asyncio

import pytest

from app import mcp_tools

WIRING = {
    "delivery": "push",
    "pr_api_base": "https://dev.azure.com/org",
    "pr_repo": "proj/repo",
    "pr_base_branch": "main",
    "pr_token_file": "/tmp/token",
}
AZURE = {"forge": "azure_devops", **WIRING}


def _create(client, name="P", **extra):
    return client.post("/api/v1/projects", json={"name": name, "root": "/tmp", **extra})


def _azure(client):
    res = _create(client, **AZURE)
    assert res.status_code == 201, res.text
    return res.json()


def test_default_forge_is_gitea(client):
    project = _create(client).json()
    assert project["forge"] == "gitea"
    listed = client.get("/api/v1/projects").json()
    assert next(p for p in listed if p["id"] == project["id"])["forge"] == "gitea"
    patched = client.patch(f"/api/v1/projects/{project['id']}", json={"name": "Q"})
    assert patched.json()["forge"] == "gitea"


def test_azure_with_full_wiring_and_reset(client):
    project = _azure(client)
    assert project["forge"] == "azure_devops"
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"forge": None})
    assert res.status_code == 200 and res.json()["forge"] == "gitea"
    plain = _create(client, name="Plain").json()
    res = client.patch(f"/api/v1/projects/{plain['id']}", json=AZURE)
    assert res.status_code == 200 and res.json()["forge"] == "azure_devops"


@pytest.mark.parametrize(
    "bad",
    [
        {"pr_api_base": None},
        {"pr_repo": None},
        {"pr_base_branch": None},
        {"pr_token_file": None},
        {"delivery": "merge"},
        {"pr_repo": "a"},
        {"pr_repo": "a/b/c"},
        {"pr_repo": "/b"},
        {"pr_repo": "a /b"},
    ],
)
def test_azure_wiring_refused(client, bad):
    res = _create(client, name="Bad", **{**AZURE, **bad})
    assert res.status_code == 400, res.text
    project = _azure(client)
    res = client.patch(f"/api/v1/projects/{project['id']}", json=bad)
    assert res.status_code == 400, res.text
    assert client.get("/api/v1/projects").json()


BITBUCKET = {"forge": "bitbucket", **WIRING, "pr_api_base": "https://api.bitbucket.org"}


def _bitbucket(client):
    res = _create(client, **BITBUCKET)
    assert res.status_code == 201, res.text
    return res.json()


def test_bitbucket_create_and_patch(client):
    assert _bitbucket(client)["forge"] == "bitbucket"
    plain = _create(client, name="Plain").json()
    res = client.patch(f"/api/v1/projects/{plain['id']}", json=BITBUCKET)
    assert res.status_code == 200 and res.json()["forge"] == "bitbucket"


@pytest.mark.parametrize(
    "bad",
    [
        {"pr_api_base": None},
        {"pr_repo": None},
        {"pr_base_branch": None},
        {"pr_token_file": None},
        {"delivery": "merge"},
        {"pr_repo": "a"},
        {"pr_repo": "a/b/c"},
        {"pr_repo": "a /b"},
    ],
)
def test_bitbucket_wiring_refused(client, bad):
    res = _create(client, name="Bad", **{**BITBUCKET, **bad})
    assert res.status_code == 400, res.text
    assert "forge bitbucket" in res.json()["detail"] or "pr_repo" in res.json()["detail"]
    project = _bitbucket(client)
    res = client.patch(f"/api/v1/projects/{project['id']}", json=bad)
    assert res.status_code == 400, res.text


def test_merge_train_refused_for_bitbucket(client):
    res = _create(client, name="T", merge_train=True, **BITBUCKET)
    assert res.status_code == 400
    assert "merge-train is not supported for Bitbucket" in res.json()["detail"]


def test_unknown_forge_refused(client):
    assert _create(client, forge="gitlab").status_code == 400
    project = _create(client, name="G").json()
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"forge": "gitlab"})
    assert res.status_code == 400


def test_github_forge_accepted(client):
    res = _create(client, forge="github")
    assert res.status_code == 201, res.text
    assert res.json()["forge"] == "github"
    project = _create(client, name="G2").json()
    url = f"/api/v1/projects/{project['id']}"
    res = client.patch(url, json={"forge": "github"})
    assert res.status_code == 200, res.text
    assert res.json()["forge"] == "github"
    res = client.patch(url, json={"forge": None})
    assert res.status_code == 200, res.text
    assert res.json()["forge"] in (None, "gitea")


def test_github_refuses_merge_train(client):
    assert _create(client, forge="github", merge_train=True).status_code == 400


def test_merge_train_refused_for_azure(client):
    res = _create(client, name="T", merge_train=True, **AZURE)
    assert res.status_code == 400 and "merge-train" in res.json()["detail"]
    project = _azure(client)
    res = client.patch(f"/api/v1/projects/{project['id']}", json={"merge_train": True})
    assert res.status_code == 400
    assert "merge-train" in res.json()["detail"]
    assert "not supported for Azure DevOps" in res.json()["detail"]


def test_mcp_create_project_sends_forge(monkeypatch):
    seen = {}

    async def fake(method, path, body=None, **kw):
        seen["body"] = body
        return {"id": "abcdef123456", "name": "P", "root": "/tmp", "executor": "internal",
                "delivery": "push", "forge": "azure_devops"}

    monkeypatch.setattr(mcp_tools, "_request", fake)
    out = asyncio.run(mcp_tools.create_project(name="P", root="/tmp", forge="azure_devops"))
    assert seen["body"]["forge"] == "azure_devops"
    assert "azure_devops" in out
