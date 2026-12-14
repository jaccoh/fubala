"""`status=blocked` filters the story list over REST and MCP."""

import asyncio
import json

from sqlmodel import Session

from app import mcp_tools
from app.models import Story, StoryStatus


def test_blocked_filter(client, tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    res = client.post("/api/v1/projects", json={"name": "p", "root": str(root)})
    assert res.status_code in (200, 201), res.text
    pid = res.json()["id"]
    ids = {
        name: client.post("/api/v1/stories", json={"title": name, "project_id": pid}).json()["id"]
        for name in ("blocked", "failed", "backlog")
    }
    with Session(client.app.state.engine) as db:
        blocked = db.get(Story, ids["blocked"])
        blocked.status = StoryStatus.BLOCKED
        blocked.error = "dependency failed: dep"
        failed = db.get(Story, ids["failed"])
        failed.status = StoryStatus.FAILED
        failed.error = "boom"
        db.add(blocked)
        db.add(failed)
        db.commit()

    rest = client.get("/api/v1/stories", params={"status": "blocked", "project": pid})
    assert rest.status_code == 200, rest.text
    assert [s["id"] for s in rest.json()] == [ids["blocked"]]

    via_tool = json.loads(
        asyncio.run(mcp_tools.list_stories(status="blocked", project=pid, raw=True))
    )
    assert [s["id"] for s in via_tool] == [ids["blocked"]]
