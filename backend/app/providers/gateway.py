"""Model gateway: one streaming interface over every provider.

All chat traffic goes through ProviderGateway.stream_chat — nothing else in the
app is allowed to know how a provider is reached. Every model call goes through
the Claude Code CLI; `echo` streams locally.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

from ..registry import ProviderRegistry

# Events yielded by stream_chat, in order. Usage (when the provider reports it)
# arrives as the final event.


@dataclass(frozen=True)
class Delta:
    text: str


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int
    # provider's own stop reason for the round ("stop", "length",
    # "tool_calls", ...) — None when the provider never reports one.
    # "length"/"max_tokens" is how an output-cap hit becomes visible.
    finish_reason: str | None = None
    # a Claude Code session that stopped on its --max-turns cap
    turn_cap: bool = False


@dataclass(frozen=True)
class ToolCall:
    """The model wants a tool executed before continuing. The caller runs the
    tool, appends the result as a `role: tool` message, and calls again."""

    id: str
    name: str
    arguments: str  # JSON string


StreamEvent = Delta | Usage | ToolCall


class GatewayError(Exception):
    """A provider call failed after normalization (message is user-presentable).

    The optional attributes carry the raw provider facts so the runner can
    classify on structure instead of substrings; all None for string-only
    errors (echo/fake gateways, local validation)."""

    def __init__(
        self,
        message: str = "",
        *,
        http_status: int | None = None,
        error_type: str | None = None,
        provider_code: str | None = None,
        model: str | None = None,
        prompt_tokens: int | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_type = error_type
        self.provider_code = provider_code
        self.model = model
        self.prompt_tokens = prompt_tokens


class StreamIdleTimeout(GatewayError):
    """The provider stream sent no chunk within the idle bound. The message
    carries "midstream" so TRANSIENT_MARKERS still requeue the story when the
    agent's round retries run out."""


class OutputLimitError(GatewayError):
    """A CLI answer is over the output limit, or its parts cannot be joined
    with certainty. Never retried: the text is not usable."""


class ProviderGateway(Protocol):
    def stream_chat(
        self,
        *,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_output_tokens: int | None = None,
        effort: str | None = None,
    ) -> AsyncIterator[StreamEvent]: ...


_ECHO_REPLY = """You're talking to **echo/dev**, the built-in test provider — no API key required.

I stream a fixed markdown reply so you can exercise the whole chat pipeline
(session persistence, SSE streaming, markdown rendering) without configuring
anything. A few things worth trying:

- Switch models via the model picker (grayed-out providers need an API key in `backend/.env`)
- Ask something with a list, some `inline code`, or a block:

```python
def hello(name: str) -> str:
    return f"Hello, {name}!"
```

To talk to real models, add a key to `backend/.env` (copy from `.env.example`),
restart the server, and pick a model from that provider."""

_ECHO_AI_REVIEW = """### AI review — spec v1

- **Completeness** — the spec covers the description and maps every acceptance
  criterion to a checkable item.
- **Verifiability** — steps are ordered, small, and individually reviewable.
- **Consistency** — risks section matches the implementation steps; no
  contradictions found.
- **Feasibility** — no unstated assumptions beyond what the story establishes.

Nothing blocking; minor polish can happen during implementation.

VERDICT: APPROVED"""

_ECHO_CODE_REVIEW = """### Code review

- The diff contains exactly the file the spec asked for
- No stray changes, no placeholder content
- Coder summary matches the diff

VERDICT: APPROVED"""

_ECHO_CODER_SUMMARY = """Implemented the spec.

- no files changed (echo coder is text-only)
- verified: nothing to verify"""

_ECHO_USAGE = Usage(prompt_tokens=12, completion_tokens=150)

_ECHO_SPEC = """## Goal
Exercise the full story pipeline — queue, spec generation, human review,
approve — with zero API keys, using the built-in echo provider.

## Context
This spec was produced by `echo/dev`. It stands in for what a real model would
write: same sections, same shape, canned content. The story runner streamed it
token-by-token into the live log while the board watched.

## Implementation steps
1. Queue the story and watch it move to `in_progress` automatically
2. Read the streaming log in the story detail drawer while the spec generates
3. Verify the story lands in `review` with `spec_version: 1`
4. Approve it (human gate) and confirm it reaches `done`

## Risks & edge cases
- Rejection sends the story back to `queued` with the reason attached; the
  next spec run sees that feedback — try it
- Echo never fails; to see the `failed` column, point a story at a provider
  with a bad key

## Acceptance checks
- [ ] Story traversed backlog → queued → in_progress → review → done without
      a browser reload
- [ ] The live log showed streaming output during generation
- [ ] Approve stamped `approved_by` on the story"""


class LiteLLMGateway:
    """Routes models through the Claude Code CLI; `echo` providers stream locally."""

    def __init__(
        self,
        registry: ProviderRegistry,
        max_output_tokens: int | None = None,
        stream_idle_timeout: float | None = None,
    ) -> None:
        self.registry = registry
        # max seconds between chunks (Settings.stream_idle_timeout_seconds);
        # None or <= 0 disables the bound
        self.stream_idle_timeout = stream_idle_timeout
        # default output budget (see Settings.max_output_tokens)
        self.max_output_tokens = max_output_tokens

    async def stream_chat(
        self,
        *,
        model: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_output_tokens: int | None = None,
        effort: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        resolved = self.registry.resolve(model)
        if resolved.provider.kind == "echo":
            last = messages[-1]["content"] if messages else ""
            if last.startswith("=== SPEC REQUEST ==="):
                text = _ECHO_SPEC
            elif last.startswith("=== AI REVIEW REQUEST ==="):
                text = _ECHO_AI_REVIEW
            elif last.startswith("=== CODE REVIEW REQUEST ==="):
                text = _ECHO_CODE_REVIEW
            elif last.startswith("=== CODE REQUEST ==="):
                text = _ECHO_CODER_SUMMARY
            else:
                text = _ECHO_REPLY
            for word in text.split(" "):
                yield Delta(word + " ")
                await asyncio.sleep(0.01)
            yield _ECHO_USAGE
            return
        from .claude_code import is_cli_provider

        if is_cli_provider(resolved.provider):
            # a Max OAuth token or an Anthropic-compatible endpoint (z.ai
            # plan) runs through the Claude Code CLI
            from .claude_code import stream_claude_code

            key = self.registry.effective_key(resolved.provider)
            async for event in stream_claude_code(
                resolved, key, messages, tools, max_output_tokens or self.max_output_tokens,
                effort=effort,
            ):
                yield event
            return
        raise GatewayError(
            f"provider {resolved.provider.id}: kind {resolved.provider.kind} "
            "is no longer supported (headless-only)"
        )
