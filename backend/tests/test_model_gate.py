"""Spec-gate model switching (story: switch coder model at the spec gate).

At the spec gate (human_review, no executed work) the operator can change
the coder model — via PATCH {model} or via `model` on the approve call. The
code gate (base_ref set) stays fully locked, external stories refuse model
changes, and MCP's story_action only forwards a non-empty model.
"""

import asyncio
import json
import time

import pytest
from headless_helpers import TakeInGW, cli_calls, use_script_fake

from app import mcp_tools as mcp
from app.models import Story


def _wait_for_status(client, story_id: str, want: tuple[str, ...], timeout: float = 30.0):
    deadline = time.time() + timeout
    current = client.get(f"/api/v1/stories/{story_id}").json()
    while time.time() < deadline:
        current = client.get(f"/api/v1/stories/{story_id}").json()
        if current["status"] in want:
            return current
        time.sleep(0.05)
    return current


def _events(story: dict, kind: str) -> list[dict]:
    return [json.loads(e["data"]) for e in story["events"] if e["kind"] == kind]


def _app(client):
    return client


# ---- (a) spec-gate PATCH {model}: 200 + coder runs on the new model ---------


def test_spec_gate_patch_model_runs_coder_on_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_execution import init_repo

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "a.db"))
    gateway = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app_local(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        added = client.post("/api/v1/providers/echo/models", json={"model_id": "alt"})
        assert added.status_code == 201, added.text
        story = client.post(
            "/api/v1/stories", json={"title": "feature X", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")

        assert current["model"] == "echo/dev"
        assert not cli_calls(log, "code")

        # the operator switches the coder model at the spec gate
        res = client.patch(
            f"/api/v1/stories/{story['id']}", json={"model": "echo/alt"}
        )
        assert res.status_code == 200, res.text
        assert res.json()["model"] == "echo/alt"
        # the routing-note convention: old -> new model on a note event
        # (events live on the detail endpoint, not on StoryOut)
        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        notes = _events(detail, "note")
        assert any(
            n.get("model_switch") and n.get("to") == "echo/alt" for n in notes
        ), notes

        # approving runs the coder on the switched model
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        _wait_for_status(client, story["id"], ("human_review", "failed", "done"))
        rows = cli_calls(log, "code")
        assert rows, "the fake CLI never ran a code round"
        assert all(r["model"] == "alt" for r in rows), rows


# ---- (b) code-gate PATCH {model}: 409 ----------------------------------------


def test_code_gate_patch_model_is_409(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_execution import init_repo

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "b.db"))
    gateway = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app_local(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        added = client.post("/api/v1/providers/echo/models", json={"model_id": "alt"})
        assert added.status_code == 201, added.text
        story = client.post(
            "/api/v1/stories", json={"title": "feature X", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")

        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review" and current["base_ref"], current

        first = cli_calls(log, "code")
        assert first and first[0]["model"] == "dev", first

        # the code gate is locked: a model PATCH 409s and changes nothing
        res = client.patch(f"/api/v1/stories/{story['id']}", json={"model": "echo/alt"})
        assert res.status_code == 409
        assert client.get(f"/api/v1/stories/{story['id']}").json()["model"] == "echo/dev"
        assert all(r["model"] != "alt" for r in cli_calls(log)), cli_calls(log)


# ---- (c) spec-gate approve with model: set before EXECUTING ------------------


def test_spec_gate_approve_with_model_runs_coder_on_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_execution import init_repo

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "c.db"))
    gateway = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app_local(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        added = client.post("/api/v1/providers/echo/models", json={"model_id": "alt"})
        assert added.status_code == 201, added.text
        story = client.post(
            "/api/v1/stories", json={"title": "feature X", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")

        assert current["model"] == "echo/dev"
        assert not cli_calls(log, "code")

        approved = client.post(
            f"/api/v1/stories/{story['id']}/approve",
            json={"by": "t", "model": "echo/alt"},
        )
        assert approved.status_code == 200, approved.text
        body = approved.json()
        assert body["status"] == "executing"
        assert body["model"] == "echo/alt", "model must be set before EXECUTING"
        # events live on the detail endpoint, not on StoryOut
        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        notes = _events(detail, "note")
        assert any(
            n.get("model_switch") and n.get("to") == "echo/alt" for n in notes
        ), notes

        _wait_for_status(client, story["id"], ("human_review", "failed", "done"))
        rows = cli_calls(log, "code")
        assert rows, "the fake CLI never ran a code round"
        assert all(r["model"] == "alt" for r in rows), rows


# ---- (d) code-gate approve with model: 409 -----------------------------------


@pytest.mark.usefixtures("stub_proof")
def test_code_gate_approve_with_model_is_409(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_execution import init_repo

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "d.db"))
    gateway = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app_local(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        added = client.post("/api/v1/providers/echo/models", json={"model_id": "alt"})
        assert added.status_code == 201, added.text
        story = client.post(
            "/api/v1/stories", json={"title": "feature X", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")

        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review" and current["base_ref"], current

        first = cli_calls(log, "code")
        assert first and first[0]["model"] == "dev", first

        # the model must be rejected, not silently applied
        res = client.post(
            f"/api/v1/stories/{story['id']}/approve",
            json={"by": "t", "model": "echo/alt"},
        )
        assert res.status_code == 409
        assert client.get(f"/api/v1/stories/{story['id']}").json()["model"] == "echo/dev"
        assert all(r["model"] != "alt" for r in cli_calls(log)), cli_calls(log)

        # the story still approves without the model key
        ok = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert ok.status_code == 200
        assert ok.json()["status"] == "done"


def _seed_columns(client, model, row_id: str, **columns) -> None:
    from app.db import session_scope

    with session_scope(client.app.state.engine) as db:
        row = db.get(model, row_id)
        for name, value in columns.items():
            setattr(row, name, value)
        db.add(row)


# ---- stored external rows cannot be approved ---------------------------------


def test_legacy_external_story_refuses_approve(client):
    """A stored external row must never reach the coder pipeline: approve
    409s and the status stays put."""
    story = client.post("/api/v1/stories", json={"title": "legacy"}).json()
    _seed_columns(client, Story, story["id"], execution="external", status="human_review")

    approve = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
    assert approve.status_code == 409, approve.text
    assert "legacy execution value" in approve.json()["detail"]
    assert client.get(f"/api/v1/stories/{story['id']}").json()["status"] == "human_review"


def test_unset_execution_story_still_approves(client):
    """The guard only blocks stored non-settable values; execution None approves."""
    story = client.post("/api/v1/stories", json={"title": "plain", "kind": "info"}).json()
    _seed_columns(
        client, Story, story["id"], execution=None, status="human_review", spec="## Goal\nx\n"
    )

    approve = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
    assert approve.status_code == 200, approve.text


# ---- (f) other fields stay locked; unknown model 400s ------------------------


def test_spec_gate_patch_other_fields_stay_locked(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_execution import init_repo

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "f.db"))
    gateway = TakeInGW()
    with TestClient(create_app_local(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        story = client.post("/api/v1/stories", json={"title": "feature X"}).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")
        # the default model is stamped on the story
        assert current["model"] == "echo/dev"

        # any other field at the spec gate stays a 409 (editable-status rule)
        assert client.patch(
            f"/api/v1/stories/{story['id']}", json={"title": "nope"}
        ).status_code == 409
        assert client.patch(
            f"/api/v1/stories/{story['id']}", json={"description": "nope"}
        ).status_code == 409
        # combined {model, title} is not a bare model switch either
        assert client.patch(
            f"/api/v1/stories/{story['id']}", json={"model": "zai-plan/glm-4.7", "title": "x"}
        ).status_code == 409

        # unknown model -> 400
        assert client.patch(
            f"/api/v1/stories/{story['id']}", json={"model": "nope/none"}
        ).status_code == 400
        # explicit null is NOT a bare switch: it stays 409 (no silent
        # fallback to the default model)
        assert client.patch(
            f"/api/v1/stories/{story['id']}", json={"model": None}
        ).status_code == 409

        # the story still switches cleanly afterwards
        res = client.patch(f"/api/v1/stories/{story['id']}", json={"model": "zai-plan/glm-4.7"})
        assert res.status_code == 200
        assert res.json()["model"] == "zai-plan/glm-4.7"


# ---- (e) MCP story_action approve: model forwarding --------------------------
# (direct-call mechanics copied from test_mcp_gate.py: monkeypatch mcp._post)


def _setup_post(monkeypatch, story: dict | None = None):
    captured = {}

    async def scripted_post(path, body):
        captured["path"] = path
        captured["body"] = body
        return story or {
            "id": "story-1",
            "title": "Gate me",
            "status": "human_review",
            "depends_on": [],
            "spec_version": 1,
            "model": "zai/glm-5.3",
            "skill": None,
            "execution": "headless",
            "execution_override": None,
            "claimed_by": None,
            "ai_verdict": "approve",
            "error": None,
            "description": "",
            "acceptance": "",
            "spec": None,
            "verify_result": None,
            "ai_review": None,
            "evidence": None,
            "events": [],
            "notes": [],
        }

    monkeypatch.setattr(mcp, "_post", scripted_post)
    return captured


def test_mcp_approve_without_model_sends_no_model_key(monkeypatch):
    captured = _setup_post(monkeypatch)
    out = asyncio.run(mcp.story_action("story-1", "approve"))
    assert "action failed" not in out
    assert captured["path"] == "/stories/story-1/approve"
    assert captured["body"] == {}


def test_mcp_approve_blank_model_sends_no_model_key(monkeypatch):
    """The rejected attempt's bug: an unconditional `model: ""` merge would
    collide with ApproveBody's `is not None` check and 400 every MCP approve."""
    captured = _setup_post(monkeypatch)
    out = asyncio.run(mcp.story_action("story-1", "approve", model="   "))
    assert "action failed" not in out
    assert captured["body"] == {}


def test_mcp_approve_forwards_model(monkeypatch):
    captured = _setup_post(monkeypatch)
    out = asyncio.run(mcp.story_action("story-1", "approve", model="echo/dev"))
    assert "action failed" not in out
    assert captured["body"] == {"model": "echo/dev"}


def test_mcp_approve_model_merges_with_override_verify(monkeypatch):
    captured = _setup_post(monkeypatch)
    out = asyncio.run(
        mcp.story_action(
            "story-1",
            "approve",
            override_verify=True,
            justification="accepted",
            model="echo/dev",
        )
    )
    assert "action failed" not in out
    assert captured["body"] == {
        "override_verify": True,
        "justification": "accepted",
        "model": "echo/dev",
    }


def test_mcp_approve_model_not_merged_for_other_actions(monkeypatch):
    """model is approve-only: reject/cancel bodies must stay untouched."""
    captured = _setup_post(monkeypatch)
    out = asyncio.run(
        mcp.story_action("story-1", "reject", reason="gripe", model="echo/dev")
    )
    assert "action failed" not in out
    assert captured["body"] == {"reason": "gripe"}


def test_mcp_approve_with_model_end_to_end(tmp_path, monkeypatch):
    """Full path: MCP tool -> HTTP API -> model set at the spec gate before
    EXECUTING; and without model the approve behaves exactly as before."""
    from fastapi.testclient import TestClient
    from test_execution import init_repo

    import app.mcp_tools as mcp_mod

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "e2e.db"))
    gateway = TakeInGW()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app_local(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": str(repo),
                "write_tools_enabled": True,
                "max_tool_calls": 8,
                "default_model": "echo/dev",
            },
        )
        added = client.post("/api/v1/providers/echo/models", json={"model_id": "alt"})
        assert added.status_code == 201, added.text
        story = client.post(
            "/api/v1/stories", json={"title": "feature X", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        current = _wait_for_status(client, story["id"], ("human_review", "failed"))
        assert current["status"] == "human_review", current.get("error")

        assert current["model"] == "echo/dev"
        assert not cli_calls(log, "code")

        mcp_mod.bind_app(client.app)
        out = asyncio.run(
            mcp_mod.story_action(story["id"], "approve", model="echo/alt")
        )
        assert "action failed" not in out, out

        body = client.get(f"/api/v1/stories/{story['id']}").json()
        assert body["model"] == "echo/alt"
        notes = _events(body, "note")
        assert any(n.get("model_switch") for n in notes), notes

        _wait_for_status(client, story["id"], ("human_review", "failed", "done"))
        rows = cli_calls(log, "code")
        assert rows, "the fake CLI never ran a code round"
        assert all(r["model"] == "alt" for r in rows), rows


# ---- shared app factory (backend/tests imports are package-relative) ---------


def create_app_local(gateway):
    from app.main import create_app

    return create_app(gateway=gateway)
