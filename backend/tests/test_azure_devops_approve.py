"""Approve on an azure_devops push project, through the router: the push carries
the PAT header, the PR is created or adopted, the story lands in `landing`."""

import json
import logging

from fastapi.testclient import TestClient
from headless_helpers import use_script_fake
from test_delivery_push import ScriptedGW, init_remote, init_repo, run_to_human_review

from app import azure_devops, pr, workspaces
from app.main import create_app

ORG = "https://dev.azure.com/acme"
REPO = "proj/app"
PAT = "ado-pat-do-not-log"
WEB = f"{ORG}/proj/_git/app/pullrequest/18279"


def _run(tmp_path, monkeypatch, caplog, *, conflict: bool, retry: list | None = None):
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text(PAT + "\n")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "ado.db"))

    pushes: list[dict | None] = []
    real_push = workspaces.push

    def spy_push(*args, **kwargs):
        pushes.append(kwargs.get("extra_env"))
        return real_push(*args, **kwargs)

    monkeypatch.setattr(workspaces, "push", spy_push)

    calls: list[tuple[str, str]] = []

    def fake_call(url, pat, method, payload, timeout):
        calls.append((method, url))
        assert pat == PAT
        if method == "POST" and "/pullrequests?" in url:
            if conflict:
                raise pr.PullRequestConflictError("TF401179: active pull request already exists")
            return {"pullRequestId": 18279}
        if method == "GET" and "searchCriteria.sourceRefName" in url:
            return {"value": [{"pullRequestId": 18279}]}
        return {"status": "active", "repository": {"project": {"id": "p"}}}

    monkeypatch.setattr(azure_devops, "_call", fake_call)

    gw = ScriptedGW()
    use_script_fake(tmp_path, monkeypatch, gw)
    with caplog.at_level(logging.DEBUG), TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
            },
        )
        project = client.post(
            "/api/v1/projects",
            json={
                "name": "p",
                "root": repo,
                "delivery": "push",
                "forge": "azure_devops",
                "pr_api_base": ORG,
                "pr_repo": REPO,
                "pr_base_branch": "main",
                "pr_token_file": str(token_file),
            },
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "feature", "execution": "headless", "project_id": project["id"]},
        ).json()
        assert run_to_human_review(client, story["id"])["status"] == "human_review"
        final = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}).json()
        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        if retry is not None:
            retry.append(client.post(f"/api/v1/stories/{story['id']}/retry-land", json={}))
    return final, detail, pushes, calls


def test_approve_pushes_with_pat_and_opens_pr(tmp_path, monkeypatch, caplog):
    final, detail, pushes, calls = _run(tmp_path, monkeypatch, caplog, conflict=False)
    assert final["status"] == "landing", final
    assert final["pr_url"] == WEB
    assert final["pr_index"] == 18279
    env = pushes[0]
    assert env["GIT_CONFIG_KEY_0"] == f"http.{ORG}.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: {azure_devops._basic(PAT)}"
    assert [c for c in calls if c[0] == "POST" and "/pullrequests?" in c[1]]
    blob = json.dumps([final, detail]) + caplog.text
    assert PAT not in blob and azure_devops._basic(PAT) not in blob


def test_approve_adopts_existing_pr_on_tf401179(tmp_path, monkeypatch, caplog):
    final, detail, pushes, calls = _run(tmp_path, monkeypatch, caplog, conflict=True)
    assert final["status"] == "landing", final
    assert final["pr_url"] == WEB
    assert final["pr_index"] == 18279
    assert any("searchCriteria.sourceRefName" in c[1] for c in calls)
    blob = json.dumps([final, detail]) + caplog.text
    assert PAT not in blob and azure_devops._basic(PAT) not in blob


def test_retry_land_on_ado_is_409_not_500(tmp_path, monkeypatch, caplog):
    retry: list = []
    final, _detail, _pushes, _calls = _run(
        tmp_path, monkeypatch, caplog, conflict=False, retry=retry
    )
    assert final["status"] == "landing", final
    resp = retry[0]
    assert resp.status_code == 409, resp.text
    assert "not supported on this forge" in resp.json()["detail"]
    blob = resp.text + caplog.text
    assert PAT not in blob and azure_devops._basic(PAT) not in blob
