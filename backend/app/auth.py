"""API token authentication: only a credential gives a caller rights.

When ``api_auth_enabled`` is on, every ``/api/v1/*`` request except
the health paths and ``/api/v1/auth/bootstrap`` must present either:

* a valid ``Authorization: Bearer fubala_…`` token, or
* a valid ``fubala_session`` cookie (HMAC of the token, minted for its Bearer).

The client address gives no rights, localhost included.

The token itself lives in its own ``AppSetting`` row ("api_token") so it can
never leak into the merged settings dict that ``GET /api/v1/settings`` echoes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException, Request

# key of the AppSetting row that stores the raw token (NOT in DEFAULTS)
TOKEN_SETTINGS_KEY = "api_token"
SESSION_COOKIE = "fubala_session"


def generate_token() -> str:
    """New opaque bearer token; shown to the operator exactly once."""
    return "fubal_" + secrets.token_urlsafe(32)


def verify(token: str, expected: str | None) -> bool:
    """Constant-time comparison; empty/None never matches."""
    if not token or not expected:
        return False
    return secrets.compare_digest(token, expected)


def session_value(token: str) -> str:
    """Cookie value bound to the token: HMAC of the token.

    Rotating the token changes the HMAC, so sessions cannot outlive their
    token. The secret is derived from the token itself — there is nothing
    else server-side to derive from, and knowing the cookie value does not
    reveal the token (HMAC one way).
    """
    key = hashlib.sha256(b"fubala-session-v1").digest()
    return hmac.new(key, token.encode(), hashlib.sha256).hexdigest()


def verify_session_cookie(cookie_value: str | None, token: str | None) -> bool:
    if not cookie_value or not token:
        return False
    return secrets.compare_digest(cookie_value, session_value(token))


def bearer_from_headers(headers: list[tuple[bytes, bytes]]) -> str | None:
    """Extract the Bearer credential from raw ASGI headers (no req object)."""
    for name, value in headers:
        if name.lower() != b"authorization":
            continue
        try:
            text = value.decode("latin-1")
        except UnicodeDecodeError:  # pragma: no cover - defensive
            return None
        scheme, _, credential = text.partition(" ")
        if scheme.strip().lower() == "bearer" and credential.strip():
            return credential.strip()
    return None


def _cookie_from_headers(
    headers: list[tuple[bytes, bytes]], wanted: str
) -> str | None:
    for name, value in headers:
        if name.lower() != b"cookie":
            continue
        try:
            text = value.decode("latin-1")
        except UnicodeDecodeError:  # pragma: no cover - defensive
            return None
        for part in text.split(";"):
            key, _, val = part.strip().partition("=")
            if key == wanted:
                return val.strip()
    return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def verify_builds_token(presented: str | None, stored_hash: str | None) -> bool:
    """Constant-time check of a presented builds token against its stored
    hash; an empty or unset side never matches."""
    if not presented or not stored_hash:
        return False
    return hmac.compare_digest(token_hash(presented), stored_hash)


def human_session_value(hash_hex: str) -> str:
    """Human cookie value: ``h.`` + HMAC of the human token's stored hash, so
    revoking the token kills its cookies."""
    key = hashlib.sha256(b"fubala-human-session-v1").digest()
    return "h." +hmac.new(key, hash_hex.encode(), hashlib.sha256).hexdigest()


def resolve_caller(
    scope_headers: list[tuple[bytes, bytes]],
    settings: dict[str, Any],
    token_row: str | None,
    human_labels: Mapping[str, str | None],
    actor: Mapping[str, str] | None = None,
) -> tuple[str | None, bool, str | None]:
    """Decide one request: ``(role, bootstrap, name)``. Pure: no DB, no I/O.

    Role is ``human``, ``legacy``, ``agent`` or None (unauthenticated).
    ``actor`` is the outer MCP caller, forwarded on the ASGI scope; when set,
    the headers are not read. It keeps ``legacy`` only; a human actor is an
    ``agent``. The API token counts as ``legacy`` while no unrevoked human
    token exists (bootstrap) and as ``agent`` once one does. A caller without
    a credential is nobody with auth on and an ``agent`` with auth off.
    ``name`` is the label of the matched human token (Bearer or cookie), else
    None.
    """
    bootstrap = not human_labels
    legacy = "legacy" if bootstrap else "agent"
    if actor is not None:
        role = legacy if actor.get("actor_role") == "legacy" else "agent"
        return role, bootstrap, None
    bearer = bearer_from_headers(scope_headers) or ""
    cookie = _cookie_from_headers(scope_headers, SESSION_COOKIE) or ""
    if bearer and token_hash(bearer) in human_labels:
        return "human", bootstrap, human_labels[token_hash(bearer)] or None
    if cookie.startswith("h."):
        for h, label in human_labels.items():
            if secrets.compare_digest(cookie, human_session_value(h)):
                return "human", bootstrap, label or None
    if verify(bearer, token_row) or verify_session_cookie(cookie, token_row):
        return legacy, bootstrap, None
    if not settings.get("api_auth_enabled", False):
        return "agent", bootstrap, None
    return None, bootstrap, None


def caller_role(request: Request | None) -> str:
    """The role of a live request; anything without one (the runner, the
    scheduler, prep-children creation) is an agent."""
    if request is None:
        return "agent"
    return getattr(request.state, "caller_role", None) or "agent"


def _require(allowed: frozenset[str], action: str, hint: str):
    def dependency(request: Request) -> None:
        if caller_role(request) not in allowed:
            raise HTTPException(
                status_code=403,
                detail=f"human-only action {action}: agents are refused; {hint}",
            )

    return dependency


def require_human(action: str, hint: str):
    """Dependency: allows human and legacy callers, refuses agents."""
    return _require(frozenset({"human", "legacy"}), action, hint)


def require_human_or_coordinator(
    request: Request, action: str, by: str | None, coordinators: list[str]
) -> None:
    """Human and legacy callers pass; an agent passes only when its declared
    ``by`` matches every coordinator (all set, case-insensitive)."""
    if caller_role(request) in ("human", "legacy"):
        return
    names = [(c or "").strip() for c in coordinators]
    declared = (by or "").strip().casefold()
    if names and all(names) and all(declared == n.casefold() for n in names):
        return
    raise HTTPException(
        status_code=403,
        detail=(
            f"human-only action {action}: allowed for a human or the project's "
            f"coordinator ({', '.join(sorted(set(n for n in names if n))) or 'none set'})"
        ),
    )


def require_human_token(action: str, hint: str):
    """Dependency: allows only a human token (legacy in bootstrap is refused)."""
    return _require(frozenset({"human"}), action, hint)


# ASGI scope key the in-process MCP client sets to the outer caller's identity.
# A scope key, not a header: a REST client can forge a header.
ACTOR_SCOPE_KEY = "fubala_actor"


def actor_fields(request: Request | None) -> dict[str, str]:
    """Who decides, for the record only (never for authorisation): the role,
    and the human token's label."""
    forwarded = getattr(request, "scope", {}).get(ACTOR_SCOPE_KEY)
    if forwarded:
        return dict(forwarded)
    out = {"actor_role": caller_role(request)}
    if out["actor_role"] == "human" and (
        label := getattr(request.state, "caller_name", None)
    ):
        out["actor_label"] = label
    return out


def with_actor_role(data: dict[str, Any], request: Request | None) -> dict[str, Any]:
    """A StoryEvent payload with the caller's role added."""
    return {**data, "actor_role": caller_role(request)}
