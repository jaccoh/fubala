"""Feedback notes posted at the spec gate reach the coder and the code review."""

from __future__ import annotations

from tests.headless_helpers import TakeInGW, _takein_wait_status, use_script_fake
from tests.test_coder_feedback_prompt import _coder_prompts

DECISION = "use the blue palette, not the green one"
PLAIN = "plain remark that is not a decision"
OLD = "feedback from before the spec was written"
HEADING = "## Coordinator decisions (binding)"


def _run(tmp_path, monkeypatch, *, pre_spec_feedback=False):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from tests.test_run_verify_tool import init_repo

    gw = TakeInGW(write_path="a.py", write_content="A = 1\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "gate.db"))
    client = TestClient(create_app(gateway=gw))
    client.__enter__()
    client.patch(
        "/api/v1/settings",
        json={
            "story_poll_interval": 0.05,
            "project_root": repo,
            "write_tools_enabled": True,
            "verify_command": "",
            "default_model": "echo/dev",
        },
    )
    sid = client.post(
        "/api/v1/stories", json={"title": "gate me", "execution": "headless"}
    ).json()["id"]
    if pre_spec_feedback:
        client.post(f"/api/v1/stories/{sid}/notes", json={"body": OLD, "as_feedback": True})
    client.post(f"/api/v1/stories/{sid}/queue")
    _takein_wait_status(client, sid, ("human_review", "failed"))
    r = client.post(f"/api/v1/stories/{sid}/notes", json={"body": DECISION, "as_feedback": True})
    note_id = r.json()["id"]
    client.post(f"/api/v1/stories/{sid}/notes", json={"body": PLAIN})
    client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
    final = _takein_wait_status(client, sid, ("human_review", "failed"), timeout=40.0)
    assert final["status"] == "human_review", final.get("error")
    return client, sid, gw, log, note_id


def _review_prompt(gw) -> str:
    for p in gw.prompts:
        if p.startswith("=== CODE REVIEW REQUEST"):
            return p
    raise AssertionError("no code review prompt")


def test_gate_feedback_reaches_coder_and_reviewer(tmp_path, monkeypatch):
    client, sid, gw, log, note_id = _run(tmp_path, monkeypatch)
    try:
        prompt = _coder_prompts(log)[0]
        assert HEADING in prompt
        assert DECISION in prompt
        assert prompt.index(HEADING) > prompt.index("## Spec to implement")
        assert PLAIN not in prompt.split(HEADING)[1].split("\n## ")[0]
        review = _review_prompt(gw)
        assert HEADING in review and DECISION in review
        assert "Any decision not implemented in the diff means REJECTED." in review
        notes = {n["id"]: n for n in client.get(f"/api/v1/stories/{sid}").json()["notes"]}
        assert notes[note_id]["as_feedback"] is True
        assert notes[note_id]["seen_by_coder"] is True
    finally:
        client.__exit__(None, None, None)


def test_plain_and_pre_spec_notes_are_not_binding(tmp_path, monkeypatch):
    client, sid, gw, log, _ = _run(tmp_path, monkeypatch, pre_spec_feedback=True)
    try:
        section = _coder_prompts(log)[0].split(HEADING)[1].split("\n## ")[0]
        assert OLD not in section
        assert PLAIN not in section
        assert DECISION in section
    finally:
        client.__exit__(None, None, None)
