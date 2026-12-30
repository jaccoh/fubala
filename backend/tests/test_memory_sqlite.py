"""On SQLite the app boots and every memory route answers 501."""

import time

import pytest
from sqlalchemy import inspect
from sqlmodel import SQLModel

pytestmark = pytest.mark.sqlite_only

MESSAGE = "Memory needs Postgres; this Fubala runs on SQLite."


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/facts", {}),
        ("GET", "/facts/m-000000000000", None),
        ("POST", "/facts/m-000000000000/state", {}),
        ("POST", "/search", {"phrasings": ["anything"]}),
        ("POST", "/contradictions/c-000000000000", {}),
        ("GET", "/pack", None),
        ("GET", "/export", None),
        ("GET", "/changes", None),
        ("POST", "/migrate-brief", {}),
        ("GET", "/owner-rules", None),
        ("POST", "/owner-rules/accept", {}),
    ],
)
def test_memory_routes_answer_501(client, method, path, body):
    res = client.request(method, "/api/v1/memory" + path, json=body)
    assert (res.status_code, res.json()) == (501, {"detail": MESSAGE})


def test_no_memory_tables(client):
    names = inspect(client.app.state.engine).get_table_names()
    assert "stories" in names
    tables = {
        "memory_facts",
        "memory_log",
        "memory_texts",
        "memory_captures",
        "memory_uses",
        "memory_contradictions",
        "memory_budgets",
    }
    assert not tables & set(names)
    assert not tables & set(SQLModel.metadata.tables)


def test_no_memory_sweep(client):
    runner = client.app.state.story_runner
    client.patch("/api/v1/settings", json={"story_poll_interval": 0.05})
    first = runner.tick_liveness()[0]
    deadline = time.monotonic() + 30
    while runner.tick_liveness()[0] == first:
        assert time.monotonic() < deadline, "the scheduler never ticked"
        time.sleep(0.05)
    assert not {"memory", "memory_capture", "memory_repeats"} & set(runner._sweeps_inflight)
