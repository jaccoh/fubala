"""Headless prep stories: children come from a `fubala-children` block."""

import json
import time

from conftest import MINIMAL_SPEC
from sqlmodel import Session, select
from test_claude_code_phases import MODEL, TOKEN, _init_repo
from test_headless import _events, _headless_client, _wait_for_status

from app.models import Story
from app.prep_children import parse_children_block
from app.providers import claude_code as cc


def _spawn(monkeypatch, children) -> None:
    text = MINIMAL_SPEC + "\n```fubala-children\n" + json.dumps(children) + "\n```\n"

    async def fake_spawn(argv, *, env, cwd, stdin, timeout):
        out = {
            "type": "result", "is_error": False, "result": text,
            "usage": {"input_tokens": 4, "output_tokens": 9},
        }
        return 0, json.dumps(out).encode(), b""

    monkeypatch.setattr(cc, "_spawn", fake_spawn)


def _prep(client, tmp_path):
    client.post("/api/v1/providers/claude-max/key", json={"key": TOKEN})
    proj = client.post(
        "/api/v1/projects", json={"name": "demo", "root": _init_repo(tmp_path / "proj")}
    ).json()
    epic_id = client.post("/api/v1/epics", json={"title": "e"}).json()["id"]
    client.post(f"/api/v1/epics/{epic_id}/activate")
    story = client.post(
        "/api/v1/stories",
        json={
            "title": "prep", "project_id": proj["id"], "model": MODEL, "kind": "prep",
            "epic_id": epic_id,
        },
    ).json()
    assert client.post(f"/api/v1/stories/{story['id']}/queue").status_code == 200
    return story, proj, epic_id


def _children(client, prep_id):
    with Session(client.app.state.engine) as db:
        return [
            s for s in db.exec(select(Story)).all()
            if prep_id in json.loads(s.depends_on or "[]")
        ]


def _entries(n=2):
    return [{"title": f"child {i}", "description": f"do {i}"} for i in range(n)]


def test_headless_prep_creates_children_and_approves(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, _entries())
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        story, proj, epic_id = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        kids = _children(client, story["id"])
        assert len(kids) == 2
        for k in kids:
            assert k.project_id == proj["id"]
            assert k.epic_id == epic_id
        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        assert "fubala-children" not in detail["spec"]
        assert all(k.id in detail["spec"] for k in kids)
        r = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert r.status_code == 200, r.text
    finally:
        client.__exit__(None, None, None)


def test_forbidden_keys_are_refused(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, [
        {"title": "x", "description": "d", "project_id": "other"},
        {"title": "y", "description": "d", "epic_id": "other-epic"},
        {"title": "z", "description": "d", "id": "abc", "status": "done"},
        {"title": "ok", "description": "d"},
    ])
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        story, proj, _ = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        kids = _children(client, story["id"])
        assert [k.title for k in kids] == ["ok"]
        assert kids[0].project_id == proj["id"]
        spec = client.get(f"/api/v1/stories/{story['id']}").json()["spec"]
        assert "## Child block errors" in spec
        assert "project_id" in spec and "epic_id" in spec
    finally:
        client.__exit__(None, None, None)


def test_rerun_does_not_duplicate_children(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, _entries())
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        story, _, _ = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        r = client.post(f"/api/v1/stories/{story['id']}/reject", json={"reason": "again"})
        assert r.status_code == 200, r.text
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            notes = [
                e for e in _events(client, story["id"], "note")
                if any("skipped" in c for c in e["data"].get("children", []))
            ]
            if notes:
                break
            time.sleep(0.1)
        assert notes
        assert len(_children(client, story["id"])) == 2
    finally:
        client.__exit__(None, None, None)


def test_sibling_chain_by_title_and_position(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, [
        {"title": "one", "description": "d"},
        {"title": "two", "description": "d", "depends_on": ["one"]},
        {"title": "three", "description": "d", "depends_on": ["#2"]},
    ])
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        story, _, _ = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        kids = {k.title: k for k in _children(client, story["id"])}
        assert set(kids) == {"one", "two", "three"}
        assert set(json.loads(kids["two"].depends_on)) == {kids["one"].id, story["id"]}
        assert set(json.loads(kids["three"].depends_on)) == {kids["two"].id, story["id"]}
    finally:
        client.__exit__(None, None, None)


def test_sibling_forward_and_unknown_refs_fail_only_that_entry(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, [
        {"title": "a", "description": "d", "depends_on": ["b"]},
        {"title": "b", "description": "d", "depends_on": ["#3"]},
        {"title": "c", "description": "d", "depends_on": ["nope"]},
        {"title": "d", "description": "d"},
    ])
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        story, _, _ = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        assert [k.title for k in _children(client, story["id"])] == ["d"]
        spec = client.get(f"/api/v1/stories/{story['id']}").json()["spec"]
        assert "## Child block errors" in spec
        for ref in ("b", "#3", "nope"):
            assert f"no such story in depends_on: {ref}" in spec
    finally:
        client.__exit__(None, None, None)


def test_prompt_names_sibling_reference_forms():
    from app.models import StoryKind
    from app.runner import _kind_line

    text = _kind_line(StoryKind.PREP, children_block=True)
    assert "exact title" in text and "#N" in text and "EARLIER" in text


def test_parser():
    text = 'a\n```fubala-children\n[{"title":"t","description":"d"}]\n```\nb\n'
    entries, errors, stripped = parse_children_block(text)
    assert entries == [(1, {"title": "t", "description": "d"})] and not errors
    assert "fubala-children" not in stripped and "a" in stripped and "b" in stripped
    assert parse_children_block("no block") == ([], [], "no block")
    e, errs, _ = parse_children_block("```fubala-children\n{oops\n```")
    assert e == [] and "JSON" in errs[0]
    e, errs, _ = parse_children_block('```fubala-children\n[{"title":"t","model":"m"}]\n```')
    assert e == [] and "model" in errs[0]
    many = json.dumps([{"title": str(i), "description": "d"} for i in range(21)])
    e, errs, _ = parse_children_block(f"```fubala-children\n{many}\n```")
    assert len(e) == 20 and errs


def test_block_children_store_settings_default_model(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, _entries())
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        r = client.patch("/api/v1/settings", json={"default_model": MODEL})
        assert r.status_code == 200, r.text
        story, _, _ = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        kids = _children(client, story["id"])
        assert len(kids) == 2
        assert all(k.model == MODEL for k in kids)
    finally:
        client.__exit__(None, None, None)


class _RecordingGateway:
    """Non-CLI gateway: every reply is `text`; records tools of each call."""

    def __init__(self, text: str, delay: float = 0.0):
        self.text = text
        self.delay = delay
        self.calls: list[dict] = []

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None, **kw):
        import asyncio

        from app.providers import Delta, Usage

        self.calls.append({"model": model, "messages": messages, "tools": tools})
        if self.delay:
            await asyncio.sleep(self.delay)
        yield Delta(text=self.text)
        yield Usage(prompt_tokens=3, completion_tokens=5)


def _non_cli_prep(client, tmp_path):
    proj = client.post(
        "/api/v1/projects", json={"name": "demo", "root": _init_repo(tmp_path / "proj")}
    ).json()
    epic_id = client.post("/api/v1/epics", json={"title": "e"}).json()["id"]
    client.post(f"/api/v1/epics/{epic_id}/activate")
    story = client.post(
        "/api/v1/stories",
        json={
            "title": "prep", "project_id": proj["id"], "model": "echo/dev", "kind": "prep",
            "epic_id": epic_id,
        },
    ).json()
    assert client.post(f"/api/v1/stories/{story['id']}/queue").status_code == 200
    return story, proj, epic_id


def test_non_cli_prep_spec_creates_children_through_create_child(
    tmp_path, monkeypatch, gateway
):
    from app import prep_children

    seen: list[tuple[str, dict]] = []
    real = prep_children.create_child

    def spy(engine, parent_id, entry):
        seen.append((parent_id, entry))
        return real(engine, parent_id, entry)

    monkeypatch.setattr(prep_children, "create_child", spy)
    text = MINIMAL_SPEC + "\n```fubala-children\n" + json.dumps(_entries()) + "\n```\n"
    gw = _RecordingGateway(text)
    client = _headless_client(tmp_path, monkeypatch, gateway, app_gateway=gw)
    try:
        story, proj, epic_id = _non_cli_prep(client, tmp_path)
        deadline = time.time() + 60
        while time.time() < deadline and len(_children(client, story["id"])) < 2:
            time.sleep(0.05)
        kids = _children(client, story["id"])
        assert len(kids) == 2
        assert [parent for parent, _ in seen] == [story["id"]] * 2
        for k in kids:
            assert k.project_id == proj["id"]
            assert k.epic_id == epic_id
            assert story["id"] in json.loads(k.depends_on)
        assert gw.calls and all(c["tools"] is None for c in gw.calls)
    finally:
        client.__exit__(None, None, None)


def test_non_cli_spec_and_review_turns_make_one_tool_less_call(
    tmp_path, monkeypatch, gateway
):
    import asyncio

    gw = _RecordingGateway("VERDICT: APPROVED")
    client = _headless_client(tmp_path, monkeypatch, gateway, app_gateway=gw)
    try:
        runner = client.app.state.story_runner
        msgs = [{"role": "user", "content": "go"}]
        # the spec turn
        result, timed_out = asyncio.run(
            runner._one_shot_turn("s1", "echo/dev", msgs, {}, timeout=30, max_output_tokens=100)
        )
        assert (result.text, result.rounds, result.tool_calls, timed_out) == (
            "VERDICT: APPROVED", 1, 0, False,
        )
        assert len(gw.calls) == 1 and gw.calls[0]["tools"] is None
        # the review turn, tools_on set: still one call, no tools
        turn = asyncio.run(
            runner._review_agent_turn(
                "s1", "echo/dev", msgs, tmp_path, {}, effort=None, cap=5, timeout=30,
                tools_on=True,
            )
        )
        assert turn.text == "VERDICT: APPROVED"
        assert not turn.timed_out and not turn.turn_cap
        assert len(gw.calls) == 2 and gw.calls[1]["tools"] is None
        # a hung stream ends as timed_out once the review timeout expires
        gw.delay = 5
        slow = asyncio.run(
            runner._review_agent_turn(
                "s1", "echo/dev", msgs, tmp_path, {}, effort=None, cap=5, timeout=0.05,
                tools_on=False,
            )
        )
        assert slow.timed_out and slow.text == ""
    finally:
        client.__exit__(None, None, None)


def test_child_spec_run_reads_prep_design_through_ref(tmp_path, monkeypatch, gateway):
    _spawn(monkeypatch, _entries(1))
    client = _headless_client(tmp_path, monkeypatch, gateway)
    try:
        story, _proj, _epic = _prep(client, tmp_path)
        _wait_for_status(client, story["id"], "human_review", 60)
        (kid,) = _children(client, story["id"])
        assert json.loads(kid.refs) == [f"story:{story['id']}"]
        r = client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "t"})
        assert r.status_code == 200, r.text
        _wait_for_status(client, story["id"], "done", 60)

        seen: list[tuple[str, str]] = []

        async def fake_spawn(argv, *, env, cwd, stdin, timeout):
            prompt = stdin.decode()
            if "## References (read-only)" in prompt:
                line = next(
                    ln for ln in prompt.splitlines() if ln.startswith(f"- story:{story['id']}: ")
                )
                path = line.split(": ", 1)[1]
                seen.append((prompt, open(path).read()))
            out = {
                "type": "result", "is_error": False, "result": MINIMAL_SPEC,
                "usage": {"input_tokens": 4, "output_tokens": 9},
            }
            return 0, json.dumps(out).encode(), b""

        monkeypatch.setattr(cc, "_spawn", fake_spawn)
        assert client.patch(f"/api/v1/stories/{kid.id}", json={"model": MODEL}).status_code == 200
        assert client.post(f"/api/v1/stories/{kid.id}/queue").status_code == 200
        _wait_for_status(client, kid.id, "human_review", 60)
        assert seen, "child spec prompt had no References block"
        assert "## Goal" in seen[0][1]
    finally:
        client.__exit__(None, None, None)


def _direct_prep(client, tmp_path, **extra):
    root = tmp_path / "direct"
    root.mkdir()
    proj = client.post("/api/v1/projects", json={"name": "direct", "root": str(root)}).json()
    res = client.post(
        "/api/v1/stories",
        json={"title": "prep", "project_id": proj["id"], "kind": "prep", **extra},
    )
    assert res.status_code == 201, res.text
    return res.json(), proj


def test_child_inherits_parent_epic(client, tmp_path):
    from app.prep_children import create_child

    (tmp_path / "pre").mkdir()
    pre = client.post("/api/v1/projects", json={"name": "pre", "root": str(tmp_path / "pre")})
    epic_id = client.post(
        "/api/v1/epics", json={"title": "e", "projects": [pre.json()["id"]]}
    ).json()["id"]
    parent, proj = _direct_prep(client, tmp_path, epic_id=epic_id)
    entry = {"title": "c", "description": "d", "depends_on": [parent["id"]]}
    child_id, err = create_child(client.app.state.engine, parent["id"], entry)
    assert err is None
    child = client.get(f"/api/v1/stories/{child_id}").json()
    assert child["epic_id"] == epic_id
    assert not [e for e in _events(client, child_id) if e["kind"] == "note"]


def test_parent_without_epic_gets_children_in_the_maintenance_epic(client, tmp_path):
    from app.prep_children import create_child

    parent, proj = _direct_prep(client, tmp_path)
    for i in range(2):
        entry = {"title": f"c{i}", "description": "d", "depends_on": [parent["id"]]}
        child_id, err = create_child(client.app.state.engine, parent["id"], entry)
        assert err is None
        epic_id = client.get(f"/api/v1/stories/{child_id}").json()["epic_id"]
        assert [e["title"] for e in client.get("/api/v1/epics").json() if e["id"] == epic_id] == [
            "maintenance"
        ]
        assert [e for e in _events(client, child_id) if e["kind"] == "note"] == []
