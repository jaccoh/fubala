"""A deliberate fail in the code stage is corrected with a feedback note plus
retry: spec, spec_version, base_ref and the branch are kept, and the note
reaches the next coder run and the code review as a binding decision.

Found 21 Nov 2026 on ems story 47b9be70: a description edit plus retry left
the coder with the unchanged spec, and re-spec threw the finished work away.
"""

from __future__ import annotations

import os
import subprocess

import pytest
from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    _takein_wait_status,
    install_fake_claude,
    use_script_fake,
)
from test_coder_feedback_prompt import _coder_prompts
from test_execution import init_repo
from test_mcp_http import call_raw

from app import mcp_tools
from app.main import create_app
from app.runner import BINDING_NOTES_PRECEDENCE

DECISION = "step 9: the Activity text is 'Battery: kept idle', not 'kept holding'"
DO_NOT_REJECT = (
    "Code that follows a decision where it differs from the spec is correct; "
    "do not reject it for that."
)


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)


@pytest.mark.parametrize("stage", ["queued", "executing"])
def test_feedback_note_plus_retry_keeps_spec_and_branch(tmp_path, monkeypatch, stage):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "csfr.db"))
    gw = TakeInGW(write_path="a.py", write_content="A = 1\n")
    # round one fails on purpose (the fake's FUBALA_FAIL block); the rounds
    # after the retry run through the `script` fake, which logs their prompts
    failbin = install_fake_claude(tmp_path, "failblock")
    monkeypatch.setenv("PATH", f"{failbin}{os.pathsep}{os.environ.get('PATH', '')}")
    with TestClient(create_app(gateway=gw)) as client:
        client.patch("/api/v1/settings", json={
            "story_poll_interval": 0.05,
            "project_root": repo,
            "write_tools_enabled": True,
            "verify_command": "",
            "default_model": "echo/dev",
        })
        sid = client.post(
            "/api/v1/stories", json={"title": "fail then decide", "execution": "headless"}
        ).json()["id"]
        client.post(f"/api/v1/stories/{sid}/queue")
        cur = _takein_wait_status(client, sid, ("human_review", "failed"))
        assert cur["status"] == "human_review", cur.get("error")

        # a story that is not failed, backlog or queued cannot be retried
        r = client.post(f"/api/v1/stories/{sid}/retry", json={"stage": stage})
        assert r.status_code == 409, r.text

        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        failed = _takein_wait_status(client, sid, ("human_review", "failed", "done"))
        assert failed["status"] == "failed", failed
        assert failed["fail_kind"] == "deliberate", failed
        assert failed["base_ref"], failed
        branch = f"fubala/{sid}"
        fail_head = _git(repo, "rev-parse", branch).stdout.strip()
        assert fail_head, "the story branch is gone after the deliberate fail"

        log = use_script_fake(tmp_path, monkeypatch, gw)
        r = client.post(
            f"/api/v1/stories/{sid}/notes",
            json={"body": DECISION, "author": "coordinator", "as_feedback": True},
        )
        assert r.status_code == 201, r.text
        r = client.post(
            f"/api/v1/stories/{sid}/retry", json={"stage": stage, "by": "coordinator"}
        )
        assert r.status_code == 200, r.text
        final = _takein_wait_status(client, sid, ("human_review", "failed", "done"), 40.0)
        assert final["status"] == "human_review", final.get("error")

        for key in ("spec", "spec_version", "base_ref"):
            assert final[key] == failed[key], key
        final_head = _git(repo, "rev-parse", branch).stdout.strip()
        assert final_head and final_head != fail_head
        assert _git(repo, "merge-base", "--is-ancestor", fail_head, final_head).returncode == 0

        prompts = _coder_prompts(log)
        assert prompts, "no code round reached the script fake after the retry"
        assert DECISION in prompts[0], prompts[0]
        assert BINDING_NOTES_PRECEDENCE in prompts[0]

        reviews = [p for p in gw.prompts if p.startswith("=== CODE REVIEW REQUEST")]
        assert reviews, "no code review prompt"
        for text in (DECISION, BINDING_NOTES_PRECEDENCE, DO_NOT_REJECT):
            assert text in reviews[-1], text


def test_mcp_add_story_note_marks_the_note_as_feedback(client):
    sid = client.post("/api/v1/stories", json={"title": "note me"}).json()["id"]
    note = call_raw(
        client, "add_story_note", {"story_id": sid, "body": DECISION, "as_feedback": True}
    )
    plain = call_raw(client, "add_story_note", {"story_id": sid, "body": "plain"})
    notes = {n["id"]: n for n in client.get(f"/api/v1/stories/{sid}").json()["notes"]}
    assert notes[note["id"]]["as_feedback"] is True
    assert notes[plain["id"]]["as_feedback"] is False


def test_both_tool_docstrings_name_as_feedback():
    for tool in (mcp_tools.add_story_note, mcp_tools.retry_story):
        assert "as_feedback" in (tool.__doc__ or ""), tool.__name__
