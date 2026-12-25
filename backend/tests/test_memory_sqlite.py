"""On SQLite the app boots and every memory route answers 501."""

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
    ],
)
def test_memory_routes_answer_501(client, method, path, body):
    res = client.request(method, "/api/v1/memory" + path, json=body)
    assert (res.status_code, res.json()) == (501, {"detail": MESSAGE})


def test_no_memory_tables(client):
    names = inspect(client.app.state.engine).get_table_names()
    assert "stories" in names
    assert not {"memory_facts", "memory_log"} & set(names)
    assert not {"memory_facts", "memory_log"} & set(SQLModel.metadata.tables)
