"""discard closes (Gitea) or abandons (ADO) an open PR with one comment first;
merged or closed PRs are untouched; a forge error is 502 and nothing changes."""

import json

import pytest
from db_rows import force_row
from test_azure_devops_discard import ORG, PAT, PR, _stub
from test_unland_per_pr import FakeForge, _setup

from app import azure_devops
from app import forge as forge_module

pytestmark = pytest.mark.usefixtures("_close_clients")


def _to_review(tmp_path, monkeypatch, forge_name, fake):
    client, sid = _setup(tmp_path, monkeypatch, forge_name, fake)
    force_row(tmp_path / "unland.db", "stories", sid, status="human_review")
    return client, sid


@pytest.mark.parametrize("forge_name", ["gitea", "azure_devops"])
def test_discard_open_pr_comments_and_closes(tmp_path, monkeypatch, forge_name):
    fake = FakeForge({"merged": False, "state": "open"})
    client, sid = _to_review(tmp_path, monkeypatch, forge_name, fake)
    r = client.post(f"/api/v1/stories/{sid}/discard")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "backlog"
    assert fake.calls == ["get_pull", "comment", "close_pull"]


@pytest.mark.parametrize(
    "info", [{"merged": False, "state": "closed"}, {"merged": True, "state": "closed"}]
)
@pytest.mark.parametrize("forge_name", ["gitea", "azure_devops"])
def test_discard_closed_or_merged_pr_untouched(tmp_path, monkeypatch, forge_name, info):
    fake = FakeForge(info)
    client, sid = _to_review(tmp_path, monkeypatch, forge_name, fake)
    assert client.post(f"/api/v1/stories/{sid}/discard").status_code == 200
    assert fake.calls == ["get_pull"]


def test_discard_forge_error_502_story_unchanged(tmp_path, monkeypatch):
    fake = FakeForge(error=f"500 from forge token={PAT}")
    client, sid = _to_review(tmp_path, monkeypatch, "gitea", fake)
    r = client.post(f"/api/v1/stories/{sid}/discard")
    assert r.status_code == 502
    assert PAT not in r.text
    got = client.get(f"/api/v1/stories/{sid}").json()
    assert got["status"] == "human_review" and got["base_ref"] == "abc"


def test_discard_ado_real_forge_abandons_with_one_thread(tmp_path, monkeypatch):
    client, sid = _setup(tmp_path, monkeypatch, "azure_devops", FakeForge())
    monkeypatch.setattr(forge_module, "forge_for", lambda p: azure_devops.AzureDevOpsForge())
    force_row(
        tmp_path / "unland.db",
        "projects",
        client.get(f"/api/v1/stories/{sid}").json()["project_id"],
        pr_api_base=ORG,
        pr_repo="proj/repo",
    )
    force_row(tmp_path / "unland.db", "stories", sid, status="human_review")

    class _R:
        def __init__(self, data):
            self.data = data

        def read(self):
            return self.data

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    sent = _stub(monkeypatch)

    def fake(request, timeout=None):
        sent.append((request.get_method(), request.full_url, request.data, request.headers))
        return _R(b'{"status": "active"}' if request.get_method() == "GET" else b"{}")

    monkeypatch.setattr(azure_devops.urllib.request, "urlopen", fake)
    sent.clear()
    assert client.post(f"/api/v1/stories/{sid}/discard").status_code == 200
    calls = [(m, u.split("?")[0]) for m, u, _, _ in sent]
    assert calls == [("GET", PR), ("POST", f"{PR}/threads"), ("PATCH", PR)]
    assert json.loads(sent[2][2]) == {"status": "abandoned"}
