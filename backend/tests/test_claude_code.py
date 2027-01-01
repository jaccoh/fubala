"""Claude Max (Claude Code OAuth) provider: kind `claude_code`.

A Max subscription token (`sk-ant-oat01-...`) cannot be used as an API key,
so the provider runs entirely through the Claude Code CLI: the code phase
gets CLAUDE_CODE_OAUTH_TOKEN in its child env, and every other phase (spec,
AI review, chat) is a non-interactive `claude -p` completion. No real CLI and
no real token is used here: the subprocess is mocked or a fake `claude`.
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from app import headless as hx
from app import runner
from app.headless import HeadlessConfig
from app.presets import PRESETS
from app.providers import claude_code as cc
from app.providers.gateway import (
    Delta,
    GatewayError,
    LiteLLMGateway,
    OutputLimitError,
    Usage,
)

TOKEN = "sk-ant-oat01-test-token-do-not-leak-0123456789"


def _provider(kind: str = "claude_code"):
    return SimpleNamespace(
        id="claude-max", kind=kind, litellm_prefix=None, base_url=None,
        api_key=TOKEN, env_key=None,
    )


def _resolved(kind: str = "claude_code"):
    return SimpleNamespace(
        provider=_provider(kind), model_id="claude-sonnet-5-5", skill="medium",
        cost="medium", canonical="claude-max/claude-sonnet-5-5",
    )


class _Registry:
    def __init__(self, kind: str = "claude_code"):
        self.kind = kind

    def resolve(self, canonical):
        return _resolved(self.kind)

    def effective_key(self, provider):
        return provider.api_key


def _ok_json(text: str = "hello", **extra) -> bytes:
    body = {
        "type": "result", "subtype": "success", "is_error": False, "result": text,
        "usage": {"input_tokens": 7, "output_tokens": 3,
                  "cache_read_input_tokens": 5, "cache_creation_input_tokens": 0},
    }
    body.update(extra)
    return json.dumps(body).encode()


def _mock_spawn(monkeypatch, *, rc: int = 0, out: bytes = b"", err: bytes = b""):
    seen: dict = {}

    async def fake_spawn(argv, *, env, cwd, stdin, timeout):
        seen.update(argv=argv, env=env, cwd=cwd, stdin=stdin, timeout=timeout)
        return rc, out, err

    monkeypatch.setattr(cc, "_spawn", fake_spawn)
    return seen


async def _collect(gw, messages, **kw):
    return [e async for e in gw.stream_chat(model="claude-max/claude-sonnet-5-5",
                                            messages=messages, **kw)]


def _run(messages, **kw):
    return asyncio.run(_collect(LiteLLMGateway(_Registry()), messages, **kw))


# ---- preset ----------------------------------------------------------------


def test_preset_registers_the_kind_and_static_models():
    preset = PRESETS["claude-max"]
    assert preset["kind"] == "claude_code"
    assert preset["display_name"] == "Claude Max (Claude Code OAuth)"
    assert preset["base_url"] is None
    assert preset["env_key"] == "CLAUDE_CODE_OAUTH_TOKEN"
    models = {m["model_id"]: m["skill"] for m in preset["models"]}
    assert models == {
        "claude-opus-5-6": "high", "claude-sonnet-5-6": "medium",
        "claude-opus-5-5": "high", "claude-sonnet-5-5": "medium", "claude-haiku-5-5": "low",
    }


def test_create_from_preset_and_key_hint_only(client):
    # a fresh DB seeds the preset; an existing one gets it created by hand
    res = client.post("/api/v1/providers", json={"preset": "claude-max", "id": "max2"})
    assert res.status_code == 201, res.text
    assert res.json()["kind"] == "claude_code"
    res = client.post("/api/v1/providers/claude-max/key", json={"key": TOKEN})
    body = res.json()
    assert body["has_key"] is True
    assert body["key_hint"] == TOKEN[-4:]
    assert TOKEN not in json.dumps(client.get("/api/v1/providers").json())


def test_remote_model_routes_are_gone(client):
    # the SPA fallback answers 200 on unknown GETs when frontend/dist is built, so check the routes
    paths = {getattr(r, "path", "") for r in client.app.routes}
    assert not any(p.endswith(("/refresh_models", "/remote_models")) for p in paths)
    r = client.post("/api/v1/providers/claude-max/refresh_models", json={})
    assert r.status_code in (404, 405)


def test_kind_cannot_be_patched_to_a_removed_kind(client):
    res = client.patch("/api/v1/providers/claude-max", json={"kind": "openai_compatible"})
    assert res.status_code == 400


# ---- (a) code phase: child env ---------------------------------------------


def test_oauth_child_env_uses_the_oauth_token_only():
    config = HeadlessConfig(
        base_url=None, api_key=TOKEN, model="claude-max/claude-sonnet-5-5",
        small_fast_model="claude-max/claude-haiku-5-5", oauth=True,
    )
    env = hx._child_env(config)
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_BASE_URL" not in env
    assert env["ANTHROPIC_MODEL"] == "claude-sonnet-5-5"
    assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "claude-haiku-5-5"
    assert env["DISABLE_TELEMETRY"] == "1"


def test_oauth_never_sends_a_base_url_even_if_one_is_set():
    config = HeadlessConfig(
        base_url="https://api.z.ai/api/anthropic", api_key=TOKEN,
        model="claude-max/claude-sonnet-5-5", oauth=True,
    )
    assert "ANTHROPIC_BASE_URL" not in hx._child_env(config)


def test_api_key_child_env_is_unchanged():
    config = HeadlessConfig(
        base_url="https://api.z.ai/api/anthropic", api_key="sk-zai-x",
        model="zai/glm-5.3",
    )
    env = hx._child_env(config)
    assert env["ANTHROPIC_AUTH_TOKEN"] == "sk-zai-x"
    assert env["ANTHROPIC_BASE_URL"] == "https://api.z.ai/api/anthropic"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


# ---- (b) other phases: the CLI completion ----------------------------------


def test_success_streams_text_and_usage(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json("the spec"))
    events = _run([
        {"role": "system", "content": "You write specs."},
        {"role": "user", "content": "=== SPEC REQUEST ===\nmake it"},
    ])
    assert events[0] == Delta("the spec")
    assert events[1] == Usage(prompt_tokens=12, completion_tokens=3, finish_reason="stop")
    argv = seen["argv"]
    assert argv[:2] == [hx.CLAUDE_BIN, "-p"]
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert argv[argv.index("--tools") + 1] == ""
    assert argv[argv.index("--system-prompt") + 1] == "You write specs."
    # the prompt travels on stdin, never in argv
    assert seen["stdin"] == b"=== SPEC REQUEST ===\nmake it"
    assert "=== SPEC REQUEST ===" not in " ".join(argv)


def test_completion_env_is_the_oauth_env(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    _run([{"role": "user", "content": "hi"}], max_output_tokens=4096)
    env = seen["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN
    assert "ANTHROPIC_AUTH_TOKEN" not in env and "ANTHROPIC_BASE_URL" not in env
    assert env["ANTHROPIC_MODEL"] == "claude-sonnet-5-5"
    assert env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "4096"
    assert "FUBALA_DATABASE_PATH" not in env


def test_no_system_prompt_flag_without_a_system_message(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    _run([{"role": "user", "content": "hi"}])
    assert "--system-prompt" not in seen["argv"]


def test_multi_turn_history_is_flattened_onto_stdin(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    _run([
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ])
    text = seen["stdin"].decode()
    assert text.index("one") < text.index("two") < text.index("three")


def test_tools_are_not_supported_on_this_provider(monkeypatch):
    _mock_spawn(monkeypatch, out=_ok_json())
    with pytest.raises(GatewayError, match="tool"):
        _run([{"role": "user", "content": "hi"}], tools=[{"type": "function"}])


def test_max_tokens_stop_reason_maps_to_length(monkeypatch):
    _mock_spawn(monkeypatch, out=_ok_json(stop_reason="max_tokens"))
    with pytest.raises(OutputLimitError, match="FUBALA_MAX_OUTPUT_TOKENS"):
        _run([{"role": "user", "content": "hi"}])


@pytest.mark.parametrize(
    "text",
    [
        "API Error: 429 rate_limit_error",
        "You've hit your limit · resets 3pm",
        "Claude AI usage limit reached|1761700000",
        "5-hour limit reached",
    ],
)
def test_usage_limit_maps_to_the_rate_limit_path(monkeypatch, text):
    from app.runner import _is_infra_error, _is_rate_limit_error

    out = json.dumps({"type": "result", "is_error": True, "result": text}).encode()
    _mock_spawn(monkeypatch, rc=1, out=out)
    with pytest.raises(GatewayError) as exc:
        _run([{"role": "user", "content": "hi"}])
    assert _is_rate_limit_error(str(exc.value))
    # a rate limit must never read as an infrastructure failure
    assert not (_is_infra_error(str(exc.value)) and not _is_rate_limit_error(str(exc.value)))


def test_other_failure_is_a_plain_provider_error(monkeypatch):
    from app.runner import _is_rate_limit_error

    out = json.dumps({"type": "result", "is_error": True, "result": "model exploded"}).encode()
    _mock_spawn(monkeypatch, rc=1, out=out)
    with pytest.raises(GatewayError) as exc:
        _run([{"role": "user", "content": "hi"}])
    assert "model exploded" in str(exc.value)
    assert "[claude-max]" in str(exc.value)
    assert not _is_rate_limit_error(str(exc.value))


def test_non_json_output_and_stderr_is_an_error(monkeypatch):
    _mock_spawn(monkeypatch, rc=2, out=b"garbage", err=b"boom on stderr")
    with pytest.raises(GatewayError, match="boom on stderr"):
        _run([{"role": "user", "content": "hi"}])


def test_rate_limit_on_stderr_with_empty_stdout(monkeypatch):
    from app.runner import _is_rate_limit_error

    _mock_spawn(monkeypatch, rc=1, out=b"", err=b"API Error: 429 too many")
    with pytest.raises(GatewayError) as exc:
        _run([{"role": "user", "content": "hi"}])
    assert _is_rate_limit_error(str(exc.value))


def test_empty_result_text_is_an_error(monkeypatch):
    _mock_spawn(monkeypatch, out=_ok_json(""))
    with pytest.raises(GatewayError, match="empty"):
        _run([{"role": "user", "content": "hi"}])


def test_missing_binary_is_a_provider_error(monkeypatch):
    monkeypatch.setattr(cc.hx, "CLAUDE_BIN", "claude-does-not-exist-xyz")
    with pytest.raises(GatewayError, match="not found"):
        _run([{"role": "user", "content": "hi"}])


def test_real_subprocess_roundtrip_with_a_fake_claude(tmp_path, monkeypatch):
    """The real _spawn: stdin reaches the child, the env is the closed one."""
    script = tmp_path / "claude"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "prompt = sys.stdin.read()\n"
        "seen = sorted(k for k in os.environ if k.startswith(('ANTHROPIC', 'CLAUDE_CODE_OAUTH')))\n"
        "print(json.dumps({'type': 'result', 'is_error': False,\n"
        "  'result': prompt + '|' + ','.join(seen), 'usage': {}}))\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    events = _run([{"role": "user", "content": "ping"}])
    assert events[0].text.startswith("ping|")
    assert "CLAUDE_CODE_OAUTH_TOKEN" in events[0].text
    assert "ANTHROPIC_AUTH_TOKEN" not in events[0].text


def test_unsupported_kinds_raise_a_visible_error(monkeypatch):
    """litellm / openai_compatible never touch the CLI."""
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    gw = LiteLLMGateway(_Registry("litellm"))
    with pytest.raises(GatewayError, match="no longer supported"):
        asyncio.run(_collect(gw, [{"role": "user", "content": "hi"}]))
    assert "argv" not in seen


# ---- (c) the token never leaks ---------------------------------------------


def test_token_echoed_back_is_redacted_from_results_and_errors(monkeypatch):
    _mock_spawn(monkeypatch, out=_ok_json(f"here is {TOKEN} ok"))
    events = _run([{"role": "user", "content": "hi"}])
    assert TOKEN not in events[0].text

    out = json.dumps({"type": "result", "is_error": True, "result": f"bad {TOKEN}"}).encode()
    _mock_spawn(monkeypatch, rc=1, out=out, err=f"stderr {TOKEN}".encode())
    with pytest.raises(GatewayError) as exc:
        _run([{"role": "user", "content": "hi"}])
    assert TOKEN not in str(exc.value)


def test_unusual_token_shape_is_redacted_by_literal(monkeypatch):
    """A token the generic patterns do not know is swept by exact match."""
    odd = "opaque-oauth-credential-value"
    registry = _Registry()
    registry.effective_key = lambda provider: odd
    _mock_spawn(monkeypatch, out=_ok_json(f"leak {odd}"))
    events = asyncio.run(_collect(LiteLLMGateway(registry), [{"role": "user", "content": "hi"}]))
    assert odd not in events[0].text


def test_token_never_reaches_argv_or_logs(monkeypatch, caplog):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    with caplog.at_level(logging.DEBUG):
        _run([{"role": "user", "content": "hi"}])
    assert TOKEN not in " ".join(seen["argv"])
    assert TOKEN not in caplog.text
    assert TOKEN not in seen["stdin"].decode()


# ---- --effort per phase ----------------------------------------------------


def _flag_value(argv, flag):
    return argv[argv.index(flag) + 1]


def test_completion_passes_effort_to_the_cli(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    _run([{"role": "user", "content": "hi"}], effort="high")
    assert _flag_value(seen["argv"], "--effort") == "high"


@pytest.mark.parametrize("effort", [None, ""])
def test_no_effort_means_no_flag(monkeypatch, effort):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    _run([{"role": "user", "content": "hi"}], effort=effort)
    assert "--effort" not in seen["argv"]


def test_effort_kwarg_is_optional_for_the_gateway(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    _run([{"role": "user", "content": "hi"}])
    assert "--effort" not in seen["argv"]


def test_cli_agent_session_passes_effort_and_keeps_its_other_flags(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json("spec"))
    text, _ = asyncio.run(
        cc.run_cli_agent(
            _resolved(), TOKEN, [{"role": "user", "content": "spec it"}],
            cwd="/tmp", effort="medium", max_turns=5,
        )
    )
    assert text == "spec"
    argv = seen["argv"]
    assert _flag_value(argv, "--effort") == "medium"
    assert _flag_value(argv, "--tools") == "Read,Grep,Glob"
    assert "--max-turns" in argv


def test_non_claude_code_kinds_never_see_effort(monkeypatch):
    seen = _mock_spawn(monkeypatch, out=_ok_json())
    gw = LiteLLMGateway(_Registry("litellm"))
    with pytest.raises(GatewayError, match="no longer supported"):
        asyncio.run(_collect(gw, [{"role": "user", "content": "hi"}], effort="high"))
    assert "argv" not in seen  # the CLI was never spawned


def test_headless_argv_carries_effort_for_oauth_only():
    def argv(**kw):
        config = HeadlessConfig(
            base_url=None, api_key=TOKEN, model="claude-max/claude-sonnet-5-5", **kw
        )
        return hx.child_argv("go", config)

    assert _flag_value(argv(oauth=True, effort="medium"), "--effort") == "medium"
    assert "--effort" not in argv(oauth=True, effort="")
    assert "--effort" not in argv(oauth=True)
    # an API-key provider's argv is unchanged even if an effort leaks in
    assert "--effort" not in argv(oauth=False, effort="medium")


def test_claude_max_5h_limit_text_is_a_rate_limit():
    err = cc._fail("claude-max", "You've hit your 5-hour limit · resets 7pm (UTC)", "tok")
    assert "rate limit" in str(err)


@pytest.mark.parametrize(
    "text",
    [
        "You've reached your Fable limit. Switch to another model to continue.",
        "You\u2019ve reached your Opus limit.",
    ],
)
def test_one_model_limit_text_is_a_rate_limit(text):
    err = cc._fail("claude-max", text, "tok", model="claude-max/claude-opus-5-5")
    assert str(err).startswith("[claude-max] rate limit: ")
    assert hx.MODEL_LIMIT_RE.search(str(err)).group(1) in ("Fable", "Opus")


# ---- answers spread over several messages -----------------------------------


def _msg(msg_id: str, *blocks, stop: str | None = None, parent: str | None = None) -> dict:
    content = [{"type": "text", "text": b} if isinstance(b, str) else b for b in blocks]
    return {
        "type": "assistant", "parent_tool_use_id": parent,
        "message": {"id": msg_id, "content": content, "stop_reason": stop},
    }


def stream_of(*events: dict, result: str, **extra) -> str:
    """A constructed stream-json session ending in its `result` event."""
    last = json.loads(_ok_json(result, **extra))
    return "".join(json.dumps(e) + "\n" for e in (*events, last))


def two_part_stream(head: str, tail: str) -> str:
    return stream_of(_msg("m1", head), _msg("m2", tail), result=tail)


def _text_of(out: str, **kw) -> str:
    return cc.parse_cli_result("p", TOKEN, 0, out, "", **kw)[0]


def test_an_answer_split_mid_word_is_joined():
    out = two_part_stream("## Goal\nrem", "ove known_wrong from both files.\n")
    assert _text_of(out) == "## Goal\nremove known_wrong from both files.\n"
    array = json.dumps([json.loads(line) for line in out.splitlines()])
    assert _text_of(array) == _text_of(out)


def test_text_before_a_tool_call_or_result_and_subagent_text_is_left_out():
    tool = {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}
    done = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]}}
    resume = {"type": "user", "message": {"content": "Resume."}}
    out = stream_of(
        _msg("m0", "Let me look.", tool), done, _msg("m1", "first half, "), resume,
        _msg("sub", "subagent noise", parent="t1"), _msg("m2", "second half"),
        result="second half",
    )
    assert _text_of(out) == "first half, second half"
    out = stream_of(_msg("m0", "Narration."), done, _msg("m1", "answer"), result="answer")
    assert _text_of(out) == "answer"


def test_repeated_events_and_blocks_of_one_message_do_not_join():
    once = {**_msg("m1", "one "), "uuid": "u1"}
    out = stream_of(once, once, _msg("m2", "two"), result="two")
    assert _text_of(out) == "one two"
    blocks = stream_of(_msg("m1", "a"), _msg("m1", "b"), result="  b\n")
    assert _text_of(blocks) == "  b\n"


def test_a_one_message_answer_is_the_result_verbatim():
    assert _text_of(stream_of(_msg("m1", "text"), result="\n text \n")) == "\n text \n"


@pytest.mark.parametrize(
    "out",
    [
        stream_of(_msg("m1", "head "), _msg("m2", "tail"), result="other"),
        two_part_stream('{"title": "a', 'b" oops\n'),
        two_part_stream("## Goal\nThe plan is", "## Goal\nThe plan is this."),
        two_part_stream("intro " + "0123456789" * 5, "0123456789" * 5 + " end"),
        stream_of(_msg("m1", "half"), result="half", stop_reason="length"),
        stream_of(_msg("m1", "half", stop="max_tokens"), result="half"),
        stream_of(
            result="API Error: exceeded the 32000 output token maximum", is_error=True
        ),
    ],
    ids=["suffix", "json-line", "restart", "overlap", "result-stop", "message-stop", "error"],
)
def test_an_uncertain_or_cut_answer_is_over_the_limit(out):
    with pytest.raises(OutputLimitError, match="answer over the output limit"):
        _text_of(out)


def test_the_output_limit_error_names_the_limit_and_setting():
    error = stream_of(result="set CLAUDE_CODE_MAX_OUTPUT_TOKENS", is_error=True)
    with pytest.raises(OutputLimitError) as e:
        _text_of(error)
    assert str(e.value) == (
        "answer over the output limit (CLI default, "
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS, no Fubala setting)"
    )
    with pytest.raises(OutputLimitError, match=r"\(32000, CLAUDE_CODE"):
        _text_of(stream_of(result="the 32000 output token maximum", is_error=True))


def test_a_stream_without_a_result_never_quotes_stream_content():
    out = json.dumps(_msg("m1", "HTTP 429 rate limit")) + "\n"
    with pytest.raises(GatewayError) as e:
        cc.parse_cli_result("p", TOKEN, 3, out, "")
    assert "exit code 3" in str(e.value) and "429" not in str(e.value)


def test_a_limit_that_looks_like_a_marker_is_still_hard():
    from app.runner import classify_provider_error

    for limit in (40100, 1302):
        error = OutputLimitError(f"answer over the output limit ({limit}, x)")
        assert classify_provider_error(error) == "hard"


# ---- a late stdin must not reach the CLI as an empty prompt ------------------

NO_PROMPT_TEXT = (
    "Warning: no stdin data received in 3s, proceeding without it. If piping from "
    "a slow command, redirect stdin explicitly: < /dev/null to skip, or wait longer.\n"
    "Error: Input must be provided either through stdin or as a prompt argument "
    "when using --print"
)


def install_impatient_claude(tmp_path, monkeypatch) -> None:
    """A fake `claude` on PATH that, like the real one, waits 3s for stdin and
    then fails with NO_PROMPT_TEXT; otherwise it echoes the prompt (an AI review
    prompt is approved)."""
    script = tmp_path / "claude"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, select, sys\n"
        "if not select.select([sys.stdin], [], [], 3)[0]:\n"
        f"    sys.exit({NO_PROMPT_TEXT!r})\n"
        "prompt = sys.stdin.read()\n"
        "if prompt.startswith('=== AI REVIEW REQUEST ==='):\n"
        "    prompt = 'looks right\\n\\nVERDICT: APPROVED'\n"
        "print(json.dumps({'type': 'result', 'is_error': False,\n"
        "                  'result': prompt, 'usage': {}}))\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def stall_after_spawn(monkeypatch, *, nth: int = 1, seconds: float = 4.0) -> None:
    """Block the event loop right after the `nth` CLI child was started."""
    real = asyncio.create_subprocess_exec
    spawned: list[str] = []

    async def stalled(*argv, **kw):
        proc = await real(*argv, **kw)
        if argv[0] == hx.CLAUDE_BIN:
            spawned.append(argv[0])
            if len(spawned) == nth:
                time.sleep(seconds)  # deliberately blocking: the loop lag
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stalled)


@pytest.mark.parametrize("token_ceiling", [0, 1000], ids=["spawn", "spawn_streaming"])
def test_a_stalled_loop_still_delivers_the_whole_prompt(tmp_path, monkeypatch, token_ceiling):
    install_impatient_claude(tmp_path, monkeypatch)
    stall_after_spawn(monkeypatch)
    prompt = "x" * 200_000 + "end"  # more than a pipe buffer holds
    text, _usage = asyncio.run(
        cc.run_cli_agent(
            _resolved(), TOKEN, [{"role": "user", "content": prompt}],
            cwd=None, token_ceiling=token_ceiling,
        )  # fmt: skip
    )
    assert text == prompt


def test_the_missing_prompt_error_is_named_and_retried(monkeypatch):
    _mock_spawn(monkeypatch, rc=1, err=NO_PROMPT_TEXT.encode())
    with pytest.raises(GatewayError) as e:
        _run([{"role": "user", "content": "hi"}])
    assert "started without its prompt (stdin arrived late)" in str(e.value)
    assert "Input must be provided" in str(e.value)
    assert runner.classify_provider_error(e.value) == "server_error"


def test_the_stdin_warning_alone_stays_a_hard_error(monkeypatch):
    warning = NO_PROMPT_TEXT.split("\n")[0] + "\nError: something else"
    _mock_spawn(monkeypatch, rc=1, err=warning.encode())
    with pytest.raises(GatewayError) as e:
        _run([{"role": "user", "content": "hi"}])
    assert "started without its prompt" not in str(e.value)
    assert runner.classify_provider_error(e.value) == "hard"


# ---- the shared CLI start ---------------------------------------------------


@pytest.fixture(params=["spawn", "spawn_streaming"])
def start_case(request, tmp_path, monkeypatch):
    """One real caller of the CLI start, with every temp file it opens recorded
    and, after the case, checked to be closed and gone."""
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    real = tempfile.TemporaryFile
    files: list = []

    def recording(*args, **kwargs):
        files.append(real(*args, **kwargs))
        return files[-1]

    monkeypatch.setattr(tempfile, "TemporaryFile", recording)

    async def call(argv, stdin: bytes):
        kwargs = dict(env={}, cwd=str(tmp_path), stdin=stdin, timeout=60.0)
        if request.param == "spawn":
            return await cc._spawn(argv, **kwargs)
        return await cc._spawn_streaming(argv, ceiling=10**9, **kwargs)

    def assert_file_gone():
        assert len(files) == 1
        assert files[0].closed
        assert list(temp_dir.iterdir()) == []

    return SimpleNamespace(call=call, assert_file_gone=assert_file_gone)


def test_cli_start_delivers_the_prompt_on_stdin_only(start_case, monkeypatch, caplog):
    real = asyncio.create_subprocess_exec
    argvs: list = []

    async def recording(*argv, **kw):
        argvs.append(argv)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    caplog.set_level(logging.DEBUG)
    # one line, over the default 64 KiB stream limit
    prompt = b"PROMPT-MARKER" + b"x" * 200_000
    echo = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"

    rc, out, _err = asyncio.run(start_case.call([sys.executable, "-c", echo], prompt))

    assert (rc, out) == (0, prompt)
    assert len(argvs) == 1
    assert not any("PROMPT-MARKER" in arg for arg in argvs[0])
    assert "PROMPT-MARKER" not in caplog.text
    start_case.assert_file_gone()


def test_cli_start_failure_removes_the_prompt_file(start_case, tmp_path):
    with pytest.raises(FileNotFoundError):
        asyncio.run(start_case.call([str(tmp_path / "no-such-claude")], b"prompt"))
    start_case.assert_file_gone()


def test_cancel_during_the_cli_run_kills_the_child(start_case, tmp_path, monkeypatch):
    ready = tmp_path / "ready"
    child = (
        "import os, sys, time\n"
        "sys.stdin.buffer.read()\n"
        "with open(sys.argv[1] + '.part', 'w') as f:\n"
        "    f.write(str(os.getpid()))\n"
        "os.replace(sys.argv[1] + '.part', sys.argv[1])\n"
        "time.sleep(120)\n"
    )
    real_kill = cc._kill
    killed: list[int] = []

    def spy(pid):
        killed.append(pid)
        real_kill(pid)

    monkeypatch.setattr(cc, "_kill", spy)

    async def scenario():
        task = asyncio.create_task(
            start_case.call([sys.executable, "-c", child, str(ready)], b"prompt")
        )
        async with asyncio.timeout(30):
            while not ready.exists():
                assert not task.done()
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert killed == [int(ready.read_text())]
    start_case.assert_file_gone()


def test_cancel_during_the_cli_start_removes_the_prompt_file(start_case, monkeypatch):
    async def scenario():
        starting = asyncio.Event()

        async def blocked(*argv, **kw):
            starting.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", blocked)
        task = asyncio.create_task(start_case.call(["claude"], b"prompt"))
        await asyncio.wait_for(starting.wait(), 30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    start_case.assert_file_gone()
