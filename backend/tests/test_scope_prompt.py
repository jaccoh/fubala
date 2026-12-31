"""Project scope in the spec system prompt and the CODE REQUEST: present with
a scope, byte-identical to the no-scope prompts without one."""

import time

from headless_helpers import (
    TakeInGW,
    _headless_client,
    _init_repo,
    cli_prompts,
    wait_for_status,
)
from sqlmodel import Session, SQLModel, create_engine
from test_headless import _seed_provider

from app import brief
from app.models import Project, ProjectScopeVersion


def _scope(db, project_id, **fields):
    db.add(ProjectScopeVersion(project_id=project_id, version=1, **fields))
    db.commit()


def _engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 's.db'}")
    SQLModel.metadata.create_all(engine)
    return engine


def _project(engine, name="p"):
    with Session(engine) as db:
        p = Project(name=name, root="/tmp/x")
        db.add(p)
        db.commit()
        return p.id


def test_scope_prompt_block_empty_without_scope(tmp_path):
    engine = _engine(tmp_path)
    pid = _project(engine)
    with Session(engine) as db:
        assert brief.scope_prompt_block(db, "") == ""
        assert brief.scope_prompt_block(db, pid) == ""
        _scope(db, pid, in_scope="  ", out_of_scope="\n", boundaries="")
        assert brief.scope_prompt_block(db, pid) == ""


def test_scope_prompt_block_with_scope(tmp_path):
    engine = _engine(tmp_path)
    pid = _project(engine)
    with Session(engine) as db:
        _scope(db, pid, in_scope=" the api ", out_of_scope="billing", boundaries="")
        block = brief.scope_prompt_block(db, pid)
    assert block.startswith("## Project scope v1 (boundary: the work must stay within this)")
    assert "never widens" in block
    assert "### In scope\nthe api\n### Out of scope\nbilling\n### Boundaries\n-" in block


class _Gw(TakeInGW):
    def __init__(self):
        super().__init__()
        self.systems: list[str] = []

    async def stream_chat(self, *, model, messages, **kw):
        if str(messages[-1].get("content")).startswith("=== SPEC REQUEST"):
            self.systems.append(messages[0]["content"])
        async for e in super().stream_chat(model=model, messages=messages, **kw):
            yield e


def _run(tmp_path, monkeypatch, label, scope, fresh_pg_schema):
    """Run one story to its code round; returns (spec system prompt, CODE REQUEST)."""
    sub = tmp_path / label
    sub.mkdir()
    fresh_pg_schema()
    gw = _Gw()
    log = sub / "cli.jsonl"
    client = _headless_client(
        sub,
        monkeypatch,
        gw,
        "script",
        app_gateway=gw,
        fake_env={**gw.script_env(), "FAKE_CLAUDE_PROMPT_LOG": str(log)},
    )
    try:
        _seed_provider(client)
        proj = client.post(
            "/api/v1/projects", json={"name": "d", "root": _init_repo(sub / "p")}
        ).json()
        if scope is not None:
            with Session(client.app.state.engine) as db:
                _scope(db, proj["id"], **scope)
        story = client.post(
            "/api/v1/stories",
            json={
                "title": "t",
                "project_id": proj["id"],
                "model": "echo/dev",
                "execution": "headless",
            },
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        wait_for_status(client, story["id"], "human_review")
        system = gw.systems[0]
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        deadline = time.time() + 60
        code: list[str] = []
        while not code and time.time() < deadline:
            code = cli_prompts(log, "code")
            time.sleep(0.05)
        assert code
        return system, code[0]
    finally:
        client.__exit__(None, None, None)


def test_prompts_unchanged_without_scope_and_carry_it_with(
    tmp_path, monkeypatch, fresh_pg_schema
):
    base_sys, base_code = _run(tmp_path, monkeypatch, "none", None, fresh_pg_schema)
    blank_sys, blank_code = _run(
        tmp_path, monkeypatch, "blank", {"in_scope": " "}, fresh_pg_schema
    )
    assert "Project scope" not in base_sys and "Project scope" not in base_code
    assert blank_sys == base_sys
    assert blank_code == base_code

    scope = {"in_scope": "ALPHA", "out_of_scope": "BETA", "boundaries": "GAMMA"}
    sys_p, code_p = _run(tmp_path, monkeypatch, "full", scope, fresh_pg_schema)
    for prompt in (sys_p, code_p):
        assert "## Project scope v1 (boundary: the work must stay within this)" in prompt
        for word in ("ALPHA", "BETA", "GAMMA"):
            assert word in prompt
    # the tier-claim block always closes the spec prompt, after the scope
    assert sys_p.startswith(base_sys.split("\n\n## Tier claim")[0])
