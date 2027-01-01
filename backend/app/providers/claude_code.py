"""Claude Max (kind `claude_code`): completions through the Claude Code CLI.

A Max subscription OAuth token (`claude setup-token`, `sk-ant-oat01-...`) is
not an API key: sent as x-api-key the API answers "credit balance too low",
because the subscription does not pay for raw API calls. Only the Claude Code
CLI may use it. So every non-code phase (spec, AI review, chat) runs as one
non-interactive `claude -p` call with no tools, the prompt on stdin and the
result read from `--output-format stream-json`.

The token exists only in the child env dict (the same one the headless code
phase builds) and the child's memory: never in argv, never logged, and every
string that leaves this module is swept by the redactor with the token as an
extra literal.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import tempfile
from collections.abc import AsyncIterator
from typing import Any

from .. import code_graph
from .. import headless as hx
from ..registry import ResolvedModel
from .gateway import Delta, GatewayError, OutputLimitError, StreamEvent, Usage

# wall-clock bound for one completion; a spec on a big story can take minutes
CLI_TIMEOUT_SECONDS = 600.0

# what the CLI says when the subscription window is used up or the API
# answers 429 ("You've hit your limit", "Claude AI usage limit reached|<ts>",
# "API Error: 429 ... rate_limit_error")
LIMIT_MARKERS = (
    "rate_limit", "rate limit", "429", "usage limit", "hit your limit",
    "limit reached", "1302", "1308",
)

# the CLI's own error when no prompt reached it (lowercase)
NO_PROMPT_ERROR = "input must be provided either through stdin or as a prompt argument"

RESULT_CAP = 2000

# the setting named by OutputLimitError when the caller sends no output limit
CLI_DEFAULT_SETTING = "CLAUDE_CODE_MAX_OUTPUT_TOKENS, no Fubala setting"
OUTPUT_LIMIT_MARKERS = ("output token maximum", "claude_code_max_output_tokens")
# how a restarted or repeated continuation is recognised in a joined answer
RESTART_PREFIX = 80
OVERLAP_MIN = 40

# never available to any CLI session, whatever --tools says: nothing a session
# may write, run or fetch with (the phases that read get Read, Grep, Glob only)
DISALLOWED_TOOLS = (
    "Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "WebFetch", "WebSearch", "Task",
)


class CliTimeout(GatewayError):
    """The CLI session outlived its wall-clock bound."""


def _redact(text: str, token: str) -> str:
    return hx._redact(text, (token,))


def _flatten(messages: list[dict]) -> tuple[str | None, str]:
    """(system prompt, stdin text). One user message goes through verbatim;
    a longer history becomes a plain role-labelled transcript."""
    system = "\n\n".join(
        m["content"] for m in messages if m.get("role") == "system" and m.get("content")
    )
    turns = [m for m in messages if m.get("role") in ("user", "assistant")]
    if any(m.get("role") == "tool" for m in messages):
        raise GatewayError("claude_code provider does not support tool results")
    if len(turns) == 1 and turns[0]["role"] == "user":
        return system or None, turns[0]["content"]
    text = "\n\n".join(f"{m['role'].capitalize()}: {m['content']}" for m in turns)
    return system or None, text


async def _start_cli(
    argv: list[str], *, env: dict[str, str], cwd: str, stdin: bytes, limit: int = 64 * 1024
) -> asyncio.subprocess.Process:
    """Start the CLI in its own session; `limit` is the pipes' stream buffer.

    stdin is an unnamed temp file, complete before the child starts: the CLI
    waits only 3s for it, and a pipe written from a lagging event loop is late."""
    with tempfile.TemporaryFile() as prompt_file:
        prompt_file.write(stdin)
        prompt_file.seek(0)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=prompt_file,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=True,
            limit=limit,
        )
    return proc


async def _spawn(
    argv: list[str], *, env: dict[str, str], cwd: str, stdin: bytes, timeout: float
) -> tuple[int, bytes, bytes]:
    """Run the CLI in its own session; kill the whole group on timeout."""
    proc = await _start_cli(argv, env=env, cwd=cwd, stdin=stdin)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        _kill(proc.pid)
        await proc.wait()
        raise
    except asyncio.CancelledError:
        _kill(proc.pid)
        raise
    return proc.returncode or 0, out, err


async def _spawn_streaming(
    argv: list[str], *, env: dict[str, str], cwd: str, stdin: bytes, timeout: float,
    ceiling: int,
) -> tuple[int, bytes, bytes]:
    """Like _spawn, but reads stdout line by line into a usage tally and kills
    the group once it passes `ceiling` (TokenCeilingHit). The returned stdout
    is every line read."""
    proc = await _start_cli(
        argv, env=env, cwd=cwd, stdin=stdin, limit=64 * 1024 * 1024
    )
    tally = hx.UsageTally()
    lines: list[bytes] = []
    assert proc.stdout and proc.stderr

    async def pump() -> bytes:
        err_task = asyncio.ensure_future(proc.stderr.read())  # type: ignore[union-attr]
        try:
            async for raw in proc.stdout:  # type: ignore[union-attr]
                lines.append(raw)
                if tally.feed(raw.decode("utf-8", "replace")) > ceiling:
                    _kill(proc.pid)
                    await proc.wait()
                    raise hx.TokenCeilingHit(tally.tokens)
            await proc.wait()
            return await err_task
        finally:
            err_task.cancel()

    try:
        err = await asyncio.wait_for(pump(), timeout)
    except TimeoutError:
        _kill(proc.pid)
        await proc.wait()
        raise
    except asyncio.CancelledError:
        _kill(proc.pid)
        raise
    return proc.returncode or 0, b"".join(lines), err


def _kill(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _parse(stdout: bytes) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """(events, result object) of the CLI's stdout: stream-json lines, one
    result object, or an array (some CLI versions)."""
    text = stdout.decode("utf-8", "replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = []
        for line in text.split("\n"):
            try:
                parsed.append(json.loads(line))
            except ValueError:
                continue
    events = [e for e in (parsed if isinstance(parsed, list) else [parsed]) if isinstance(e, dict)]
    data = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if data is None and isinstance(parsed, dict) and "type" not in parsed:
        data = parsed
    return events, data


def _final_messages(events: list[dict[str, Any]]) -> tuple[list[list[str]], str | None]:
    """(text blocks per message of the final answer, stop_reason of the last
    message). The final answer starts after the last tool call or result;
    subagent events and repeated events are ignored."""
    messages: dict[object, list[str]] = {}
    seen: set[str] = set()
    stop = None
    for n, event in enumerate(events):
        kind = event.get("type")
        msg = event.get("message")
        if event.get("parent_tool_use_id") is not None or not isinstance(msg, dict):
            continue
        uuid = event.get("uuid")
        if uuid:
            if uuid in seen:
                continue
            seen.add(uuid)
        content = msg.get("content")
        blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
        if kind == "user" and any(c.get("type") == "tool_result" for c in blocks):
            messages.clear()
        elif kind == "assistant":
            stop = msg.get("stop_reason")
            for block in blocks:
                if block.get("type") == "tool_use":
                    messages.clear()
                elif block.get("type") == "text" and block.get("text"):
                    messages.setdefault(msg.get("id") or n, []).append(str(block["text"]))
    return list(messages.values()), stop


def _overlaps(before: str, after: str) -> bool:
    """True when at least OVERLAP_MIN characters ending `before` also start
    `after`."""
    if len(after) < OVERLAP_MIN:
        return False
    head = after[:OVERLAP_MIN]
    at = before.find(head)
    while at != -1:
        if after.startswith(before[at:]):
            return True
        at = before.find(head, at + 1)
    return False


def _is_json(line: str) -> bool:
    try:
        json.loads(line)
    except ValueError:
        return False
    return True


def _join(parts: list[str], result: str) -> str | None:
    """The parts of one answer joined, or None when the join is uncertain."""
    joined = "".join(parts)
    if not joined.endswith(result):
        return None
    if any(line.startswith("{") and not _is_json(line) for line in joined.split("\n")):
        return None
    for i in range(1, len(parts)):
        if any(parts[i].startswith(p[:RESTART_PREFIX]) for p in parts[:i]):
            return None
        if _overlaps("".join(parts[:i]), parts[i]):
            return None
    return joined


def _fail(
    provider_id: str, text: str, token: str, *, model: str | None = None
) -> GatewayError:
    """Usage/rate limits carry the words `rate limit` so the runner requeues
    with backoff exactly as for z.ai's 1113/429 (CLAUDE_LIMIT_RE also covers
    the one-model "You've reached your Fable limit"); anything else is a plain
    provider error."""
    text = _redact(text.strip(), token)[:RESULT_CAP]
    if hx.CLAUDE_LIMIT_RE.search(text) or any(
        marker in text.lower() for marker in LIMIT_MARKERS
    ):
        return GatewayError(f"[{provider_id}] rate limit: {text}", model=model)
    if NO_PROMPT_ERROR in text.lower():
        # runner.TRANSIENT_MARKERS matches "started without its prompt"
        return GatewayError(
            f"[{provider_id}] the claude CLI started without its prompt "
            f"(stdin arrived late): {text}",
            model=model,
        )
    return GatewayError(f"[{provider_id}] claude CLI error: {text}", model=model)


def is_cli_provider(provider) -> bool:
    """True when the provider runs through the Claude Code CLI: kind
    claude_code, or an Anthropic-compatible litellm endpoint with a base_url
    (e.g. the z.ai plan)."""
    return provider.kind == "claude_code" or (
        provider.kind == "litellm"
        and provider.litellm_prefix == "anthropic"
        and bool(provider.base_url)
    )


def build_cli_session(
    resolved: ResolvedModel,
    key: str | None,
    messages: list[dict],
    *,
    cli_tools: str,
    max_turns: int | None = None,
    max_output_tokens: int | None = None,
    effort: str | None = None,
    mcp_config: str | None = None,
    add_dirs: list[str] | None = None,
) -> tuple[list[str], dict[str, str], str]:
    """Pure: (argv, env, prompt) of one `claude -p` session. `cli_tools` is
    the --tools value ("" = no tools); `effort` is the --effort level, no flag
    when empty; `mcp_config` is inline JSON for --mcp-config (only that server,
    its tools allowed). The env holds the Claude Code variables only (no
    PATH/HOME/CLAUDE_CONFIG_DIR: the runner of the session adds its own); the
    prompt is not in argv (stdin locally, argv after -p in a worker pod)."""
    provider = resolved.provider
    if getattr(provider, "kind", "claude_code") == "claude_code":
        if not key:
            raise GatewayError(f"[{provider.id}] missing credentials: no OAuth token set")
        base_url, oauth = None, True
    elif is_cli_provider(provider):
        if not key:
            raise GatewayError(f"[{provider.id}] missing credentials: no API key set")
        base_url, oauth = provider.base_url, False
    else:
        raise GatewayError(f"[{provider.id}] not a Claude Code CLI provider")
    system, prompt = _flatten(messages)
    config = hx.HeadlessConfig(
        base_url=base_url, api_key=key, model=resolved.canonical,
        small_fast_model=resolved.canonical, oauth=oauth,
    )
    env = hx._claude_env(config)
    if max_output_tokens:
        env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(max_output_tokens)
    argv = [
        hx.CLAUDE_BIN, "-p",
        "--output-format", "stream-json", "--verbose",
        "--model", resolved.model_id, "--tools", cli_tools, "--no-session-persistence",
        "--disallowedTools", *DISALLOWED_TOOLS,
    ]
    if effort:
        argv += ["--effort", effort]
    if max_turns:
        argv += ["--max-turns", str(max_turns)]
    if mcp_config:
        argv += [
            "--mcp-config", mcp_config, "--strict-mcp-config",
            "--allowedTools", code_graph.ALLOWED_TOOLS,
        ]
    for add_dir in add_dirs or []:
        argv += ["--add-dir", add_dir]
    if system:
        argv += ["--system-prompt", system]
    return argv, env, prompt


MAX_TURNS_SUBTYPE = "error_max_turns"


def parse_cli_result(
    provider_id: str,
    key: str,
    rc: int,
    stdout: bytes | str,
    stderr: bytes | str,
    *,
    allow_turn_cap: bool = False,
    model: str | None = None,
    max_output_tokens: int | None = None,
    output_setting: str = CLI_DEFAULT_SETTING,
) -> tuple[str, Usage]:
    """Pure: the finished session's (rc, stdout, stderr) -> (result text,
    usage), or GatewayError (limit markers map to `rate limit`); every string
    is redacted of the token. A session that hit its --max-turns cap (result
    subtype `error_max_turns`) reports it as `usage.turn_cap`; with
    `allow_turn_cap` it is returned (text possibly empty) instead of raised.
    A final answer spread over several messages is joined; one over the output
    limit, or with an uncertain join, raises OutputLimitError naming
    `max_output_tokens` and `output_setting`."""
    out = stdout.encode() if isinstance(stdout, str) else stdout
    err = stderr.encode() if isinstance(stderr, str) else stderr
    events, data = _parse(out)
    capped = bool(data) and data.get("subtype") == MAX_TURNS_SUBTYPE  # type: ignore[union-attr]
    if capped and allow_turn_cap:
        text = data.get("result")  # type: ignore[union-attr]
        return _redact(text, key) if isinstance(text, str) else "", Usage(
            prompt_tokens=0, completion_tokens=0, finish_reason="stop", turn_cap=True
        )
    parts, last_stop = _final_messages(events)

    def over_limit(reported: str = "") -> OutputLimitError:
        found = re.search(r"(\d+) output token maximum", reported)
        limit = max_output_tokens or (found.group(1) if found else "CLI default")
        return OutputLimitError(
            f"answer over the output limit ({limit}, {output_setting})", model=model
        )

    if {(data or {}).get("stop_reason"), last_stop} & {"max_tokens", "length"}:
        raise over_limit()
    if data is None or data.get("is_error") or rc != 0:
        text = str((data or {}).get("result") or "")
        if data is not None and data.get("is_error"):
            reported = f"{text} {json.dumps(data)}"
            if any(marker in reported.lower() for marker in OUTPUT_LIMIT_MARKERS):
                raise over_limit(reported)
        if not text:
            # never stream content: a stray "429" there would read as a limit
            if any("type" in e for e in events):
                fallback = err or (json.dumps(data).encode() if data else b"")
            else:
                fallback = err or out
            text = fallback.decode("utf-8", "replace")[-RESULT_CAP:] or f"exit code {rc}"
        raise _fail(provider_id, text, key, model=model)
    text = data.get("result")
    if not isinstance(text, str) or not text.strip():
        raise GatewayError(
            f"[{provider_id}] claude CLI returned an empty result "
            f"({data.get('subtype') or 'no subtype'})"
        )
    if len(parts) >= 2:
        joined = _join(["".join(blocks) for blocks in parts], text)
        if joined is None:
            raise over_limit()
        text = joined
    usage = data.get("usage") or {}
    prompt_tokens = sum(
        int(usage.get(k) or 0)
        for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    return _redact(text, key), Usage(
        prompt_tokens=prompt_tokens,
        completion_tokens=int(usage.get("output_tokens") or 0),
        finish_reason="stop",
        turn_cap=capped,
    )


async def _run_cli(
    resolved: ResolvedModel,
    key: str | None,
    messages: list[dict],
    *,
    cli_tools: str,
    cwd: str | None = None,
    max_turns: int | None = None,
    max_output_tokens: int | None = None,
    timeout: float = CLI_TIMEOUT_SECONDS,
    effort: str | None = None,
    mcp_config: str | None = None,
    allow_turn_cap: bool = False,
    add_dirs: list[str] | None = None,
    token_ceiling: int = 0,
    output_setting: str = CLI_DEFAULT_SETTING,
) -> tuple[str, Usage]:
    """One local `claude -p` session; returns (result text, usage) or raises
    GatewayError."""
    provider = resolved.provider
    argv, claude_env, prompt = build_cli_session(
        resolved, key, messages, cli_tools=cli_tools, max_turns=max_turns,
        max_output_tokens=max_output_tokens, effort=effort, mcp_config=mcp_config,
        add_dirs=add_dirs,
    )
    assert key  # build_cli_session raised otherwise
    env = {**hx._host_env(), **claude_env}
    # a scratch config dir (no host settings or session); the cwd is the
    # scratch dir too unless an agent phase needs the story's worktree
    workdir = tempfile.mkdtemp(prefix="fubala-claude-code-")
    env["CLAUDE_CONFIG_DIR"] = workdir
    try:
        if token_ceiling > 0:
            rc, out, err = await _spawn_streaming(
                argv, env=env, cwd=cwd or workdir, stdin=prompt.encode(),
                timeout=timeout, ceiling=token_ceiling,
            )
        else:
            rc, out, err = await _spawn(
                argv, env=env, cwd=cwd or workdir, stdin=prompt.encode(), timeout=timeout
            )
    except FileNotFoundError as e:
        raise GatewayError(f"[{provider.id}] claude CLI not found: {hx.CLAUDE_BIN}") from e
    except TimeoutError as e:
        raise CliTimeout(
            f"[{provider.id}] claude CLI timed out after {timeout:.0f}s"
        ) from e
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return parse_cli_result(
        provider.id, key, rc, out, err, allow_turn_cap=allow_turn_cap,
        model=resolved.canonical, max_output_tokens=max_output_tokens,
        output_setting=output_setting,
    )


async def stream_claude_code(
    resolved: ResolvedModel,
    key: str | None,
    messages: list[dict],
    tools: list[dict] | None,
    max_output_tokens: int | None,
    effort: str | None = None,
) -> AsyncIterator[StreamEvent]:
    """A plain completion: no tools. Fubala's own tool loop cannot run here
    (see run_cli_agent for the phases that need to read the project)."""
    if tools:
        raise GatewayError(
            f"[{resolved.provider.id}] claude_code does not support tool calls "
            "(use run_cli_agent, or the headless executor for the code phase)"
        )
    text, usage = await _run_cli(
        resolved, key, messages, cli_tools="", max_output_tokens=max_output_tokens,
        effort=effort, output_setting="FUBALA_MAX_OUTPUT_TOKENS",
    )
    yield Delta(text)
    yield usage


# the read-only built-ins that match Fubala's list_files / read_file /
# search_files, the only tools the spec phase gets
READ_ONLY_CLI_TOOLS = "Read,Grep,Glob"


async def run_cli_agent(
    resolved: ResolvedModel,
    key: str | None,
    messages: list[dict],
    *,
    cwd: str | None,
    cli_tools: str = READ_ONLY_CLI_TOOLS,
    max_turns: int | None = None,
    max_output_tokens: int | None = None,
    timeout: float = CLI_TIMEOUT_SECONDS,
    effort: str | None = None,
    mcp_config: str | None = None,
    allow_turn_cap: bool = False,
    add_dirs: list[str] | None = None,
    token_ceiling: int = 0,
    output_setting: str = CLI_DEFAULT_SETTING,
) -> tuple[str, Usage]:
    """A tool phase (spec) as ONE Claude Code agent session in `cwd` with the
    built-in tools instead of Fubala's tool loop. The final result text is
    the phase output; limits and errors map as for a plain completion."""
    return await _run_cli(
        resolved, key, messages, cli_tools=cli_tools, cwd=cwd,
        max_turns=max_turns, max_output_tokens=max_output_tokens, timeout=timeout,
        effort=effort, mcp_config=mcp_config, allow_turn_cap=allow_turn_cap,
        add_dirs=add_dirs, token_ceiling=token_ceiling, output_setting=output_setting,
    )
