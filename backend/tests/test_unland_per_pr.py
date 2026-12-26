"""Per-PR (non-train) unland: landing -> human_review, PR left open; a merged
PR gives 409 and the story goes done. Fake forge, no network.

Race: the live runner moved or polled the forced `landing` story before
POST /unland (409, forge calls). Fix: `_setup(stop_runner=True)` stops the runner
before any row is forced. 30/30: cd backend && for i in $(seq 30); do uv run
pytest -q -n 4 tests/test_headless.py tests/test_unland_per_pr.py
tests/test_retention.py || break; done"""

import json

import pytest
from db_rows import force_row
from fastapi.testclient import TestClient
from headless_helpers import use_script_fake
from test_delivery_push import ScriptedGW, init_repo
from test_land_conflict_round import NoCliRegistry

from app import forge as forge_module
from app.main import create_app


class FakeForge:
    def __init__(self, info=None, error=None):
        self.info = info
        self.error = error
        self.calls = []

    def get_pull(self, *a, **k):
        self.calls.append("get_pull")
        if self.error:
            raise forge_module.pr.PullRequestError(self.error)
        return self.info

    def create_pull_comment(self, *a, **k):
        self.calls.append("comment")

    def close_pull(self, *a, **k):
        self.calls.append("close_pull")


@pytest.fixture(autouse=True)
def _close_clients():
    clients = []
    _OPEN.append(clients)
    yield
    _OPEN.pop()
    for c in clients:
        c.__exit__(None, None, None)


_OPEN: list = []


def _setup(tmp_path, monkeypatch, forge_name, fake, *, stop_runner: bool = False):
    repo = init_repo(tmp_path)
    token_file = tmp_path / "token.txt"
    token_file.write_text("tok\n")
    db_path = tmp_path / "unland.db"
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(db_path))
    use_script_fake(tmp_path, monkeypatch, ScriptedGW())
    monkeypatch.setattr(forge_module, "forge_for", lambda project: fake)
    client = TestClient(create_app(gateway=ScriptedGW()))
    client.__enter__()
    if stop_runner:
        client.portal.call(client.app.state.story_runner.stop)
    _OPEN[-1].append(client)
    pid = client.post(
        "/api/v1/projects",
        json={
            "name": "p",
            "root": repo,
            "delivery": "push",
            "pr_api_base": "https://forge.example",
            "pr_repo": "o/r",
            "pr_base_branch": "main",
            "pr_token_file": str(token_file),
        },
    ).json()["id"]
    sid = client.post(
        "/api/v1/stories", json={"title": "f", "execution": "headless", "project_id": pid}
    ).json()["id"]
    force_row(db_path, "projects", pid, forge=forge_name)
    force_row(
        db_path, "stories", sid, status="landing", pr_index=7, pr_url="http://x/7", base_ref="abc"
    )
    return client, sid


@pytest.mark.parametrize("forge_name", ["gitea", "azure_devops"])
def test_unland_open_pr_keeps_pr(tmp_path, monkeypatch, forge_name):
    fake = FakeForge({"merged": False, "state": "open"})
    client, sid = _setup(tmp_path, monkeypatch, forge_name, fake)
    r = client.post(f"/api/v1/stories/{sid}/unland", json={"by": "human"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "human_review"
    assert body["merged"] is False
    assert body["pr_index"] == 7 and body["pr_url"] == "http://x/7"
    assert not body.get("error")
    assert "close_pull" not in fake.calls


@pytest.mark.parametrize("forge_name", ["gitea", "azure_devops"])
@pytest.mark.usefixtures("stub_proof")
def test_unland_merged_pr_409_and_done(tmp_path, monkeypatch, forge_name):
    fake = FakeForge({"merged": True, "state": "closed"})
    client, sid = _setup(tmp_path, monkeypatch, forge_name, fake, stop_runner=True)
    r = client.post(f"/api/v1/stories/{sid}/unland", json={"by": "human"})
    assert r.status_code == 409 and "already merged" in r.text
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "done"


def test_unland_forge_error_502_stays_landing(tmp_path, monkeypatch):
    fake = FakeForge(error="boom token=s3cr3t-pat-value")
    client, sid = _setup(tmp_path, monkeypatch, "gitea", fake)
    r = client.post(f"/api/v1/stories/{sid}/unland", json={})
    assert r.status_code == 502
    assert "s3cr3t-pat-value" not in r.text
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"


def test_unland_without_pr_settings_409_no_forge_call(tmp_path, monkeypatch):
    fake = FakeForge({"merged": False, "state": "open"})
    client, sid = _setup(tmp_path, monkeypatch, "gitea", fake)
    pid = client.get(f"/api/v1/stories/{sid}").json()["project_id"]
    force_row(tmp_path / "unland.db", "projects", pid, pr_token_file=None)
    before = list(fake.calls)  # the background runner may poll the forge on its own
    r = client.post(f"/api/v1/stories/{sid}/unland", json={})
    assert r.status_code == 409 and "no pull-request settings" in r.text
    assert fake.calls == before
    assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"


def _make_worktree(tmp_path, sid):
    from app import workspaces

    root = str(tmp_path / "project")
    wt, _, _ = workspaces.create(root, sid)
    return root, wt


def _assert_kept(root, sid, wt):
    from app import workspaces

    assert wt.exists()
    assert workspaces.worktree_exists(root, sid)
    assert workspaces.branch_head(root, sid)


def _assert_unland_note(db_path, sid):
    from db_rows import read_rows

    rows = read_rows(
        db_path, "select data from story_events where story_id=:sid and kind='note'", sid=sid
    )
    notes = [json.loads(d) for (d,) in rows]
    assert any(n.get("unland") and n.get("by") == "op" and n.get("pr_index") is None for n in notes)


def test_unland_without_pr_keeps_branch_and_approval(tmp_path, monkeypatch):
    fake = FakeForge({"merged": False, "state": "open"})
    client, sid = _setup(tmp_path, monkeypatch, "gitea", fake)
    db_path = tmp_path / "unland.db"
    root, wt = _make_worktree(tmp_path, sid)
    force_row(db_path, "stories", sid, pr_index=None, pr_url=None, approved_by="human")
    before = list(fake.calls)  # the background runner may poll the forge before pr_index is cleared
    r = client.post(f"/api/v1/stories/{sid}/unland", json={"by": "op"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "human_review"
    assert body["merged"] is False
    assert body["approved_by"] == "human"
    assert fake.calls == before
    _assert_unland_note(db_path, sid)
    _assert_kept(root, sid, wt)


def test_unland_mid_conflict_round_then_pickup_cancels_the_task(tmp_path, monkeypatch):
    import asyncio

    fake = FakeForge({"merged": False, "state": "open"})
    # race: live runner moved the forced landing story before POST /unland
    client, sid = _setup(tmp_path, monkeypatch, "gitea", fake, stop_runner=True)
    root, wt = _make_worktree(tmp_path, sid)
    force_row(
        tmp_path / "unland.db", "stories", sid, pr_index=None, pr_url=None,
        land_state="conflict_round:1", approved_by="human",
    )
    r = client.post(f"/api/v1/stories/{sid}/unland", json={"by": "op"})
    assert r.status_code == 200 and r.json()["status"] == "human_review"
    assert r.json()["approved_by"] == "human"
    assert fake.calls == []
    _assert_unland_note(tmp_path / "unland.db", sid)
    _assert_kept(root, sid, wt)
    from app.runner import StoryRunner

    runner = StoryRunner(client.app.state.engine, ScriptedGW(), registry=NoCliRegistry())  # type: ignore[arg-type]

    async def go():
        task = asyncio.create_task(asyncio.sleep(3600))
        runner._conflict_tasks[sid] = task
        await runner._pickup_conflict_rounds()
        await asyncio.sleep(0)
        return task

    assert asyncio.run(go()).cancelled()
