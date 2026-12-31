"""On a CLI provider (claude-max, zai-plan) no production phase reaches
run_agent: spec (tools on and off), the corrective nudge, the coder and both
review phases are `claude -p` sessions."""

import json
import time

import pytest
from conftest import MINIMAL_SPEC
from headless_helpers import wait_for_status
from test_headless import (
    _events,
    _headless_client,
    _init_repo,
)

from app.providers import claude_code as cc

MODELS = ["claude-max/claude-sonnet-5-5", "zai-plan/glm-x"]


def _arg(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


@pytest.mark.parametrize("scenario", ["tools_on", "tools_off", "nudge"])
@pytest.mark.parametrize("model", MODELS)
def test_no_phase_calls_run_agent(tmp_path, monkeypatch, gateway, model, scenario):
    calls: list[dict] = []

    async def fake_spawn(argv, *, env, cwd, stdin, timeout):
        text = stdin.decode()
        calls.append({"argv": argv, "stdin": text})
        if "=== AI REVIEW REQUEST ===" in text or "=== CODE REVIEW REQUEST ===" in text:
            result = "Looks sound.\n\nVERDICT: APPROVED"
        elif scenario == "nudge" and "not a usable spec" not in text:
            result = "no sections here"
        else:
            result = MINIMAL_SPEC
        out = {"type": "result", "is_error": False, "result": result,
               "usage": {"input_tokens": 4, "output_tokens": 9}}
        return 0, json.dumps(out).encode(), b""

    monkeypatch.setattr(cc, "_spawn", fake_spawn)
    settings = {"spec_tools_enabled": False} if scenario == "tools_off" else {}
    client = _headless_client(tmp_path, monkeypatch, gateway, **settings)
    try:
        provider, model_id = model.split("/")
        key = "tok-claude-max" if provider == "claude-max" else "sk-zai-plan-test-key"
        assert client.post(f"/api/v1/providers/{provider}/key", json={"key": key}
                           ).status_code in (200, 201, 204)
        if provider == "zai-plan":
            res = client.post("/api/v1/providers/zai-plan/models", json={"model_id": model_id})
            assert res.status_code in (200, 201, 409), res.text
        proj = client.post(
            "/api/v1/projects", json={"name": "demo", "root": _init_repo(tmp_path / "proj")}
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "cli", "project_id": proj["id"], "model": model,
                  "execution": "headless"},
        ).json()
        assert client.post(f"/api/v1/stories/{story['id']}/queue").status_code == 200
        wait_for_status(client, story["id"], "human_review")  # spec + AI review

        spec_sessions = [c for c in calls if "=== SPEC REQUEST ===" in c["stdin"]]
        assert len(spec_sessions) == (2 if scenario == "nudge" else 1)
        if scenario == "tools_off":
            assert _arg(spec_sessions[0]["argv"], "--tools") == ""
            assert "--max-turns" not in spec_sessions[0]["argv"]
        elif scenario == "tools_on":
            assert _arg(spec_sessions[0]["argv"], "--tools") == "Read,Grep,Glob"
        else:
            assert "not a usable spec" in spec_sessions[1]["stdin"]
            assert _arg(spec_sessions[1]["argv"], "--tools") == ""
        for c in spec_sessions:
            assert _arg(c["argv"], "--model") == model_id
            assert ("--effort" in c["argv"]) == (provider == "claude-max")

        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            notes = [e["data"] for e in _events(client, story["id"], "note")]
            reviews = [c for c in calls if "=== CODE REVIEW REQUEST ===" in c["stdin"]]
            if any(n.get("executor") == "headless" for n in notes) and reviews:
                break
            time.sleep(0.1)
        got = client.get(f"/api/v1/stories/{story['id']}").json()
        assert any(n.get("executor") == "headless" for n in notes), (notes, got.get("error"))
        assert reviews
        # ApprovingGateway raises on any coder prompt, which would fail the story.
        assert got["status"] != "failed", got.get("error")
    finally:
        client.__exit__(None, None, None)
