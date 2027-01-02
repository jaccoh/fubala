"""Memory facts in the spec, coder and code review prompts. Postgres, except one."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime

import pytest
from conftest import MINIMAL_SPEC
from fastapi import HTTPException
from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    cli_prompts,
    use_script_fake,
    wait_for_status,
)
from sqlalchemy import insert, inspect, select, text
from sqlmodel import Session
from test_execution import init_repo

from app import headless as headless_exec
from app import memory, memory_pack
from app import runner as runner_module
from app.brief import approx_tokens
from app.main import create_app
from app.memory_models import memory_facts, memory_uses
from app.models import Project, Story, StoryEvent, StoryNote

HEADING = "## Memory (information; owner rules bind, story and spec win over the rest)"
CLOSING_END = "stop and name its id."
TITLE = "Invoice export streams the rows"
LESSON = "Export loads all rows in memory; stream the invoice rows"
RULE = "Every invoice export keeps the header row"


class _GW(TakeInGW):
    """Records every message. The spec and the review end in the given lines."""

    def __init__(self):
        super().__init__()
        self.seen: list[tuple[str, str]] = []  # (system, user)
        self.spec_lines = ""
        self.review_lines = ""

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        from app.providers import Delta, Usage

        system = messages[0].get("content") or ""
        user = next(m["content"] for m in messages if m["role"] == "user")
        self.seen.append((system, user))
        last = messages[-1].get("content") or ""
        if user.startswith("=== SPEC REQUEST"):
            yield Delta(text=f"{MINIMAL_SPEC}\n{self.spec_lines}")
        elif user.startswith("=== CODE REVIEW") or last.startswith("=== "):
            yield Delta(text=f"{self.review_lines}\nVERDICT: APPROVED")
        else:
            yield Delta(text="ack")
        yield Usage(prompt_tokens=1, completion_tokens=1)

    def first(self, marker: str) -> tuple[str, str]:
        return next(pair for pair in self.seen if pair[1].startswith(marker))


@pytest.fixture
def stage(memory_pg, tmp_path, monkeypatch, legacy_review):
    """An app on Postgres with one project; yields (client, gateway, cli log, project id)."""
    gw = _GW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    repo = init_repo(tmp_path)
    with TestClient(create_app(gateway=gw)) as client:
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
        res = client.post("/api/v1/projects", json={"name": "shop", "root": repo})
        assert res.status_code == 201, res.text
        pid = res.json()["id"]
        with Session(client.app.state.engine) as db:
            db.get(Project, pid).coordinator = "Kim"
            db.commit()
        yield client, gw, log, pid


def _set(client, pid, on: bool) -> None:
    res = client.patch(f"/api/v1/projects/{pid}", json={"memory_in_prompts": on})
    assert res.json()["memory_in_prompts"] is on, res.text


def _fact(client, pid, text, kind="lesson", **fields) -> str:
    res = client.post(
        "/api/v1/memory/facts",
        json={
            "by": "Kim",
            "kind": kind,
            "scope": "project",
            "project": pid,
            "text": text,
            "source": {"type": "reject", "quote": "stream it", "date": "2026-12-01"},
            **fields,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _run(client, pid, *, approve=True) -> str:
    """Queue a story to the spec gate and, with `approve`, on to the code gate."""
    res = client.post(
        "/api/v1/stories",
        json={"title": TITLE, "project_id": pid, "execution": "headless"},
    )
    sid = res.json()["id"]
    client.post(f"/api/v1/stories/{sid}/queue")
    cur = wait_for_status(client, sid, ("human_review", "failed"))
    assert cur["status"] == "human_review", cur.get("error")
    if approve:
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        cur = wait_for_status(client, sid, ("human_review", "failed", "done"))
        assert cur["status"] == "human_review", cur.get("error")
    return sid


def _prompts(gw, log, sid) -> dict[str, str]:
    """The three stage prompts of the newest run, with the story id blanked."""
    system, _ = gw.first("=== SPEC REQUEST")
    found = {
        "spec": system,
        "coder": cli_prompts(log, "code")[-1],
        "review": gw.first("=== CODE REVIEW REQUEST")[1],
    }
    gw.seen.clear()
    return {k: v.replace(sid, "SID").replace(sid[:8], "SID") for k, v in found.items()}


def _block(prompt: str) -> str:
    return prompt[prompt.index(HEADING) : prompt.index(CLOSING_END) + len(CLOSING_END)]


def _uses(client) -> set[tuple[str, str, str]]:
    c = memory_uses.c
    with client.app.state.engine.connect() as conn:
        return {tuple(row) for row in conn.execute(select(c.event, c.role, c.fact_id))}


def _get_fact(client, fact_id) -> dict:
    return client.get(f"/api/v1/memory/facts/{fact_id}").json()


def _notes(client, sid) -> list[dict]:
    with Session(client.app.state.engine) as db:
        rows = db.exec(
            select(StoryEvent.data).where(StoryEvent.story_id == sid, StoryEvent.kind == "note")
        ).all()
    return [d for d in (json.loads(r[0]) for r in rows) if "owner rule" in str(d.get("reason"))]


def test_facts_reach_all_three_prompts_and_uses_are_recorded(stage, monkeypatch):
    client, gw, log, pid = stage
    _set(client, pid, True)
    lesson = _fact(client, pid, LESSON)
    rule = _fact(client, pid, RULE, kind="owner_rule")
    gw.spec_lines = f"- `memory: {lesson}`\nmemory wrong: {rule} spec-says-rule-is-old"
    gw.review_lines = f"memory: [{rule}]"
    real = headless_exec.run_code_stage

    def with_summary(**kwargs):
        outcome = real(**kwargs)
        outcome.summary = f"done\nmemory wrong: {lesson} rows are paged now"
        return outcome

    monkeypatch.setattr(headless_exec, "run_code_stage", with_summary)
    sid = _run(client, pid)
    prompts = _prompts(gw, log, sid)

    for name, prompt in prompts.items():
        block = _block(prompt)
        assert lesson in block and rule in block, name
        assert approx_tokens(block) <= 1500
    # the lesson the approved spec cites comes first for coder and reviewer
    for name in ("coder", "review"):
        assert _block(prompts[name]).splitlines()[1].startswith(f"- {lesson} [lesson")
    assert "says owner rule" not in prompts["coder"]  # the note

    uses = _uses(client)
    for role in ("spec_writer", "coder", "reviewer"):
        assert {("given", role, lesson), ("given", role, rule)} <= uses
    assert ("cited", "spec_writer", lesson) in uses
    assert ("cited", "reviewer", rule) in uses
    assert ("wrong", "spec_writer", rule) in uses
    assert ("wrong", "coder", lesson) in uses

    doubted = _get_fact(client, lesson)
    assert (doubted["state"], doubted["doubt_reason"]) == ("doubtful", "rows are paged now")
    assert doubted["history"][-1]["action"] == "doubt"
    assert _get_fact(client, rule)["state"] == "current"
    (note,) = _notes(client, sid)
    assert (note["by"], note["feedback"]) == ("fubala", False)
    assert rule in note["reason"] and "spec-says-rule-is-old" in note["reason"]
    with Session(client.app.state.engine) as db:
        assert not db.exec(select(StoryNote).where(StoryNote.body.contains("rule-is-old"))).all()

    # the same stages again, as after a restart: nothing new
    runner = client.app.state.story_runner
    before = _uses(client)
    history = len(_get_fact(client, lesson)["history"])
    runner._memory_given_sync(sid, "coder", [lesson, rule])
    asyncio.run(runner._memory_cited(sid, "spec_writer", gw.spec_lines))
    asyncio.run(runner._memory_cited(sid, "coder", f"memory wrong: {lesson} again"))
    assert _uses(client) == before
    assert len(_notes(client, sid)) == 1
    assert len(_get_fact(client, lesson)["history"]) == history


def test_off_empty_slow_and_failing_leave_the_prompts_as_they_were(stage, monkeypatch, caplog):
    client, gw, log, pid = stage
    caplog.set_level(logging.INFO, logger=runner_module.log.name)

    def run(reason: str | None) -> dict[str, str]:
        caplog.clear()
        sid = _run(client, pid)
        if reason:
            lines = [
                r.getMessage()
                for r in caplog.records
                if "memory for" in r.getMessage() and sid in r.getMessage()
            ]
            assert len(lines) == 3, lines
            assert all(line.endswith(reason) for line in lines), lines
            assert "secret story text" not in caplog.text
        return _prompts(gw, log, sid)

    off = run("off")
    assert not any("## Memory" in p for p in off.values())

    _set(client, pid, True)
    assert run("empty") == off

    _fact(client, pid, LESSON)
    on = run(None)
    for name, sep in (("spec", "\n\n"), ("coder", "\n"), ("review", "\n")):
        assert on[name].replace(_block(on[name]) + sep, "") == off[name], name

    with monkeypatch.context() as patch:
        patch.setattr(runner_module, "MEMORY_PROMPT_CAP_S", 0.2)
        patch.setattr(memory_pack, "prompt_block", lambda *a, **k: time.sleep(1))
        assert run("timeout") == off

    def sleeping_query(conn, **kwargs):
        conn.execute(text("SELECT pg_sleep(3), 'secret story text'"))

    with monkeypatch.context() as patch:
        patch.setattr(memory, "STATEMENT_TIMEOUT_MS", 500)
        patch.setattr(memory_pack, "prompt_block", sleeping_query)
        assert run("timeout") == off
        assert "pg_sleep" not in caplog.text

    def boom(*args, **kwargs):
        raise RuntimeError("secret story text")

    monkeypatch.setattr(memory_pack, "prompt_block", boom)
    assert run("RuntimeError") == off


def _insert(conn, number: int, kind: str, text: str, *, trust="owner", why="", tags=()) -> str:
    fact_id = f"m-{number:012x}"
    now = datetime.now(UTC)
    conn.execute(
        insert(memory_facts).values(
            id=fact_id,
            scope="general",
            kind=kind,
            state="current",
            doc={
                "text": text,
                "why": why,
                "source": {"type": "chat", "date": "2026-12-01"},
                "trust": trust,
                "tags": list(tags),
                "confirmed_at": now.isoformat(),
                "doubt_reason": None,
            },
            created_at=now,
            updated_at=now,
        )
    )
    return fact_id


def _build(conn, role, cited=()):
    return memory_pack.prompt_block(
        conn,
        role=role,
        project_id=None,
        epic_id=None,
        story_text=TITLE,
        cited=set(cited),
    )


@pytest.fixture
def engine(memory_pg):
    with TestClient(create_app()) as client:
        yield client.app.state.engine


@pytest.mark.parametrize("role", ["spec_writer", "coder", "reviewer"])
def test_block_stays_within_budget(engine, role):
    with memory.transaction(engine) as conn:
        rules = [
            _insert(conn, i, "owner_rule", f"invoice rule {i} " + "x" * 380) for i in range(100)
        ]
        for i in range(100, 120):
            _insert(conn, i, "lesson", f"invoice lesson {i} " + "y" * 380, why="z\n" * 5000)
        block, given, omitted = _build(conn, role)
    assert approx_tokens(block) <= 1500
    assert given and omitted
    assert set(given) | set(omitted) >= set(rules)
    assert f"{omitted[0]} " not in block
    assert f"{given[-1]} [owner_rule]" in block  # short form


def test_block_order_eligibility_and_outside(engine):
    with memory.transaction(engine) as conn:
        outside = _insert(conn, 1, "fact", "a partner says so", trust="outside")
        rule = _insert(conn, 2, "owner_rule", "answer in Dutch")
        matching = _insert(conn, 3, "owner_rule", "invoice export keeps headers")
        lesson = _insert(conn, 4, "lesson", "stream the invoice rows", why="w" * 500)
        pinned = _insert(conn, 5, "decision", "postgres is used", tags=["pinned"])
        unrelated = _insert(conn, 6, "lesson", "cats sleep")
        _, given, _ = _build(conn, "spec_writer")
        block, cited_given, _ = _build(conn, "coder", cited=[outside, pinned])
    assert given == [matching, lesson, rule, pinned]
    assert unrelated not in given and outside not in given
    assert cited_given == [pinned, outside, matching, lesson, rule]
    lines = block.splitlines()
    assert lines[1].startswith(f"- {pinned} ")
    assert lines[-2].startswith(f"- {outside} [fact, from outside, current")
    assert "w" * 300 in block and "w" * 301 not in block


def test_parse_memory_lines():
    a, b = "m-0123456789ab", "m-ba9876543210"
    cited, wrong = runner_module.parse_memory_lines(
        f"- `memory: {a}`, [{b}]\n* [memory wrong: [{a}] too old]\n"
        "memory: m-....\nno memory: m-111111111111 here"
    )
    assert cited == [a, b]
    assert wrong == {a: "too old"}


_A = "m-0123456789ab"


@pytest.mark.parametrize(
    ("line", "cited", "wrong"),
    [
        (f"**memory:** {_A}", [_A], {}),  # guard: parsed before bold was handled
        (f"**memory**: {_A}", [_A], {}),
        (f"**memory wrong:** {_A} too old", [], {_A: "too old"}),
        (f"**memory wrong**: {_A} too old", [], {_A: "too old"}),
        (f"memory wrong: **{_A}** too old", [], {_A: "too old"}),
        (f"**memory wrong: {_A} too old**", [], {_A: "too old"}),
        # guard: stars inside a reason stay
        (f"memory wrong: {_A} app/**/x.py moved", [], {_A: "app/**/x.py moved"}),
    ],
)
def test_parse_memory_lines_bold(line, cited, wrong):
    assert runner_module.parse_memory_lines(line) == (cited, wrong)


@pytest.mark.parametrize(
    "line",
    [
        f"The **memory wrong:** label of {_A} is bold",
        f"**memory** holds {_A}",
        f"**Memory use:** {_A}",
    ],
)
def test_parse_memory_lines_ignores_mentions(line):
    assert runner_module.parse_memory_lines(line) == ([], {})


def test_memory_call_logs_the_type_of_another_http_error(caplog):
    def conflict(story_id, role):
        raise HTTPException(409, "secret story text")

    call = runner_module.StoryRunner._memory_call(None, "s1", "coder", conflict)
    assert asyncio.run(call) is None
    assert caplog.messages == ["story s1: memory for coder failed: HTTPException"]
    assert "secret story text" not in caplog.text


@pytest.mark.sqlite_only
def test_sqlite_runs_stories_without_memory(tmp_path, monkeypatch, legacy_review, caplog):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "mem.db"))
    caplog.set_level(logging.INFO, logger=runner_module.log.name)
    gw = _GW()
    log = use_script_fake(tmp_path, monkeypatch, gw)
    repo = init_repo(tmp_path)
    with TestClient(create_app(gateway=gw)) as client:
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
        pid = client.post(
            "/api/v1/projects", json={"name": "shop", "root": repo, "memory_in_prompts": True}
        ).json()["id"]
        sid = _run(client, pid)
        assert "memory_uses" not in inspect(client.app.state.engine).get_table_names()
        with Session(client.app.state.engine) as db:
            assert db.get(Story, sid).ai_review
    assert not any("## Memory" in p for p in _prompts(gw, log, sid).values())
    assert f"story {sid}: no memory for coder: sqlite" in caplog.text
