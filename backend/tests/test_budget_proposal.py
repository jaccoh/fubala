"""Spec stage proposes a per-story coder tool budget (FUBALA_BUDGET line)."""

import json
import time

from sqlmodel import Session, select
from test_deliverable_guard import (
    VALID_SPEC,
    ScriptedGateway,
    _app_with,
    _close_clients,  # noqa: F401 - autouse: stops the app _app_with started
    _open_clients,
    _usage,
    wait_for_status,
)

from app.models import StoryEvent

REVIEW = {"deltas": ["approved\n\nVERDICT: APPROVED"], "usage": _usage(50)}
BUDGET_80 = "FUBALA_BUDGET: 80 reason: moves twelve test files\n"


def _setup(tmp_path, monkeypatch, name, *specs):
    rounds = []
    for spec in specs:
        rounds += [{"deltas": [spec], "usage": _usage(400)}, REVIEW]
    client = _app_with(ScriptedGateway(rounds), monkeypatch, tmp_path, name)
    root = tmp_path / f"{name}-root"
    root.mkdir()
    res = client.post("/api/v1/projects", json={"name": name, "root": str(root)})
    assert res.status_code in (200, 201), res.text
    client.patch("/api/v1/settings", json={"write_tools_enabled": True})
    return client, res.json()["id"]


def _file(client, pid, **extra):
    res = client.post(
        "/api/v1/stories",
        json={"title": "T", "project_id": pid, "tier": 1, "tier_reason": "small", **extra},
    )
    assert res.status_code == 201, res.text
    sid = res.json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    return sid


def _notes(client, sid):
    with Session(client.app.state.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == "note")
        ).all()
        return [json.loads(r.data) for r in rows]


def _budget_notes(client, sid):
    return [n for n in _notes(client, sid) if n.get("source") == "spec proposal"]


def test_proposal_is_stored_stripped_and_applied(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "store", BUDGET_80 + VALID_SPEC)
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "human_review")
    assert story["proposed_max_tool_calls"] == 80
    assert story["proposed_max_tool_calls_reason"] == "moves twelve test files"
    assert story["max_tool_calls"] is None
    assert "## Goal" in story["spec"] and "FUBALA_BUDGET" not in story["spec"]
    res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "local"})
    assert res.status_code == 200, res.text
    assert res.json()["max_tool_calls"] == 80
    assert _budget_notes(client, sid) == [
        {
            "max_tool_calls": True,
            "from": None,
            "to": 80,
            "source": "spec proposal",
            "reason": "moves twelve test files",
        }
    ]


def test_explicit_approve_wins_over_proposal(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "explicit", BUDGET_80 + VALID_SPEC)
    sid = _file(client, pid)
    wait_for_status(client, sid, "human_review")
    res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "local", "max_tool_calls": 120})
    assert res.status_code == 200, res.text
    assert res.json()["max_tool_calls"] == 120
    assert _budget_notes(client, sid) == []
    assert any(n.get("max_tool_calls") and n.get("to") == 120 for n in _notes(client, sid))


def test_no_line_keeps_app_default_and_writes_no_note(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "none", VALID_SPEC)
    sid = _file(client, pid)
    story = wait_for_status(client, sid, "human_review")
    assert story["proposed_max_tool_calls"] is None
    res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "local"})
    assert res.status_code == 200, res.text
    assert res.json()["max_tool_calls"] is None
    assert not any("max_tool_calls" in n or "source" in n for n in _notes(client, sid))


def test_out_of_range_proposal_is_ignored_with_note(tmp_path, monkeypatch):
    for value in (0, 200):
        name = f"range{value}"
        spec = f"FUBALA_BUDGET: {value} reason: huge\n" + VALID_SPEC
        client, pid = _setup(tmp_path, monkeypatch, name, spec)
        sid = _file(client, pid)
        story = wait_for_status(client, sid, "human_review")
        assert story["proposed_max_tool_calls"] is None
        assert story["proposed_max_tool_calls_reason"] is None
        assert "FUBALA_BUDGET" not in story["spec"]
        notes = [n for n in _notes(client, sid) if "budget proposal ignored" in n.get("reason", "")]
        assert len(notes) == 1 and f"FUBALA_BUDGET: {value}" in notes[0]["reason"]
        assert notes[0]["by"] == "fubala"
        # on Postgres both apps share one schema: stop this one before the next story is filed
        _open_clients.remove(client)
        client.__exit__(None, None, None)


def test_respec_without_line_clears_old_proposal(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "respec", BUDGET_80 + VALID_SPEC, VALID_SPEC)
    sid = _file(client, pid)
    assert wait_for_status(client, sid, "human_review")["proposed_max_tool_calls"] == 80
    res = client.post(f"/api/v1/stories/{sid}/reject", json={"reason": "redo it"})
    assert res.status_code == 200, res.text
    deadline = time.time() + 30
    story = client.get(f"/api/v1/stories/{sid}").json()
    while time.time() < deadline and not (
        story["status"] == "human_review" and story["spec_version"] >= 2
    ):
        time.sleep(0.05)
        story = client.get(f"/api/v1/stories/{sid}").json()
    assert story["status"] == "human_review" and story["spec_version"] >= 2, story["status"]
    assert story["proposed_max_tool_calls"] is None
    assert story["proposed_max_tool_calls_reason"] is None


def test_existing_budget_wins_over_proposal(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "existing", BUDGET_80 + VALID_SPEC)
    sid = _file(client, pid, max_tool_calls=60)
    story = wait_for_status(client, sid, "human_review")
    assert (story["max_tool_calls"], story["proposed_max_tool_calls"]) == (60, 80)
    res = client.post(f"/api/v1/stories/{sid}/approve", json={"by": "local"})
    assert res.status_code == 200, res.text
    assert res.json()["max_tool_calls"] == 60
    assert _budget_notes(client, sid) == [
        {"source": "spec proposal", "applied": False, "reason": "budget already set"}
    ]


def test_auto_gate_applies_proposal(tmp_path, monkeypatch):
    client, pid = _setup(tmp_path, monkeypatch, "auto", BUDGET_80 + VALID_SPEC)
    sid = _file(client, pid, gate_spec="auto")
    deadline = time.time() + 30
    while time.time() < deadline and not _budget_notes(client, sid):
        time.sleep(0.05)
    assert _budget_notes(client, sid) == [
        {
            "max_tool_calls": True,
            "from": None,
            "to": 80,
            "source": "spec proposal",
            "reason": "moves twelve test files",
        }
    ]
    assert client.get(f"/api/v1/stories/{sid}").json()["max_tool_calls"] == 80
