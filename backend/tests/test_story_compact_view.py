"""GET /stories/{id}?view=compact and the MCP get_story default: a gate view
under 20 kB for a story with a 2 MB diff and 500 events; view=full (and no
view) keep today's body."""

from __future__ import annotations

import asyncio
import json

from sqlmodel import Session

from app import mcp_tools as mcp
from app.models import Story, StoryEvent

LIMIT = 20_000
FIELDS = {
    "merged", "merged_sha", "merged_branch", "approved_sha", "no_code_reason", "discard_reason",
    "merged_state",
    "id", "title", "project_id", "project", "status", "stage", "priority", "kind",
    "depends_on", "error", "fail_kind", "freeze_reason", "pr_url", "verify", "ai_verdict",
    "ai_review", "ai_review_truncated", "diffstat", "events", "tasks", "description",
    "description_truncated", "spec", "spec_truncated", "coordinator_lines", "coder_note",
    "discards", "decisions",
}
VERIFY_FIELDS = {
    "passed", "applicable", "passed_count", "failed_count", "skipped_count",
    "exit_code", "output_tail", "reused", "ran_at", "base",
}


def _big_diff() -> tuple[str, list[dict]]:
    """~2 MB unified diff over 4 files with known +/- counts."""
    parts: list[str] = []
    expected: list[dict] = []
    for i in range(4):
        path = f"pkg/mod_{i}.py"
        added, removed = 9000 + i, 1000 + i
        parts += [
            f"diff --git a/{path} b/{path}",
            "index 1111111..2222222 100644",
            f"--- a/{path}",
            f"+++ b/{path}",
            "@@ -1,1 +1,1 @@",
        ]
        parts += [f"+PATCHLINE added {i} " + "x" * 40 for _ in range(added)]
        parts += [f"-PATCHLINE removed {i} " + "y" * 40 for _ in range(removed)]
        expected.append({"path": path, "added": added, "removed": removed})
    diff = "\n".join(parts) + "\n"
    assert len(diff) >= 2_000_000
    return diff, expected


def _fixture_story(client) -> tuple[str, list[dict]]:
    project = client.post(
        "/api/v1/projects", json={"name": "compact-proj", "root": "/tmp"}
    ).json()
    story = client.post(
        "/api/v1/stories",
        json={"title": "big one", "project_id": project["id"]},
    ).json()
    sid = story["id"]
    diff, expected = _big_diff()
    output = "\n".join(f"line {n}" for n in range(200)) + "\n173 passed in 9.99s\n"
    with Session(client.app.state.engine) as db:
        row = db.get(Story, sid)
        row.description = "d" * 9000
        row.spec = "s" * 9000
        row.ai_review = "r" * 5000
        row.ai_verdict = "approved"
        row.evidence = json.dumps({"code_diff": diff, "verify": None, "summary": None})
        row.verify_result = json.dumps(
            {
                "passed": True,
                "command": "pytest -q",
                "attempts": 1,
                "exit_code": 0,
                "output": output,
                "counts": {"lanes": [{"passed": 173}], "totals": {"passed": 173}, "ran": 173},
            }
        )
        db.add(row)
        for n in range(500):
            db.add(
                StoryEvent(
                    story_id=sid,
                    kind="tool_result",
                    data=json.dumps({"n": n, "text": "z" * 2000}),
                )
            )
        db.commit()
    return sid, expected


def _mcp_via(client, monkeypatch) -> None:
    async def get(path):
        resp = client.get("/api/v1" + path)
        assert resp.status_code == 200, resp.text
        return resp.json()

    monkeypatch.setattr(mcp, "_get", get)


def test_compact_view_is_small_and_complete(client, monkeypatch):
    sid, expected = _fixture_story(client)
    resp = client.get(f"/api/v1/stories/{sid}?view=compact")
    assert resp.status_code == 200
    assert len(resp.content) < LIMIT, len(resp.content)
    body = resp.json()
    assert set(body) == FIELDS
    assert set(body["verify"]) == VERIFY_FIELDS
    assert body["project"] == "compact-proj"
    assert body["verify"]["passed"] is True
    assert body["verify"]["passed_count"] == 173
    assert body["verify"]["failed_count"] == 0
    assert body["verify"]["exit_code"] == 0
    assert len(body["verify"]["output_tail"].splitlines()) == 30
    assert len(body["spec"]) == 4000 and body["spec_truncated"] is True
    assert len(body["description"]) == 4000 and body["description_truncated"] is True
    assert len(body["ai_review"]) == 1500 and body["ai_review_truncated"] is True
    assert body["diffstat"] == expected
    assert "PATCHLINE" not in json.dumps(body["diffstat"])
    assert "PATCHLINE" not in resp.text
    assert len(body["events"]) == 10
    assert '"n": 499' in body["events"][-1]["summary"]
    for e in body["events"]:
        assert set(e) == {"kind", "created_at", "summary"}
        assert len(e["summary"]) <= 160 and "\n" not in e["summary"]

    _mcp_via(client, monkeypatch)
    raw = asyncio.run(mcp.get_story(sid, raw=True))
    assert len(raw.encode()) < LIMIT
    assert json.loads(raw) == body
    text = asyncio.run(mcp.get_story(sid))
    assert len(text.encode()) < LIMIT
    for marker in ("## Verify", "## Review", "## Diffstat", "## Events", "pkg/mod_0.py"):
        assert marker in text
    assert "PATCHLINE" not in text


def test_compact_view_and_mcp_show_a_reused_verify(client, monkeypatch):
    sid, _ = _fixture_story(client)
    _mcp_via(client, monkeypatch)
    body = client.get(f"/api/v1/stories/{sid}?view=compact").json()
    assert body["verify"]["reused"] is False and body["verify"]["ran_at"] is None
    assert "reused:" not in asyncio.run(mcp.get_story(sid))

    ran_at = "2026-12-22T14:45:00Z"
    with Session(client.app.state.engine) as db:
        row = db.get(Story, sid)
        stored = json.loads(row.verify_result)
        row.verify_result = json.dumps({**stored, "reused": True, "ran_at": ran_at})
        db.add(row)
        db.commit()
    body = client.get(f"/api/v1/stories/{sid}?view=compact").json()
    assert body["verify"]["reused"] is True and body["verify"]["ran_at"] == ran_at
    assert f"reused: in-round suite of {ran_at}" in asyncio.run(mcp.get_story(sid))
    assert body["verify"]["base"] is None

    with Session(client.app.state.engine) as db:
        row = db.get(Story, sid)
        row.verify_result = json.dumps({**json.loads(row.verify_result), "base": "abc123"})
        db.add(row)
        db.commit()
    body = client.get(f"/api/v1/stories/{sid}?view=compact").json()
    assert body["verify"]["base"] == "abc123"
    text = asyncio.run(mcp.get_story(sid))
    assert f"reused: in-round suite of {ran_at} on base abc123" in text


def test_full_view_is_unchanged(client, monkeypatch):
    sid, _ = _fixture_story(client)
    default = client.get(f"/api/v1/stories/{sid}")
    full = client.get(f"/api/v1/stories/{sid}?view=full")
    assert default.status_code == full.status_code == 200
    assert default.json() == full.json()
    body = default.json()
    assert len(body["events"]) == 501  # created + 500
    assert "notes" in body and "code_diff" in body and "verify_result" in body
    assert client.get(f"/api/v1/stories/{sid}?view=bogus").status_code == 422

    _mcp_via(client, monkeypatch)
    assert json.loads(asyncio.run(mcp.get_story(sid, view="full", raw=True))) == body
