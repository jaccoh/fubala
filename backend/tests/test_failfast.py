"""Fail fast: a spec or coder session ends the run on purpose.

`parse_fail` unit tests, the prompt wiring, and the shared assertions the
per-path tests (app-gateway spec and headless coder here; pod and CLI spec in
their own files) use. Live model behaviour is not reproducible here: every path is
driven by a fake that emits the block.
"""

import time

from conftest import MINIMAL_SPEC, FakeGateway
from test_headless import (
    _events,
    _headless_client,
    _init_repo,
    _notes,
    _seed_provider,
    _wait_for_status,
)

from app.failfast import (
    FAIL_FAST_RULES,
    FAIL_MARKER,
    FIRST_PASS_RULE,
    parse_fail,
    with_fail_rules,
)
from app.headless import build_prompt, with_rules
from app.runner import CODER_PROMPT, PROMPTS_DIR

SPEC_PROMPT_PATH = PROMPTS_DIR / "spec_writer.md"

REASON = "the spec names a table that does not exist"
MISSING = "the design row for table widgets"
UNBLOCK = "add the widgets design row to the story"
FAIL_TEXT = (
    f"I cannot finish this.\n\n{FAIL_MARKER}\n"
    f"reason: {REASON}\nmissing: {MISSING}\nunblock: {UNBLOCK}"
)


# ---- parse_fail --------------------------------------------------------------


def test_tail_block_matches():
    fail = parse_fail(FAIL_TEXT + "\n\n")
    assert fail is not None
    assert (fail.reason, fail.missing, fail.unblock) == (REASON, MISSING, UNBLOCK)


def test_missing_fields_become_not_stated():
    fail = parse_fail(f"x\n{FAIL_MARKER}\nreason: only this")
    assert fail is not None
    assert fail.missing == fail.unblock == "(not stated)"
    assert parse_fail(FAIL_MARKER).reason == "(not stated)"


def test_mention_in_the_middle_does_not_match():
    assert parse_fail(f"Use {FAIL_MARKER} to stop.\nThen carry on.\n") is None
    assert parse_fail(f"{FAIL_MARKER}\nreason: r\n\nBut then I went on and finished.") is None
    # a spec quoting the block in a code fence
    assert parse_fail(f"```\n{FAIL_MARKER}\nreason: r\n```\n") is None
    assert parse_fail(MINIMAL_SPEC + f"\nmentions {FAIL_MARKER}") is None
    assert parse_fail("") is None and parse_fail(None) is None


def test_run_tests_marker_still_wins():
    assert parse_fail(f"{FAIL_MARKER}\nreason: r\nFUBALA_RUN_TESTS") is None
    assert parse_fail("Wrote it.\n\nFUBALA_RUN_TESTS\n") is None


# ---- prompts -----------------------------------------------------------------


def test_rules_are_short_and_in_every_prompt():
    assert len(FAIL_FAST_RULES.splitlines()) <= 14
    assert FAIL_FAST_RULES in CODER_PROMPT.read_text()
    assert FAIL_FAST_RULES in SPEC_PROMPT_PATH.read_text()
    assert FAIL_FAST_RULES in with_rules("=== CODE REQUEST ===")
    assert FAIL_FAST_RULES in build_prompt(title="t", spec="s")
    # idempotent, and added to an override that lacks it
    assert with_fail_rules(with_fail_rules("custom")) == with_fail_rules("custom")
    assert FAIL_FAST_RULES in with_fail_rules("custom")


def test_runtime_system_prompts_carry_the_rules(tmp_path, monkeypatch):
    class Gw(FakeGateway):
        async def stream_chat(self, **kw):
            async for e in super().stream_chat(**kw):
                yield e

    gw = Gw()
    client = _headless_client(tmp_path, monkeypatch, gw, "ok", app_gateway=gw)
    try:
        model = _seed_provider(client)
        client.patch("/api/v1/settings", json={"spec_writer_prompt": "OVERRIDE"})
        proj = client.post(
            "/api/v1/projects", json={"name": "d", "root": _init_repo(tmp_path / "p")}
        ).json()
        story = client.post(
            "/api/v1/stories",
            json={"title": "t", "project_id": proj["id"], "model": model},
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")
        _wait_for_status(client, story["id"], "human_review", 60)
        spec_call = next(
            c for c in gw.calls if str(c["messages"][-1]["content"]).startswith("=== SPEC")
        )
        system = spec_call["messages"][0]["content"]
        assert system.startswith("OVERRIDE")
        assert FAIL_FAST_RULES in system
    finally:
        client.__exit__(None, None, None)


# ---- shared per-path assertions ---------------------------------------------


def assert_deliberate(client, sid: str, *, tokens: int | None = None, phase: str):
    final = client.get(f"/api/v1/stories/{sid}").json()
    assert final["status"] == "failed", final
    assert final["fail_kind"] == "deliberate"
    assert final["error"] == f"deliberate: {REASON} | missing: {MISSING} | unblock: {UNBLOCK}"
    assert final["deliberate_fail_count"] == 1
    assert final["last_fail_tokens"] and final["last_fail_tokens"] > 0
    if tokens is not None:
        assert final["last_fail_tokens"] == tokens
    notes = [n["body"] for n in _notes(client, sid)]
    assert any(REASON in b and MISSING in b for b in notes), notes
    events = [e["data"] for e in _events(client, sid, "note") if e["data"].get("deliberate_fail")]
    assert len(events) == 1
    assert events[0]["phase"] == phase
    assert events[0]["reason"] == REASON and events[0]["missing"] == MISSING
    assert events[0]["unblock"] == UNBLOCK and events[0]["tokens"] == final["last_fail_tokens"]
    # no backoff, no requeue: it stays failed and no status event goes back to queued
    time.sleep(0.5)
    again = client.get(f"/api/v1/stories/{sid}").json()
    assert again["status"] == "failed"
    queued = [
        e for e in _events(client, sid, "status")
        if e["data"].get("to") == "queued" and e["data"].get("note")
    ]
    assert queued == []
    return final


# ---- spec and headless coder paths --------------------------------------------------------------


class FailingGateway(FakeGateway):
    """Spec requests answer with a fail block or a minimal spec; the rest gets ok."""

    def __init__(self, *, fail_spec: bool):
        super().__init__()
        self.fail_spec = fail_spec

    async def stream_chat(
        self, *, model, messages, tools=None, max_output_tokens=None, effort=None
    ):
        from app.providers import Delta, Usage

        self.calls.append({"model": model, "messages": messages})
        last = messages[-1].get("content") if messages else ""
        last = last if isinstance(last, str) else ""
        if last.startswith("=== SPEC REQUEST ===") and not self.fail_spec:
            yield Delta(text=MINIMAL_SPEC)
        elif last.startswith("=== SPEC REQUEST ==="):
            yield Delta(text=FAIL_TEXT)
        else:
            yield Delta(text="ok")
        yield Usage(prompt_tokens=30, completion_tokens=12)


def _headless_story(client, tmp_path) -> str:
    proj = client.post(
        "/api/v1/projects", json={"name": "d", "root": _init_repo(tmp_path / "p")}
    ).json()
    story = client.post(
        "/api/v1/stories",
        json={
            "title": "pump",
            "project_id": proj["id"],
            "model": "echo/dev",
            "execution": "headless",
        },
    ).json()
    client.post(f"/api/v1/stories/{story['id']}/queue")
    return story["id"]


def test_spec_fails_deliberately(tmp_path, monkeypatch):
    gw = FailingGateway(fail_spec=True)
    client = _headless_client(tmp_path, monkeypatch, gw, "ok", app_gateway=gw)
    try:
        sid = _headless_story(client, tmp_path)
        _wait_for_status(client, sid, "failed", 60)
        final = assert_deliberate(client, sid, tokens=42, phase="spec")
        assert final["spec"] in (None, "")
        spec_calls = [
            c for c in gw.calls if str(c["messages"][-1]["content"]).startswith("=== SPEC")
        ]
        assert len(spec_calls) == 1  # no nudge
    finally:
        client.__exit__(None, None, None)


def test_headless_coder_fails_deliberately(tmp_path, monkeypatch):
    gw = FailingGateway(fail_spec=False)
    client = _headless_client(tmp_path, monkeypatch, None, "failblock", app_gateway=gw)
    try:
        sid = _headless_story(client, tmp_path)
        _wait_for_status(client, sid, "human_review", 60)
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        _wait_for_status(client, sid, "failed", 60)
        assert_deliberate(client, sid, tokens=240, phase="coder")
        rounds = [
            e for e in _events(client, sid, "note")
            if e["data"].get("executor") == "headless" and "outcome" in e["data"]
        ]
        assert [r["data"]["outcome"] for r in rounds] == ["fail"]  # one round, no fix round
        assert not [
            c for c in gw.calls if str(c["messages"][-1]["content"]).startswith("=== CODE")
        ]
    finally:
        client.__exit__(None, None, None)


def test_crash_fail_is_not_deliberate(tmp_path, monkeypatch):
    class Boom(FakeGateway):
        async def stream_chat(self, **kw):
            raise RuntimeError("boom")
            yield

    client = _headless_client(tmp_path, monkeypatch, None, "ok", app_gateway=Boom())
    try:
        sid = _headless_story(client, tmp_path)
        final = _wait_for_status(client, sid, "failed", 60)
        assert final["fail_kind"] is None
        assert final["deliberate_fail_count"] == 0 and final["last_fail_tokens"] is None
    finally:
        client.__exit__(None, None, None)


def test_headless_crash_fail_is_marked_and_not_counted(tmp_path, monkeypatch):
    client = _headless_client(tmp_path, monkeypatch, None, "crash")
    try:
        _seed_provider(client)
        sid = _headless_story(client, tmp_path)
        _wait_for_status(client, sid, "human_review", 60)
        client.post(f"/api/v1/stories/{sid}/approve", json={"by": "t"})
        final = _wait_for_status(client, sid, "failed", 120)
        assert final["fail_kind"] == "headless_crash"
        assert final["deliberate_fail_count"] == 0 and final["last_fail_tokens"] is None
        assert "headless exit 3: no result event; ran " in final["error"]
        assert "(no stderr)" not in final["error"]
        for part in ("tool calls", "exited", "model "):
            assert part in final["error"]
        crashes = [
            e["data"] for e in _events(client, sid, "note") if e["data"].get("headless_crash")
        ]
        assert len(crashes) == 1
        assert crashes[0]["reason"] == final["error"]
        assert (crashes[0]["transcript_path"] or "").endswith(".jsonl")
        assert crashes[0]["feedback"] is False
        assert "model" in crashes[0] and crashes[0]["exit_code"] == 3
        assert final["fail_kind"] != "deliberate"
    finally:
        client.__exit__(None, None, None)


def test_retry_clears_fail_kind_and_keeps_the_count(tmp_path, monkeypatch):
    gw = FailingGateway(fail_spec=True)
    client = _headless_client(tmp_path, monkeypatch, gw, "ok", app_gateway=gw)
    try:
        sid = _headless_story(client, tmp_path)
        _wait_for_status(client, sid, "failed", 60)
        # scheduler hard-off: a tick must not re-pick the story and fail it again
        client.portal.call(client.app.state.story_runner.stop)
        res = client.post(f"/api/v1/stories/{sid}/queue")
        assert res.status_code == 200, res.text
        back = client.get(f"/api/v1/stories/{sid}").json()
        assert back["status"] != "failed"
        assert back["fail_kind"] is None
        assert back["deliberate_fail_count"] == 1
    finally:
        client.__exit__(None, None, None)


def test_mcp_summary_names_the_deliberate_fail():
    from app.mcp_tools import _story_summary

    text = _story_summary({
        "id": "i", "title": "t", "status": "failed", "fail_kind": "deliberate",
        "error": f"deliberate: {REASON} | missing: {MISSING} | unblock: {UNBLOCK}",
    })
    assert f"deliberate fail: {REASON}" in text
    assert "deliberate fail" not in _story_summary(
        {"id": "i", "title": "t", "status": "failed", "error": "boom"}
    )


def test_first_pass_rule_in_every_prompt():
    assert FAIL_FAST_RULES.splitlines()[1] == FIRST_PASS_RULE
    assert FIRST_PASS_RULE in CODER_PROMPT.read_text()
    assert FIRST_PASS_RULE in SPEC_PROMPT_PATH.read_text()
    assert FIRST_PASS_RULE in with_rules("=== CODE REQUEST ===")
    assert FIRST_PASS_RULE in build_prompt(title="t", spec="s")
    assert FIRST_PASS_RULE in with_fail_rules("custom")
