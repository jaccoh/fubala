"""A project brief as memory candidates and the owner's check, on Postgres."""

import json
import logging
import re
from datetime import UTC, date, datetime, timedelta

import anyio
import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from mcp.client import Client
from sqlalchemy import select
from sqlmodel import Session

from app import guardrails, memory_batch, memory_brief, memory_capture
from app.main import create_app
from app.mcp_tools import build_mcp_server
from app.memory_models import (
    memory_budgets,
    memory_captures,
    memory_facts,
    memory_log,
)
from app.models import Project, ProjectBriefVersion
from app.runner import StoryRunner

BASE = "/api/v1/memory"
SECRET = "sk-ant-" + "Z9" * 12
MONDAY = datetime(2026, 12, 28, 3, 0, tzinfo=UTC)

FIRST = """\
## Owner rules
- Deploys go through a pull request.

## Live state
status: the shop runs on version 3
"""

LONG = "Keep the archive " + "very " * 100 + "safe."

BRIEF = f"""\
Invented webshop.

## Purpose
Sell lamps. A hand-written line.
key: {SECRET}

## Owner rules
- Deploys go through a pull request.
- 14 Dec 16:55Z the owner said "never deploy on Friday" about deploys.
  - nested: also not on holidays
rule: the owner wants "weekend deploys are fine when announced" since 9 Nov 2026.
- 2026-12-01 INCIDENT the export pod died
- {LONG}
- The owner set key="two words" here.
- The password is token: {"a1" * 12}

## Non-goals
non-goal: no mobile app

## Live state
status: the shop runs on version 3
| host | port |
|------|------|
```
make deploy
```
---
- ***

## Open threads and next steps
next: add an invoice export
next: add an invoice export

## Architecture map
component: shop/app.py
"""


@pytest.fixture
def client(memory_pg, monkeypatch):
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    monkeypatch.setattr(memory_capture, "sweep", lambda engine: None)
    monkeypatch.setattr(StoryRunner, "_start_memory_batch", lambda self: None)
    monkeypatch.setattr(memory_batch, "now", lambda: MONDAY)
    app = create_app(gateway=FakeGateway())
    with TestClient(app) as c:
        with Session(app.state.engine) as db:
            db.add(Project(id="pa", name="alpha", root="/tmp/pa", coordinator="Kim"))
            db.add(Project(id="pb", name="beta", root="/tmp/pb", coordinator="Noor"))
            db.commit()
        yield c


def _brief(client, body, version=1, at=datetime(2026, 12, 20, tzinfo=UTC)):
    with Session(client.app.state.engine) as db:
        db.add(
            ProjectBriefVersion(
                project_id="pa", version=version, body=body, author="Kim", created_at=at
            )
        )
        db.commit()


def _migrate(client, mode="apply", by="Kim", **fields):
    body = {"project": "alpha", "by": by, "mode": mode, **fields}
    return client.post(f"{BASE}/migrate-brief", json=body)


def _rows(client, table):
    with client.app.state.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


def _memory(client) -> list:
    tables = (memory_facts, memory_log, memory_captures, memory_budgets)
    return [_rows(client, t) for t in tables]


def _versions(client):
    return _rows(client, ProjectBriefVersion.__table__)


def _fact(client, start: str) -> dict:
    (found,) = [f for f in _rows(client, memory_facts) if f["doc"]["text"].startswith(start)]
    return found


def _rules(client):
    res = client.get(f"{BASE}/owner-rules", params={"project": "alpha"})
    assert res.status_code == 200, res.text
    return res.json()


def _accept(client, list_id, by="Kim", **fields):
    body = {"project": "alpha", "by": by, "list_id": list_id, **fields}
    body |= {"quote": "klopt allemaal", "date": "2026-12-28"}
    return client.post(f"{BASE}/owner-rules/accept", json=body)


def test_preview_counts_every_line_and_writes_nothing(client):
    _brief(client, BRIEF)
    res = _migrate(client, "preview")
    assert res.status_code == 200, res.text
    data = res.json()
    lines = data["lines"]
    assert lines["total"] == sum(1 for line in BRIEF.splitlines() if line.strip())
    parts = ("fact", "hand_written", "skipped", "not_placed")
    assert sum(lines[k] for k in parts) == lines["total"]
    assert data["facts"] == {"owner_rule": 7, "fact": 1, "open_point": 1}
    assert data["duplicates"] == 1
    numbers = {line: n for n, line in enumerate(BRIEF.splitlines(), start=1)}
    assert data["skipped"] == [
        {"section": "Purpose", "line": numbers[f"key: {SECRET}"]},
        {"section": "Owner rules", "line": numbers["- The password is token: " + "a1" * 12]},
    ]
    assert [n["text"] for n in data["not_placed"]] == [
        "| host | port |",
        "|------|------|",
        "```",
        "make deploy",
        "```",
        "---",
        "- ***",
    ]
    assert SECRET not in res.text and "a1a1" not in res.text
    assert _memory(client) == [[], [], [], []]


def test_a_deep_indented_fence_is_not_placed(client):
    block = ["    ```sh", "    make deploy", "    - not a rule", "    ```"]
    shallow = ["```", "    ```", "still inside", "```"]
    body = "\n".join(
        ["## Owner rules", "- Deploys run from a script:", "  - like this:", *block]
        + ["- Backups run every night.", *shallow, "- Logs are kept."]
    )
    _brief(client, body)
    data = _migrate(client, "preview").json()
    assert [n["text"] for n in data["not_placed"]] == [x.strip() for x in block + shallow]
    lines = data["lines"]
    parts = ("fact", "hand_written", "skipped", "not_placed")
    assert sum(lines[k] for k in parts) == lines["total"]
    assert lines["fact"] == 4 and data["facts"]["owner_rule"] == 3


def test_apply_stores_candidates_once_and_new_lines_later(client, caplog):
    _brief(client, FIRST, at=datetime(2025, 12, 5, tzinfo=UTC))
    _brief(client, BRIEF, version=2)
    before = _versions(client)
    with caplog.at_level(logging.DEBUG):
        res = _migrate(client, extra_tokens=5000)
    assert res.status_code == 200, res.text
    data = res.json()
    assert (data["added"], data["existing"], data["budget"]["tokens"]) == (9, 0, 5000)
    facts = _rows(client, memory_facts)
    assert {f["state"] for f in facts} == {"candidate"}
    stored = json.dumps(_memory(client), default=str)
    for secret in (SECRET, "a1a1"):
        assert secret not in stored + res.text + caplog.text

    deploy = _fact(client, "Deploys go")["doc"]
    assert deploy["valid_from"] == "2025-12-05"  # first version that holds it
    friday = _fact(client, "14 Dec")["doc"]
    assert friday["valid_from"] == "2026-12-14"
    assert friday["source"]["quote"] == "never deploy on Friday"
    assert "nested: also not on holidays" in friday["text"]
    weekend = _fact(client, "the owner wants")["doc"]
    assert weekend["valid_from"] == "2026-11-09" and weekend["tags"] == []
    assert weekend["source"] == {
        "type": "brief",
        "id": "pa",
        "version": 2,
        "section": "Owner rules",
        "line": weekend["source"]["line"],
        "quote": "weekend deploys are fine when announced",
        "date": "2026-11-09",
    }
    assert _fact(client, "2026-12-01")["doc"]["tags"] == ["incident"]
    assert _fact(client, "no mobile")["doc"]["tags"] == ["non-goal"]
    assert _fact(client, "The owner set")["doc"]["source"]["quote"] is None
    long = _fact(client, "Keep the")["doc"]
    assert (len(long["text"]), long["full_text"]) == (400, LONG)
    assert _fact(client, "add an invoice")["kind"] == "open_point"
    with client.app.state.engine.connect() as conn:
        sent = memory_batch._build(conn)[0][1]["content"]
    assert "invoice export" in sent and "pull request" not in sent

    snapshot = _memory(client)
    again = _migrate(client, extra_tokens=9000).json()
    assert (again["added"], again["existing"], again["budget"]["tokens"]) == (0, 9, 5000)
    assert _memory(client) == snapshot
    assert _versions(client) == before

    _brief(client, BRIEF + "\n## Live state\n- the shop has a new cart\n", version=3)
    later = _migrate(client).json()
    assert (later["added"], later["existing"], later["budget"]) == (1, 9, None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("9 Nov 2026 it moved", date(2026, 11, 9)),
        ("on 2026-03-04T10:00Z", date(2026, 3, 4)),
        ("14 Dec 16:55Z", date(2026, 12, 14)),
        ("30 December, across the year", date(2025, 12, 30)),
        ("29 Feb", date(2024, 2, 29)),
        ("due 1 Mar 2027, said 2 Sept", date(2026, 9, 2)),
        ("no date, 3 may be", None),
    ],
)
def test_dates(value, expected):
    assert memory_brief.first_date(value, date(2026, 12, 20)) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("the owner said “ship on Monday”", "ship on Monday"),
        (
            'the owner said “ship on Monday” and "never on Friday"',
            "ship on Monday | never on Friday",
        ),
    ],
)
def test_quotes(value, expected):
    assert memory_brief.quotes(value, "owner") == expected


def test_a_custom_owner_name_marks_the_quote(client):
    text = 'Marc said "no releases on Sunday".'
    res = client.patch("/api/v1/settings", json={"owner_name": "Marc"})
    assert res.status_code == 200, res.text
    _brief(client, f"## Owner rules\n- {text}\n")
    assert _migrate(client).status_code == 200
    assert _fact(client, "Marc said")["doc"]["source"]["quote"] == "no releases on Sunday"
    assert memory_brief.quotes(text, "owner") is None


def test_a_secret_only_in_the_joined_item_is_skipped(client, monkeypatch):
    invented = (re.compile(r"zorblat [0-9]{8}"), "[REDACTED:zorblat]")
    patterns = [*guardrails.SECRET_PATTERNS, invented]
    monkeypatch.setattr(guardrails, "SECRET_PATTERNS", patterns)
    monkeypatch.setattr(memory_brief, "SECRET_PATTERNS", patterns)
    body = "## Owner rules\n- The door opens with zorblat\n  12345678 at night.\n"
    assert memory_brief.secret_lines(body) == set()
    _brief(client, body)
    res = _migrate(client, "preview")
    assert res.status_code == 200, res.text
    assert res.json()["skipped"] == [{"section": "Owner rules", "line": n} for n in (2, 3)]
    assert "12345678" not in res.text


def test_the_list_and_accept(client):
    _brief(
        client,
        BRIEF.replace(
            "## Non-goals",
            "- Since 15 Dec deploys go through a pull request and a review.\n"
            "- CORRECTION the backup job was wrong\n\n## Non-goals",
        ),
    )
    _migrate(client)
    before = _versions(client)
    data = _rules(client)
    assert data["counts"]["rules"] == 7 and data["counts"]["incidents"] == 2
    rules, incidents = data["markdown"].split("## Incident reports")
    ids = {
        key: _fact(client, start)["id"]
        for key, start in [
            ("old", "14 Dec"),
            ("weekend", "the owner wants"),
            ("long", "Keep the"),
            ("app", "no mobile"),
            ("pod", "2026-12-01"),
            ("backup", "CORRECTION"),
            ("pr", "Deploys go"),
        ]
    }
    assert ids["pod"] in incidents and ids["backup"] in incidents and ids["pod"] not in rules
    assert f"{ids['app']} [non-goal] 2026-12-20: no mobile app | no quote found" in rules
    assert LONG in rules and 'owner: "never deploy on Friday"' in rules
    assert f"| no quote found | seems to replace {ids['pr']}" not in rules  # same day
    assert rules.index(ids["pr"]) < rules.index(ids["old"]) < rules.index(ids["weekend"])

    assert _accept(client, "stale").status_code == 409
    assert _accept(client, data["list_id"], exceptions=["m-nope"]).status_code == 422
    res = _accept(
        client, data["list_id"], exceptions=[ids["long"]], also_accept=[ids["pod"]]
    )
    assert res.status_code == 200, res.text
    assert len(res.json()["accepted"]) == 7
    assert set(res.json()["left"]) == {ids["long"], ids["backup"]}
    facts = {f["id"]: f for f in _rows(client, memory_facts)}
    assert facts[ids["long"]]["state"] == facts[ids["backup"]]["state"] == "candidate"
    pr = facts[ids["pr"]]
    assert (pr["state"], pr["doc"]["trust"]) == ("current", "owner")
    assert (pr["doc"]["source"]["quote"], pr["doc"]["source"]["date"]) == (
        "klopt allemaal",
        "2026-12-28",
    )
    weekend = facts[ids["weekend"]]["doc"]["source"]
    assert weekend["quote"] == "weekend deploys are fine when announced"
    assert weekend["date"] == "2026-11-09"
    (log,) = [
        e for e in _rows(client, memory_log) if e["fact_id"] == ids["pr"] and e["before"]
    ]
    assert (log["action"], log["after"]["owner"]) == (
        "accept",
        {"quote": "klopt allemaal", "date": "2026-12-28"},
    )
    assert _accept(client, data["list_id"]).status_code == 409
    assert _versions(client) == before


def test_replace_hint(client):
    _brief(
        client,
        "## Owner rules\n- 1 Dec backups run every night\n- 9 Dec backups run every hour\n",
    )
    _migrate(client)
    old, new = _fact(client, "1 Dec")["id"], _fact(client, "9 Dec")["id"]
    lines = _rules(client)["markdown"].splitlines()
    (newer,) = [line for line in lines if line.startswith(f"- {new}")]
    assert newer.endswith(f"seems to replace {old}")
    assert not any("seems to replace" in line for line in lines if line != newer)


def test_replace_hint_to_a_current_rule(client):
    _brief(client, "## Owner rules\n- 1 Dec backups run every night\n")
    _migrate(client)
    old = _fact(client, "1 Dec")["id"]
    # a dated rule without a quote is listed as an incident: name it to accept it
    assert _accept(client, _rules(client)["list_id"], also_accept=[old]).status_code == 200
    assert _fact(client, "1 Dec")["state"] == "current"
    _brief(client, "## Owner rules\n- 9 Dec backups run every hour\n", version=2)
    _migrate(client)
    new = _fact(client, "9 Dec")["id"]
    lines = _rules(client)["markdown"].splitlines()
    (newer,) = [line for line in lines if line.startswith(f"- {new}")]
    assert newer.endswith(f"seems to replace {old}")


def test_only_a_human_or_the_coordinator_writes(client):
    _brief(client, FIRST)
    for mode in ("preview", "apply"):
        assert _migrate(client, mode, by="Noor").status_code == 403
    assert _accept(client, _rules(client)["list_id"], by="Noor").status_code == 403
    assert _memory(client) == [[], [], [], []]
    assert _migrate(client, "preview", extra_tokens=5).status_code == 422
    body = {"project": "beta", "by": "Noor", "mode": "preview"}
    assert client.post(f"{BASE}/migrate-brief", json=body).status_code == 404


def test_the_grant_raises_the_cap_in_its_own_week(client, monkeypatch):
    _brief(client, FIRST)
    at = [MONDAY]
    monkeypatch.setattr(memory_batch, "now", lambda: at[0])
    assert _migrate(client, extra_tokens=5000).status_code == 200
    client.patch("/api/v1/settings", json={"memory_weekly_token_cap": 10})
    engine = client.app.state.engine
    assert client.get(f"{BASE}/batch").json()["extra"] == 5000
    plan = memory_batch.prepare(engine, 10)
    assert plan.remaining == 5010
    with pytest.raises(memory_batch.CapReached):
        memory_batch.prepare(engine, 0)
    at[0] += timedelta(weeks=1)
    assert client.get(f"{BASE}/batch").json()["extra"] == 0
    with pytest.raises(memory_batch.CapReached):
        memory_batch.prepare(engine, 10)


def test_mcp_tools(client):
    _brief(client, FIRST)

    def call(name, args):
        async def run():
            async with Client(build_mcp_server(client.app)) as c:
                return (await c.call_tool(name, args)).content[0].text

        return anyio.run(run)

    args = {"project": "alpha", "by": "Kim"}
    out = call("migrate_brief", {**args, "mode": "apply", "extra_tokens": 7})
    assert "added: 2; existing: 0" in out and "extra budget: 7 tokens" in out
    out = call("list_owner_rules", {"project": "alpha"})
    list_id = out.split("list_id: ")[1].split(";")[0]
    check = {"list_id": list_id, "quote": "ja", "date": "2026-12-28"}
    assert "accepted 1: m-" in call("accept_owner_rules", {**args, **check})
    assert "+ 7 extra this week" in call("memory_batch", {})
