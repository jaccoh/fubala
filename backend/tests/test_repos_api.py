"""Repo REST API and MCP tools: CRUD, write-only credentials, canary."""

import json

from test_mcp_http import app_client, call  # noqa: F401

CANARY = "CANARY-tok-9f8e7d6c5b4a"
SSH_CANARY = "CANARY-ssh-1a2b3c4d5e6f"
REPO = {"name": "alpha", "clone_url": "https://git.example.com/o/alpha.git"}
REPO_TOOLS = ("list_repos", "get_repo", "create_repo", "update_repo", "delete_repo")


def _make(client, **extra) -> dict:
    res = client.post("/api/v1/repos", json={**REPO, **extra})
    assert res.status_code == 201, res.text
    return res.json()


def test_crud_round_trip(app_client):  # noqa: F811
    repo = _make(app_client, path_filter=["src/**"])
    assert repo["path_filter"] == ["src/**"]
    assert repo["has_credentials"] is False and repo["cred_kind"] == "none"
    assert repo["default_branch"] == "main" and repo["write_allowed"] is False
    assert "cred_blob" not in repo

    assert app_client.post("/api/v1/repos", json=REPO).status_code == 409
    assert [r["id"] for r in app_client.get("/api/v1/repos").json()] == [repo["id"]]
    assert app_client.get(f"/api/v1/repos/{repo['id']}").json()["name"] == "alpha"
    assert app_client.get("/api/v1/repos/nope").status_code == 404

    patched = app_client.patch(
        f"/api/v1/repos/{repo['id']}",
        json={"write_allowed": True, "clone_url": "git@git.example.com:o/alpha.git"},
    ).json()
    assert patched["write_allowed"] is True
    assert patched["clone_url"] == "git@git.example.com:o/alpha.git"
    assert patched["updated_at"] >= repo["updated_at"]

    assert app_client.delete(f"/api/v1/repos/{repo['id']}").status_code == 204
    assert app_client.get(f"/api/v1/repos/{repo['id']}").status_code == 404
    assert app_client.delete(f"/api/v1/repos/{repo['id']}").status_code == 404


def test_bad_clone_url_is_422(app_client):  # noqa: F811
    for url in ("http://x/y.git", "file:///tmp/r", "/tmp/r", "git@host", "ssh://"):
        res = app_client.post("/api/v1/repos", json={"name": "r", "clone_url": url})
        assert res.status_code == 422, url
    repo = _make(app_client)
    res = app_client.patch(f"/api/v1/repos/{repo['id']}", json={"clone_url": "http://x/y"})
    assert res.status_code == 422
    for url in ("https://h/p.git", "ssh://git@h/p.git", "git@h:o/p.git"):
        res = app_client.post("/api/v1/repos", json={"name": url, "clone_url": url})
        assert res.status_code == 201, url


def test_credentials_rotation_and_clear(app_client):  # noqa: F811
    repo = _make(app_client)
    url = f"/api/v1/repos/{repo['id']}/credentials"
    out = app_client.post(url, json={"token": CANARY}).json()
    assert out["has_credentials"] is True and out["cred_kind"] == "token"

    out = app_client.post(
        url, json={"ssh_private_key": SSH_CANARY, "known_hosts": "host ssh-ed25519 AAAA"}
    ).json()
    assert out["has_credentials"] is True and out["cred_kind"] == "ssh"

    assert app_client.delete(url).status_code == 204
    got = app_client.get(f"/api/v1/repos/{repo['id']}").json()
    assert got["has_credentials"] is False and got["cred_kind"] == "none"
    assert app_client.post("/api/v1/repos/nope/credentials", json={"token": "x"}).status_code == 404


def test_canary_never_leaks(app_client):  # noqa: F811
    repo = _make(app_client)
    rid = repo["id"]
    url = f"/api/v1/repos/{rid}/credentials"
    bodies = []

    res = app_client.post(url, json={"token": CANARY})
    assert res.status_code == 200
    bodies.append(res.text)
    bodies.append(app_client.get("/api/v1/repos").text)
    bodies.append(app_client.get(f"/api/v1/repos/{rid}").text)
    bodies.append(app_client.patch(f"/api/v1/repos/{rid}", json={"default_branch": "dev"}).text)

    bad = [
        {"token": CANARY, "extra": CANARY},
        {"token": CANARY, "ssh_private_key": CANARY, "known_hosts": CANARY},
        {"ssh_private_key": CANARY},
        {"token": ""},
        {"token": [CANARY]},
        [CANARY],
        CANARY,
    ]
    for body in bad:
        res = app_client.post(url, json=body)
        assert res.status_code == 422, body
        bodies.append(res.text)
    res = app_client.post(
        url, content=f'{{"token": "{CANARY}"', headers={"content-type": "application/json"}
    )
    assert res.status_code == 422
    bodies.append(res.text)

    for tool, args in (
        ("list_repos", {}),
        ("get_repo", {"repo_id": rid}),
        ("update_repo", {"repo_id": rid, "fields": {"write_allowed": True}}),
        ("update_repo", {"repo_id": rid, "fields": {"token": CANARY}}),
        ("create_repo", {"name": "beta", "clone_url": "https://h/b.git"}),
    ):
        for raw in (False, True):
            bodies.append(call(app_client, tool, {**args, "raw": raw}))

    for text in bodies:
        assert CANARY not in text
    got = app_client.get(f"/api/v1/repos/{rid}").json()
    assert got["has_credentials"] is True and got["cred_kind"] == "token"
    # the stored value is ciphertext, and a bad body left it unchanged
    assert got["default_branch"] == "dev"


def test_mcp_tools_round_trip(app_client):  # noqa: F811
    created = json.loads(
        call(app_client, "create_repo", {**REPO, "path_filter": ["a/*"], "raw": True})
    )
    rid = created["id"]
    assert "alpha" in call(app_client, "list_repos", {})
    upd = json.loads(
        call(
            app_client,
            "update_repo",
            {"repo_id": rid, "fields": {"default_branch": "x"}, "raw": True},
        )
    )
    assert upd["default_branch"] == "x"
    assert "refused" in call(app_client, "delete_repo", {"repo_id": rid, "by": ""})
    assert "deleted" in call(app_client, "delete_repo", {"repo_id": rid, "by": "me"})
    assert app_client.get(f"/api/v1/repos/{rid}").status_code == 404
