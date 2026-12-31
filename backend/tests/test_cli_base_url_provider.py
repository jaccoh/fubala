"""The z.ai plan provider (litellm / anthropic / base_url) runs spec, review
and the coder as `claude -p` sessions: ANTHROPIC_BASE_URL and
ANTHROPIC_AUTH_TOKEN, never the OAuth token, never a direct API call."""

import json
import time

import pytest
from fastapi.testclient import TestClient
from headless_helpers import wait_for_status
from test_headless import (
    _events,
    _init_repo,
    install_fake_claude,
)

from app.main import create_app
from app.providers import claude_code as cc
from app.providers.gateway import GatewayError

KEY = "sk-zai-plan-test-key"
BASE_URL = "https://api.z.ai/api/anthropic"


def test_zai_plan_story_runs_every_phase_through_the_cli(tmp_path, monkeypatch):
    capture = tmp_path / "capture.jsonl"
    bindir = install_fake_claude(
        tmp_path, "phases", env={"FAKE_CLAUDE_CAPTURE": str(capture)}
    )
    monkeypatch.setenv("PATH", f"{bindir}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cli.db"))
    client = TestClient(create_app())
    client.__enter__()
    try:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "write_tools_enabled": True,
                "project_root": _init_repo(tmp_path / "app-root"),
                "spec_token_ceiling": 0,
            },
        )
        assert client.post("/api/v1/providers/zai-plan/key", json={"key": KEY}).status_code in (
            200, 201, 204,
        )
        res = client.post("/api/v1/providers/zai-plan/models", json={"model_id": "glm-x"})
        assert res.status_code in (200, 201, 409), res.text
        proj = client.post(
            "/api/v1/projects", json={"name": "demo", "root": _init_repo(tmp_path / "proj")}
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "zai", "project_id": proj["id"], "model": "zai-plan/glm-x",
                "execution": "headless",
            },
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")  # spec + AI review
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.monotonic() + 60
        lines: list[dict] = []
        notes: list[dict] = []
        while time.monotonic() < deadline:
            lines = [json.loads(x) for x in capture.read_text().splitlines()] if (
                capture.exists()
            ) else []
            notes = [e["data"] for e in _events(client, story["id"], "note")]
            if (
                {"spec", "ai_review", "code"} <= {x["request"] for x in lines}
                and [x["request"] for x in lines].count("code_review") >= 2
                and any(n.get("executor") == "headless" for n in notes)
            ):
                break
            time.sleep(0.1)
        assert any(n.get("executor") == "headless" for n in notes), notes
        kinds = [x["request"] for x in lines]
        assert {"spec", "ai_review", "code", "code_review"} <= set(kinds), kinds
        assert kinds.count("code_review") >= 2  # inspect and verdict sessions
        for line in lines:
            assert line["base_url"] == BASE_URL
            assert line["auth_token_set"] is True
            assert line["oauth_set"] is False
    finally:
        client.__exit__(None, None, None)


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "unit.db"))
    with TestClient(create_app()) as c:
        c.post("/api/v1/providers/zai-plan/models", json={"model_id": "glm-x"})
        yield c.app.state.registry


def test_claude_max_session_is_unchanged(registry):
    resolved = registry.resolve("claude-max/claude-sonnet-5-5")
    argv, env, prompt = cc.build_cli_session(
        resolved, "tok", [{"role": "user", "content": "hi"}], cli_tools="Read"
    )
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"
    assert "ANTHROPIC_BASE_URL" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["ANTHROPIC_MODEL"] == "claude-sonnet-5-5"
    assert argv[1:] == [
        "-p", "--output-format", "stream-json", "--verbose", "--model", "claude-sonnet-5-5",
        "--tools", "Read", "--no-session-persistence",
        "--disallowedTools", *cc.DISALLOWED_TOOLS,
    ]
    assert prompt == "hi"
    with pytest.raises(GatewayError, match="no OAuth token set"):
        cc.build_cli_session(resolved, None, [], cli_tools="")


def test_base_url_provider_gets_a_cli_session(registry):
    plan = registry.resolve("zai-plan/glm-x")
    assert cc.is_cli_provider(plan.provider)
    _, env, _ = cc.build_cli_session(plan, "k", [{"role": "user", "content": "x"}], cli_tools="")
    assert env["ANTHROPIC_BASE_URL"] == BASE_URL and env["ANTHROPIC_AUTH_TOKEN"] == "k"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    with pytest.raises(GatewayError, match="no API key set"):
        cc.build_cli_session(plan, None, [], cli_tools="")
