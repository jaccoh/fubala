"""Per-story coder tool budget (story: allow tools_max_calls above 64).

The app setting `tools_max_calls` accepts 1..160 (schema + round cap raised
together), and a story may override its per-run coder budget via
`max_tool_calls` (create, update, spec-gate approve). None = inherit the app
setting; 0 is rejected, never read as "unlimited". Spec/chat runs keep the
app default. The coder budget is checked as the headless `--max-turns`.
"""

import json
import subprocess
import time

from fastapi.testclient import TestClient
from headless_helpers import TakeInGW, cli_calls, use_script_fake

from app.main import create_app
from app.runner import ACTIVITY_KINDS


def init_repo(tmp_path) -> str:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo repo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return str(repo)


def wait_for_status(
    client: TestClient, story_id: str, statuses: tuple[str, ...], timeout: float = 30
):
    deadline = time.time() + timeout
    cur = None
    while time.time() < deadline:
        cur = client.get(f"/api/v1/stories/{story_id}").json()
        if cur["status"] in statuses:
            return cur
        time.sleep(0.05)
    raise AssertionError(f"story never reached {statuses}: {cur and cur.get('error')}")


def activity_from(detail: dict) -> list[tuple[str, dict]]:
    out = []
    for ev in detail["events"]:
        if ev["kind"] in ACTIVITY_KINDS:
            out.append((ev["kind"], json.loads(ev["data"])))
    return out


# ---- (a) PATCH /settings tools_max_calls=120 -> 200, GET shows 120 ----------


def test_tools_max_calls_accepts_120(client):
    res = client.patch("/api/v1/settings", json={"tools_max_calls": 120})
    assert res.status_code == 200, res.text
    assert res.json()["tools_max_calls"] == 120
    assert client.get("/api/v1/settings").json()["tools_max_calls"] == 120


def test_tools_max_calls_rejects_161_and_zero(client):
    assert client.patch("/api/v1/settings", json={"tools_max_calls": 161}).status_code == 422
    # 0 must be rejected, not treated as "unlimited"
    assert client.patch("/api/v1/settings", json={"tools_max_calls": 0}).status_code == 422
    assert client.get("/api/v1/settings").json()["tools_max_calls"] == 40


def test_story_budget_rejects_161_and_zero(client):
    assert (
        client.post(
            "/api/v1/stories", json={"title": "x", "max_tool_calls": 161}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/stories", json={"title": "x", "max_tool_calls": 0}
        ).status_code
        == 422
    )
    story = client.post("/api/v1/stories", json={"title": "x"}).json()
    assert client.patch(
        f"/api/v1/stories/{story['id']}", json={"max_tool_calls": 161}
    ).status_code == 422
    assert client.get(f"/api/v1/stories/{story['id']}").json()["max_tool_calls"] is None


# ---- (b) story with max_tool_calls=120 runs; coder rounds report 120 --------


def _run_story(client, budget: dict | None):
    payload = {"title": "budget story", "execution": "headless"}
    if budget is not None:
        payload["max_tool_calls"] = budget
    story = client.post("/api/v1/stories", json=payload).json()
    if budget is not None:
        assert story["max_tool_calls"] == budget
    client.post(f"/api/v1/stories/{story['id']}/queue")
    wait_for_status(client, story["id"], ("human_review", "failed"))
    client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
    final = wait_for_status(client, story["id"], ("human_review", "failed"))
    assert final["status"] == "human_review", final.get("error")
    detail = client.get(f"/api/v1/stories/{story['id']}").json()
    rounds = [d for k, d in activity_from(detail) if k == "round"]
    return story, rounds


def test_story_override_budget_round_events(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "budget.db"))
    gw = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "tools_max_calls": 8,
                "default_model": "echo/dev",
            },
        )
        _run_story(client, 120)
        coder_calls = cli_calls(log, "code")
        # the story override wins over the app setting (8)
        assert coder_calls and all(c["max_turns"] == 120 for c in coder_calls), coder_calls


def test_story_without_override_uses_app_setting(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "fallback.db"))
    gw = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "tools_max_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story, rounds = _run_story(client, None)
        assert story["max_tool_calls"] is None
        coder_calls = cli_calls(log, "code")
        assert coder_calls and all(c["max_turns"] == 8 for c in coder_calls), coder_calls


# ---- spec-gate PATCH / approve payload --------------------------------------


def test_spec_gate_patch_budget_runs_coder_with_it(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gate.db"))
    gw = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "tools_max_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "gate story", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], ("human_review", "failed"))

        # the operator raises the budget at the spec gate (approve payload,
        # same route as the model switch — human_review PATCH is 409 by design)
        res = client.post(
            f"/api/v1/stories/{story['id']}/approve",
            json={"by": "t", "max_tool_calls": 120},
        )
        assert res.status_code == 200, res.text
        assert res.json()["max_tool_calls"] == 120

        wait_for_status(client, story["id"], ("human_review", "failed"))
        coder_calls = cli_calls(log, "code")
        assert coder_calls and all(c["max_turns"] == 120 for c in coder_calls), coder_calls
