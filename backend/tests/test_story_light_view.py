"""GET /stories?view=light, the light SSE story event, the memory watcher and
the arena setting of the image."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from sqlmodel import Session
from test_story_list_light import count_statements

from app import memwatch
from app.events import bus
from app.models import Project, Story, StoryEvent, StoryStatus, utcnow
from app.runner import story_payload
from app.schemas import HEAVY_KEYS, StoryLightOut, StoryOut

LONG = "lange review tekst " * 500
# statements per list call on _mixed_board, measured before the views shared helpers
MAX_FULL_STATEMENTS = 15
MAX_LIGHT_STATEMENTS = 12
MAX_LIGHT_WAITING_STATEMENTS = 6


def _stop_scheduler(client) -> None:
    # its polling would add statements and pick up the queued stories
    client.portal.call(client.app.state.story_runner.stop)


def _story(**fields) -> Story:
    fields.setdefault("id", uuid.uuid4().hex)
    fields.setdefault("title", "A story title of the usual length, about seventy characters long")
    for key in ("description", "acceptance", "spec", "ai_review", "coder_note"):
        fields.setdefault(key, LONG)
    fields.setdefault("spec_history", json.dumps([{"version": 1, "reason": LONG}]))
    fields.setdefault("verify_result", json.dumps({"passed": True, "output": LONG}))
    return Story(**fields)


def _add(client, *rows) -> list[str]:
    with Session(client.app.state.engine) as db:
        db.add_all(rows)
        db.commit()
        return [row.id for row in rows]


def test_3000_stories_stay_under_3_mb(client):
    _stop_scheduler(client)
    _add(client, Project(id="p" * 32, name="big", root="/nonexistent/big"))
    with Session(client.app.state.engine) as db:
        for i in range(3000):
            db.add(
                Story(
                    id=uuid.uuid4().hex,
                    title=f"{i} A story title of the usual length, about seventy characters long",
                    status=StoryStatus.FAILED if i % 10 == 0 else StoryStatus.DONE,
                    project_id="p" * 32,
                    epic_id=uuid.uuid4().hex,
                    model="claude-max/claude-sonnet",
                    skill="medium",
                    created_by="coordinator",
                    filed_by="coordinator",
                    base_ref=uuid.uuid4().hex,
                    merged=True,
                    merged_sha=uuid.uuid4().hex,
                    merged_branch="main",
                    ai_verdict="approve",
                    ai_review=LONG,
                    error="x" * 2000 if i % 10 == 0 else None,
                )
            )
        db.commit()

    res = client.get("/api/v1/stories?view=light")

    assert res.status_code == 200
    assert len(res.json()) == 3000
    assert len(res.content) < 3_000_000


def _mixed_board(client) -> None:
    now = utcnow()
    _add(
        client,
        Project(id="proj", name="proj", root="/nonexistent/proj", executor="headless"),
        _story(id="done", status=StoryStatus.DONE, project_id="proj", merged=True,
               merged_sha="abc", merged_branch="main", landed_sha="abc"),
        _story(id="failed", status=StoryStatus.FAILED, error="e" * 1000,
               fail_kind="deliberate"),
        _story(id="q-old", status=StoryStatus.QUEUED, execution="internal",
               depends_on='["done"]', queued_at=now - timedelta(minutes=5)),
        _story(id="q-new", status=StoryStatus.QUEUED, execution="internal",
               queued_at=now),
        _story(id="q-blocked", status=StoryStatus.QUEUED, execution="internal",
               depends_on='["failed"]'),
        _story(id="q-missing", status=StoryStatus.QUEUED, execution="internal",
               depends_on='["nope"]'),
        _story(id="running", status=StoryStatus.EXECUTING, project_id="proj",
               claimed_by="x", claimed_at=now, base_ref="abc"),
        _story(id="waiting", status=StoryStatus.WAITING, wait_reason="later",
               wait_until=now + timedelta(days=1)),
    )


@pytest.mark.parametrize("query", ["view=light", "view=light&status=queued"])
def test_light_call_reads_no_heavy_column(client, query):
    _stop_scheduler(client)
    _mixed_board(client)
    heavy = re.compile(rf"stories\.({'|'.join((*HEAVY_KEYS, 'evidence'))})\b")

    with count_statements(client.app.state.engine) as statements:
        res = client.get(f"/api/v1/stories?{query}")

    assert res.status_code == 200
    assert any("stories." in s for s in statements)
    assert [s for s in statements if heavy.search(s)] == []


def test_light_statement_count_does_not_grow(client):
    _stop_scheduler(client)
    _mixed_board(client)
    with count_statements(client.app.state.engine) as few:
        client.get("/api/v1/stories?view=light")
    for i in range(20):
        _add(
            client,
            Project(id=f"p{i}", name=f"p{i}", root=f"/nonexistent/p{i}"),
            _story(project_id=f"p{i}", status=StoryStatus.QUEUED, depends_on='["done"]'),
            _story(project_id=f"p{i}", status=StoryStatus.EXECUTING),
        )

    with count_statements(client.app.state.engine) as many:
        res = client.get("/api/v1/stories?view=light")

    assert len(res.json()) == 48
    assert len(many) == len(few)


@pytest.mark.parametrize(
    "query, limit",
    [
        ("view=full", MAX_FULL_STATEMENTS),
        ("view=light", MAX_LIGHT_STATEMENTS),
        ("view=light&status=waiting", MAX_LIGHT_WAITING_STATEMENTS),
    ],
)
def test_list_statement_count_stays_at_the_baseline(client, query, limit):
    _stop_scheduler(client)
    _mixed_board(client)
    client.get(f"/api/v1/stories?{query}")

    with count_statements(client.app.state.engine) as statements:
        res = client.get(f"/api/v1/stories?{query}")

    assert res.status_code == 200
    assert len(statements) <= limit


def test_queue_position_and_running_tools_match_the_full_list(client):
    _stop_scheduler(client)
    _mixed_board(client)
    _add(
        client,
        *(
            StoryEvent(story_id="running", kind=kind, data=json.dumps({"call_id": call_id}))
            for kind, call_id in (
                ("tool_started", "closed"),
                ("tool_started", "open"),
                ("tool_finished", "closed"),
            )
        ),
    )

    full = {r["id"]: r for r in client.get("/api/v1/stories").json()}
    light = {r["id"]: r for r in client.get("/api/v1/stories?view=light").json()}

    assert full["q-old"]["queue_position"] == light["q-old"]["queue_position"] == 1
    assert light["q-old"]["waiting_behind"] == full["q-old"]["waiting_behind"]
    assert light["running"]["running_tools"] == full["running"]["running_tools"]
    assert [t["call_id"] for t in light["running"]["running_tools"]] == ["open"]


@pytest.mark.parametrize("query", ["", "status=waiting", "project=proj", "merged=yes"])
def test_light_rows_match_the_full_list(client, query):
    _stop_scheduler(client)
    _mixed_board(client)

    full = client.get(f"/api/v1/stories?{query}").json()
    light = client.get(f"/api/v1/stories?view=light&{query}").json()

    assert [r["id"] for r in light] == [r["id"] for r in full]
    assert light
    for row, whole in zip(light, full, strict=True):
        assert "depends_on" in row
        assert not set(row) - set(StoryLightOut.model_fields)
        for key in StoryLightOut.model_fields:
            expected = whole[key]
            if key == "error" and expected:
                expected = expected[:300]
            if expected is None or (key == "running_tools" and not expected):
                assert key not in row, (row["id"], key)
            else:
                assert row[key] == expected, (row["id"], key)
    if not query:
        by_id = {r["id"]: r for r in light}
        assert by_id["q-old"]["queue_position"] == 1
        assert by_id["q-new"]["queue_position"] == 2
        assert "queue_position" not in by_id["q-blocked"]
        assert "queue_position" not in by_id["q-missing"]
        assert by_id["running"]["execution"] == "headless"
        assert len(by_id["failed"]["error"]) == 300


def test_full_list_is_unchanged_and_unknown_view_refused(client):
    _stop_scheduler(client)
    _mixed_board(client)

    rows = client.get("/api/v1/stories").json()

    assert rows == client.get("/api/v1/stories?view=full").json()
    assert all(set(row) == set(StoryOut.model_fields) for row in rows)
    assert client.get("/api/v1/stories?view=compact").status_code == 422


def test_story_event_is_light_and_leaves_the_payload_alone():
    now = utcnow()
    payload = story_payload(_story(error="e" * 1000, created_at=now, updated_at=now))
    data = {"story": payload}
    before = copy.deepcopy(data)

    async def publish() -> str:
        queue = await bus.subscribe()
        try:
            bus.publish("story", data)
            return queue.get_nowait()
        finally:
            bus.unsubscribe(queue)

    message = asyncio.run(publish())
    story = json.loads(message)["data"]["story"]

    assert not set(story) & set(HEAVY_KEYS)
    assert story["error"] == "e" * 300
    assert data == before
    assert len(message) < 5000 < len(json.dumps(data))


def _memory_files(tmp_path: Path, rss_kb: int, limit: str) -> tuple[Path, Path]:
    status, maximum = tmp_path / "status", tmp_path / "memory.max"
    status.write_text(f"Name:\tpython\nVmRSS:\t{rss_kb} kB\n")
    maximum.write_text(f"{limit}\n")
    return status, maximum


def test_memwatch_warns_once_per_hour_above_60_percent(tmp_path, caplog):
    files = _memory_files(tmp_path, 700 * 1024, str(1024**3))
    with caplog.at_level(logging.WARNING, logger="app.memwatch"):
        first = memwatch.check_memory(None, 10.0, *files)
        again = memwatch.check_memory(first, 10.0 + 3599, *files)
        assert len(caplog.records) == 1
        assert memwatch.check_memory(again, 10.0 + 3600, *files) == 3610.0

    assert caplog.records[0].getMessage() == (
        "memory high: RSS 700 MB of the 1024 MB cgroup limit (68%)"
    )
    assert len(caplog.records) == 2


@pytest.mark.parametrize(
    "rss_kb, limit", [(100, str(1024**3)), (700 * 1024, "max")]
)
def test_memwatch_is_silent_below_the_line_and_without_limit(tmp_path, caplog, rss_kb, limit):
    files = _memory_files(tmp_path, rss_kb, limit)
    assert memwatch.check_memory(None, 0.0, *files) is None
    assert caplog.records == []


def test_memwatch_is_silent_for_missing_files(tmp_path, caplog):
    status, maximum = _memory_files(tmp_path, 700 * 1024, "1000")
    missing = tmp_path / "missing"
    assert memwatch.check_memory(None, 0.0, missing, maximum) is None
    assert memwatch.check_memory(None, 0.0, status, missing) is None
    assert caplog.records == []


def test_runtime_image_limits_malloc_arenas():
    text = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text()
    runtime = text.split(" AS runtime\n", 1)[1].split("\nFROM ", 1)[0]
    assert re.search(r"^ENV MALLOC_ARENA_MAX=2$", runtime, re.M)


def test_mcp_list_stories_light(monkeypatch):
    from app import mcp_tools

    seen: list[str] = []

    async def fake_get(path):
        seen.append(path)
        return [{"id": "s1"}]

    monkeypatch.setattr(mcp_tools, "_get", fake_get)

    out = asyncio.run(mcp_tools.list_stories(light=True))

    assert seen == ["/stories?view=light"]
    assert json.loads(out) == [{"id": "s1"}]
