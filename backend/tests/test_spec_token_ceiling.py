"""spec_token_ceiling: a Claude Code spec session past the ceiling is killed
and the story fails deliberately. No sleeps against a deadline: the tests wait
on a story status or an event."""

from __future__ import annotations

import json
import os
import stat
import threading

import pytest
from conftest import MINIMAL_SPEC
from headless_helpers import wait_for_status
from test_claude_code import stream_of, two_part_stream
from test_claude_code_phases import _spec_spawn, _story, _wait_spec
from test_headless import (
    _headless_client,
)
from test_pod_spec import SpecKube, no_local_cli, pod_client, pod_env  # noqa: F401

from app import headless as hx
from app import pods
from app.providers import claude_code as cc
from app.providers.gateway import LiteLLMGateway

CEILING = 1000
ERROR = (
    f"deliberate: token ceiling {CEILING} reached before a deliverable"
    " | missing: (unknown) | unblock: split the story or raise the ceiling"
)


def assistant(msg_id: str, tokens: int) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "id": msg_id,
                "usage": {
                    "input_tokens": tokens - 10, "output_tokens": 10,
                    "cache_creation_input_tokens": 0, "cache_read_input_tokens": 99999,
                },
            },
        }
    )


def _assert_ceiling_fail(story: dict, tokens: int) -> None:
    assert story["status"] == "failed"
    assert story["fail_kind"] == "deliberate"
    assert story["error"] == ERROR
    assert story["last_fail_tokens"] == tokens


def test_tally_counts_each_message_once_and_skips_cache_read():
    tally = hx.UsageTally()
    tally.feed(assistant("m1", 100))
    tally.feed(assistant("m1", 150))  # same message again: latest usage wins
    tally.feed("not json")
    assert tally.feed(assistant("m2", 50)) == 200


def _resolved():
    from types import SimpleNamespace

    return SimpleNamespace(
        provider=SimpleNamespace(id="claude-max"),
        canonical="claude-sonnet-5-5",
        model_id="claude-sonnet-5-5",
    )


def test_sessions_always_stream():
    msgs = [{"role": "user", "content": "x"}]
    argv, _, _ = cc.build_cli_session(_resolved(), "k", msgs, cli_tools="")
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in argv


def test_local_path_kills_the_session_and_fails_deliberately(tmp_path, monkeypatch, gateway):
    pidfile = tmp_path / "pid"
    script = tmp_path / "fake-claude"
    lines = "\n".join(f"echo '{assistant(f'm{i}', 600)}'" for i in range(3))
    script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\n{lines}\nexec sleep 3600\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    client = _headless_client(tmp_path, monkeypatch, gateway, spec_token_ceiling=CEILING)
    monkeypatch.setattr(hx, "CLAUDE_BIN", str(script))
    try:
        story, _ = _story(client, tmp_path)
        done = wait_for_status(client, story["id"], "failed")
        _assert_ceiling_fail(done, 1200)  # the second message crosses 1000
        pid = int(pidfile.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    finally:
        client.__exit__(None, None, None)


class CeilingKube(SpecKube):
    """Streams usage lines through on_output, then blocks until the in-pod
    kill exec arrives (as the real session would be killed)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.killed = threading.Event()
        self.on_output_seen: list[object] = []

    def exec(self, name, argv, stdin_bytes, on_output, timeout):
        if argv[:2] == ["sh", "-c"] and argv[2] == pods.KILL_SCRIPT:
            self.execs.append((argv, stdin_bytes))
            self.killed.set()
            return 0, "", ""
        if argv[:2] == ["sh", "-c"] and argv[2] == pods.HEADLESS_SCRIPT:
            self.on_output_seen.append(on_output)
            if on_output is not None:
                self.execs.append((argv, stdin_bytes))
                blob = "".join(assistant(f"m{i}", 600) + "\n" for i in range(3))
                on_output(blob[:50])  # chunks are re-split into lines
                on_output(blob[50:])
                assert self.killed.wait(30)
                return 137, "", ""
        return super().exec(name, argv, stdin_bytes, on_output, timeout)


def test_pod_path_kills_in_the_pod_and_fails_deliberately(
    tmp_path, monkeypatch, gateway, no_local_cli  # noqa: F811
):
    kube = CeilingKube()
    client = pod_client(tmp_path, monkeypatch, gateway, kube, spec_token_ceiling=CEILING)
    try:
        story, _ = _story(client, tmp_path)
        done = wait_for_status(client, story["id"], "failed")
        # the exec reader keeps draining while the kill runs: the real tally
        _assert_ceiling_fail(done, 1800)
        assert any(a[:3] == ["sh", "-c", pods.KILL_SCRIPT] for a, _ in kube.execs)
        assert not no_local_cli
    finally:
        client.__exit__(None, None, None)


def test_ceiling_zero_changes_nothing(tmp_path, monkeypatch, gateway, no_local_cli):  # noqa: F811
    kube = CeilingKube()
    kube.results = [json.dumps({"type": "result", "is_error": False, "result": MINIMAL_SPEC,
                                "usage": {"input_tokens": 4, "output_tokens": 9}})]
    client = pod_client(tmp_path, monkeypatch, gateway, kube, spec_token_ceiling=0)
    try:
        story, _ = _story(client, tmp_path)
        assert "## Goal" in _wait_spec(client, story["id"])["spec"]
        wait_for_status(client, story["id"], "human_review")
        assert kube.on_output_seen == [None, None]  # spec, then the AI spec review
    finally:
        client.__exit__(None, None, None)


def test_ceiling_zero_local_path_uses_spawn(tmp_path, monkeypatch, gateway):
    calls = _spec_spawn(monkeypatch)
    client = _headless_client(tmp_path, monkeypatch, gateway, spec_token_ceiling=0)
    try:
        story, _ = _story(client, tmp_path)
        _wait_spec(client, story["id"])
        argv = calls[0]["argv"]
        assert argv[argv.index("--output-format") + 1] == "stream-json"
    finally:
        client.__exit__(None, None, None)


SPEC_HEAD, SPEC_TAIL = MINIMAL_SPEC[:20], MINIMAL_SPEC[20:]


def test_local_spec_over_two_messages_is_stored_whole(tmp_path, monkeypatch, gateway):
    script = tmp_path / "fake-claude"
    (tmp_path / "stream").write_text(two_part_stream(SPEC_HEAD, SPEC_TAIL))
    script.write_text(f"#!/bin/sh\ncat > /dev/null\ncat {tmp_path / 'stream'}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    client = _headless_client(tmp_path, monkeypatch, gateway, spec_token_ceiling=CEILING)
    monkeypatch.setattr(hx, "CLAUDE_BIN", str(script))
    try:
        story, _ = _story(client, tmp_path)
        spec = _wait_spec(client, story["id"])["spec"]
        assert MINIMAL_SPEC.strip() in spec
    finally:
        client.__exit__(None, None, None)


def _cut(text: str) -> bytes:
    return stream_of(result=text, stop_reason="max_tokens").encode()


def test_an_incomplete_spec_fails_without_nudge_or_review(tmp_path, monkeypatch, gateway):
    calls: list[object] = []

    async def spawn(argv, **kw):
        calls.append(argv)
        return 0, _cut(MINIMAL_SPEC), b""

    monkeypatch.setattr(cc, "_spawn", spawn)
    client = _headless_client(
        tmp_path, monkeypatch, gateway, spec_token_ceiling=0, spec_max_output_tokens=40100
    )
    try:
        story, _ = _story(client, tmp_path)
        done = wait_for_status(client, story["id"], "failed")
        assert done["error"] == "answer over the output limit (40100, spec_max_output_tokens)"
        assert not done["spec"] and done["spec_version"] == story["spec_version"]
        assert len(calls) == 1
    finally:
        client.__exit__(None, None, None)


def test_an_incomplete_ai_spec_review_fails_and_stores_no_review(tmp_path, monkeypatch, gateway):
    outs = [stream_of(result=MINIMAL_SPEC).encode(), _cut("VERDICT: APPROVED")]

    async def spawn(argv, **kw):
        return 0, outs.pop(0), b""

    monkeypatch.setattr(cc, "_spawn", spawn)
    client = _headless_client(tmp_path, monkeypatch, gateway, spec_token_ceiling=0)
    runner = client.app.state.story_runner
    runner.gateway = LiteLLMGateway(runner.registry, max_output_tokens=1234)
    try:
        story, _ = _story(client, tmp_path)
        done = wait_for_status(client, story["id"], "failed")
        assert done["error"] == "answer over the output limit (1234, FUBALA_MAX_OUTPUT_TOKENS)"
        assert not done["ai_review"] and not outs
    finally:
        client.__exit__(None, None, None)
