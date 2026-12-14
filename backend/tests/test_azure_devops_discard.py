"""Azure DevOps supersede teardown: create_pull_comment and close_pull over a
stubbed urlopen with a known PAT, plus the supersede route."""

import io
import json
import logging
import urllib.error

import pytest
from db_rows import force_row
from fastapi.testclient import TestClient
from headless_helpers import use_script_fake
from test_delivery_push import ScriptedGW, init_repo

from app import azure_devops, pr
from app.azure_devops import AzureDevOpsForge
from app.main import create_app

ORG = "https://dev.azure.com/acme"
REPO = "proj/repo"
PAT = "s3cr3t-pat-value"
PR = f"{ORG}/proj/_apis/git/repositories/repo/pullrequests/7"


class _Resp:
    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _stub(monkeypatch, codes=None):
    """codes: method -> HTTP error status; every other call answers 200."""
    sent = []
    codes = codes or {}

    def fake(request, timeout=None):
        sent.append((request.get_method(), request.full_url, request.data, request.headers))
        code = codes.get(request.get_method())
        if code:
            raise urllib.error.HTTPError(
                request.full_url, code, "err", {}, io.BytesIO(b"refused")
            )
        return _Resp()

    monkeypatch.setattr(azure_devops.urllib.request, "urlopen", fake)
    return sent


def test_comment_posts_thread(monkeypatch):
    sent = _stub(monkeypatch)
    AzureDevOpsForge().create_pull_comment(ORG, REPO, PAT, 7, body="bye")
    method, url, data, headers = sent[0]
    assert method == "POST" and url == f"{PR}/threads?api-version=7.1"
    assert json.loads(data) == {
        "comments": [{"parentCommentId": 0, "content": "bye", "commentType": 1}],
        "status": 1,
    }
    assert headers["Authorization"].startswith("Basic ")


def test_close_pull_abandons(monkeypatch):
    sent = _stub(monkeypatch)
    AzureDevOpsForge().close_pull(ORG, REPO, PAT, 7)
    method, url, data, _ = sent[0]
    assert method == "PATCH" and url == f"{PR}?api-version=7.1"
    assert json.loads(data) == {"status": "abandoned"}


@pytest.mark.parametrize(
    "code,exc", [(400, pr.PullRequestError), (409, pr.PullRequestConflictError)]
)
@pytest.mark.parametrize("op", ["comment", "close"])
def test_errors_map_without_pat(monkeypatch, caplog, code, exc, op):
    _stub(monkeypatch, {"POST": code, "PATCH": code})
    caplog.set_level(logging.DEBUG)
    forge = AzureDevOpsForge()
    with pytest.raises(exc) as info:
        if op == "comment":
            forge.create_pull_comment(ORG, REPO, PAT, 7, body="x")
        else:
            forge.close_pull(ORG, REPO, PAT, 7)
    blob = str(info.value) + caplog.text
    assert PAT not in blob and azure_devops._basic(PAT) not in blob


def _supersede(tmp_path, monkeypatch, codes):
    sent = _stub(monkeypatch, codes)
    repo = init_repo(tmp_path)
    token_file = tmp_path / "token.txt"
    token_file.write_text(PAT + "\n")
    db_path = tmp_path / "adosup.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    use_script_fake(tmp_path, monkeypatch, ScriptedGW())
    with TestClient(create_app(gateway=ScriptedGW())) as client:
        pid = client.post(
            "/api/v1/projects",
            json={
                "name": "p",
                "root": repo,
                "delivery": "push",
                "pr_api_base": ORG,
                "pr_repo": REPO,
                "pr_base_branch": "main",
                "pr_token_file": str(token_file),
            },
        ).json()["id"]
        sid = client.post(
            "/api/v1/stories", json={"title": "f", "execution": "headless", "project_id": pid}
        ).json()["id"]
        force_row(db_path, "projects", pid, forge="azure_devops")
        force_row(db_path, "stories", sid, status="human_review", pr_index=7)
        closed = client.post(
            f"/api/v1/stories/{sid}/supersede", json={"reason": "r", "by": "human"}
        )
        assert closed.status_code == 200, closed.text
        assert closed.json()["status"] == "superseded"
        events = client.get(f"/api/v1/stories/{sid}").json()["events"]
    notes = []
    for e in events:
        data = json.loads(e["data"]) if isinstance(e["data"], str) else e["data"]
        if isinstance(data, dict) and data.get("superseded"):
            notes.append(data)
    assert notes, events
    return sent, notes[-1]


def test_supersede_comments_then_abandons(tmp_path, monkeypatch):
    sent, note = _supersede(tmp_path, monkeypatch, {})
    calls = [(m, u.split("?")[0]) for m, u, _, _ in sent]
    assert calls == [("POST", f"{PR}/threads"), ("PATCH", PR)]
    assert json.loads(sent[1][2]) == {"status": "abandoned"}
    assert note["pr_closed"] is True


def test_supersede_abandon_error_is_recorded_not_fatal(tmp_path, monkeypatch):
    _, note = _supersede(tmp_path, monkeypatch, {"PATCH": 400})
    assert note["pr_closed"] is False
    assert note["pr_error"] and PAT not in note["pr_error"]
