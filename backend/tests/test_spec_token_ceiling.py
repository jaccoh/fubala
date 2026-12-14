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
from test_claude_code_phases import _spec_spawn, _story, _wait_spec
from test_headless import _headless_client, _wait_for_status
from test_pod_spec import SpecKube, no_local_cli, pod_client, pod_env  # noqa: F401

from app import headless as hx
from app import pods
from app.providers import claude_code as cc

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
    result = json.dumps({"type": "result", "result": "x"})
    tally.feed(result)
    assert tally.result_line == result


def _resolved():
    from types import SimpleNamespace

    return SimpleNamespace(
        provider=SimpleNamespace(id="claude-max"),
        canonical="claude-sonnet-5-5",
        model_id="claude-sonnet-5-5",
    )


def test_stream_flag_only_changes_the_output_format():
    msgs = [{"role": "user", "content": "x"}]
    plain, _, _ = cc.build_cli_session(_resolved(), "k", msgs, cli_tools="")
    streamed, _, _ = cc.build_cli_session(_resolved(), "k", msgs, cli_tools="", stream=True)
    assert plain[plain.index("--output-format") + 1] == "json"
    assert "stream-json" not in plain and "--verbose" not in plain
    assert streamed[streamed.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in streamed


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
        done = _wait_for_status(client, story["id"], "failed", 60)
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
        done = _wait_for_status(client, story["id"], "failed", 60)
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
        assert kube.on_output_seen == [None]
    finally:
        client.__exit__(None, None, None)


def test_ceiling_zero_local_path_uses_spawn_and_json(tmp_path, monkeypatch, gateway):
    calls = _spec_spawn(monkeypatch)
    client = _headless_client(tmp_path, monkeypatch, gateway, spec_token_ceiling=0)
    try:
        story, _ = _story(client, tmp_path)
        _wait_spec(client, story["id"])
        argv = calls[0]["argv"]
        assert argv[argv.index("--output-format") + 1] == "json"
        assert "stream-json" not in argv
    finally:
        client.__exit__(None, None, None)
