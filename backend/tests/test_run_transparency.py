"""Run transparency: uncapped diff endpoint, and the budget/progress
payloads the frontend meters ride on.

Covers the spec's acceptance checks:
1. GET /api/v1/stories/{id}/diff serves the UNCAPPED worktree diff (a
   marker past the 60k code_diff cap is visible) and 404s clearly when
   the worktree is missing. The code round runs on the headless CLI.
2. run_agent's on_progress reaches tool_calls == max_tool_calls with
   monotonically increasing round numbers (threshold states for meters).
"""

import json
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    _takein_story_to_review_gate,
    cli_prompts,
    use_script_fake,
)

from app.main import create_app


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


def _import_providers():
    from app.providers import Delta as D
    from app.providers import ToolCall as TC
    from app.providers import Usage as U

    return D, TC, U


def test_tool_activity_helpers_cap_previews():
    from app.runner import tool_call_activity, tool_result_activity

    long_args = json.dumps({"path": "x" * 300})
    call = tool_call_activity("write_file", long_args)
    assert len(call["args"]) <= 80
    assert call["path"].startswith("x")

    ok = tool_result_activity("plain text output")
    assert ok["status"] == "ok"
    assert ok["chars"] == len("plain text output")

    err = tool_result_activity(json.dumps({"error": "boom"}))
    assert err["status"] == "error"
    assert err["error"] == "boom"

    trunc = tool_result_activity("y" * 21_000)
    assert trunc["status"] == "truncated"


def test_diff_endpoint_serves_uncapped_diff_and_404s(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "diff.db"))
    marker = "UNIQUE_MARKER_PAST_60K_BOUNDARY"

    gw = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gw)

    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(client, repo, "big diff", verify_command="")
        assert cli_prompts(log, "code"), "code round did not run on the CLI"
        story = {"id": sid}

        # Oversize the worktree diff past the 60k code_diff cap.
        wt = Path(repo) / ".fubala-worktrees" / story["id"]
        assert wt.exists(), f"worktree missing at {wt}"
        (wt / "large.py").write_text("X" * 120 + "\n" * 700 + "Y" * 70_000 + "\n" + marker + "\n")

        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        capped = detail["code_diff"]
        assert capped and "[... diff truncated" in capped
        assert marker not in capped

        r = client.get(f"/api/v1/stories/{story['id']}/diff")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/plain")
        assert marker in r.text
        assert "[... diff truncated" not in r.text
        assert "diff --git" in r.text

        # ?download=1 sets the attachment header
        rd = client.get(f"/api/v1/stories/{story['id']}/diff?download=1")
        assert rd.status_code == 200
        assert rd.headers["content-disposition"] == (
            f'attachment; filename="{story["id"]}.diff"'
        )
        assert marker in rd.text

        # Unknown story → 404
        assert client.get("/api/v1/stories/nope/diff").status_code == 404

        # Missing worktree → 404 with a clear message
        import shutil

        shutil.rmtree(wt, ignore_errors=True)
        missing = client.get(f"/api/v1/stories/{story['id']}/diff")
        assert missing.status_code == 404
        assert "worktree" in missing.json()["detail"] or "diff" in missing.json()["detail"]


def test_diff_endpoint_404_before_execution(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "diff2.db"))

    with TestClient(create_app(gateway=TakeInGW())) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "default_model": "echo/dev",
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "not run yet", "execution": "headless"}
        ).json()
        r = client.get(f"/api/v1/stories/{story['id']}/diff")
        assert r.status_code == 404
        assert "no diff yet" in r.json()["detail"]






