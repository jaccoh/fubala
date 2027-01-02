"""Agent guardrails: deny-lists and secret redaction.

Layered on the filesystem sandbox:
1. sensitive files are denied outright (plus operator-supplied globs);
2. everything a tool returns is scrubbed of secret-shaped strings — tool
   output goes into prompts, logs, and the database, so nothing secret may
   ride along;
3. tool output is framed as data, not instructions (prompt-injection
   containment for file contents).
"""

from __future__ import annotations

import fnmatch
import re
from typing import Any

SECRET_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"fubal_[A-Za-z0-9_\-]{20,}"), "[REDACTED:fubala-token]"),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"), "[REDACTED:anthropic-key]"),
    (re.compile(r"sk-proj-[A-Za-z0-9_\-]{16,}"), "[REDACTED:openai-key]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{20,}"), "[REDACTED:api-key]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"), "[REDACTED:github-token]"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{30,}"), "[REDACTED:google-key]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:aws-key-id]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"), "[REDACTED:slack-token]"),
    (
        re.compile(r"eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-]{20,}"),
        "[REDACTED:jwt]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|passwd|password)\b\s*[=:]\s*['\"]?[A-Za-z0-9_\-\.+/]{16,}"
        ),
        r"\1=[REDACTED]",
    ),
]

# files the tools refuse to touch even inside the project root
DENIED_FILE_PATTERNS = (
    ".env*",
    ".*env",
    "*.pem",
    "*.key",
    "id_rsa*",
    "id_ed25519*",
    "*.p12",
    "*.pfx",
    "*credential*",
    "*secret*",
    ".npmrc",
    ".netrc",
    "serviceaccount*.json",
    "*.kdbx",
    "*.sqlite",
    "*.db",
)

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def redact_output(text: str) -> str:
    """`redact_secrets` for command output: colour codes go first, because one
    directly before a label hides it from the patterns."""
    return redact_secrets(strip_ansi(text))


def redact_secrets(text: str) -> str:
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def secret_pattern_name(text: str) -> str | None:
    """The name of the first SECRET_PATTERNS entry found in `text`."""
    for pattern, replacement in SECRET_PATTERNS:
        if pattern.search(text):
            label = re.match(r"\[REDACTED:([a-z0-9-]+)\]", replacement)
            return label.group(1) if label else "credential-assignment"
    return None


def path_denied(rel_path: str, extra_globs: tuple[str, ...] = ()) -> bool:
    name = rel_path.rsplit("/", 1)[-1].lower()
    for pattern in (*DENIED_FILE_PATTERNS, *extra_globs):
        if fnmatch.fnmatch(name, pattern.lower()):
            return True
    return False


DEFAULT_ALLOWED_COMMANDS = (
    "git", "ls", "cat", "head", "tail", "grep", "find", "diff",
    "python", "python3", "node", "npm", "npx", "pytest", "pip",
    "make", "echo", "wc", "mkdir", "touch",
)


class ToolPolicy:
    """Everything the guardrails tune on, sourced from app settings."""

    def __init__(
        self,
        *,
        chat_tools_enabled: bool = True,
        spec_tools_enabled: bool = True,
        max_tool_calls: int = 12,
        timeout_seconds: float = 120.0,
        deny_globs: list[str] | None = None,
        write_tools_enabled: bool = False,
        permission_mode: str = "ask",
        allowed_commands: list[str] | None = None,
    ) -> None:
        self.chat_tools_enabled = chat_tools_enabled
        self.spec_tools_enabled = spec_tools_enabled
        self.max_tool_calls = max(1, max_tool_calls)
        self.timeout_seconds = timeout_seconds
        self.deny_globs = tuple(g.strip() for g in (deny_globs or []) if g.strip())
        self.write_tools_enabled = write_tools_enabled
        self.permission_mode = (
            permission_mode if permission_mode in ("ask", "skip", "strict") else "ask"
        )
        if allowed_commands is None:
            allowed_commands = list(DEFAULT_ALLOWED_COMMANDS)
        self.allowed_commands = tuple(allowed_commands)

    @classmethod
    def from_settings(cls, settings: dict[str, Any]) -> ToolPolicy:
        raw_globs = settings.get("tools_deny_globs") or ""
        globs = [g for g in re.split(r"[,\s]+", raw_globs) if g]
        raw_commands = settings.get("allowed_commands") or ""
        commands = [c for c in re.split(r"[,\s]+", raw_commands) if c]
        return cls(
            chat_tools_enabled=bool(settings.get("chat_tools_enabled", True)),
            spec_tools_enabled=bool(settings.get("spec_tools_enabled", True)),
            max_tool_calls=int(settings.get("tools_max_calls", 12)),
            timeout_seconds=float(settings.get("tools_timeout_seconds", 120)),
            deny_globs=globs,
            write_tools_enabled=bool(settings.get("write_tools_enabled", False)),
            permission_mode=settings.get("permission_mode", "ask"),
            allowed_commands=commands or None,
        )

    def denied_patterns(self) -> tuple[str, ...]:
        return self.deny_globs

