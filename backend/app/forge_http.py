"""The one HTTP error raiser and the one JSON send helper the REST forges
(Azure DevOps, GitHub, Bitbucket) share. Each adapter keeps its own request
headers and its own conflict rule."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any, NoReturn

from . import pr


def raise_http_error(
    e: urllib.error.HTTPError,
    method: str,
    url: str,
    label: str,
    is_conflict: Callable[[int, str], bool],
) -> NoReturn:
    detail = ""
    try:
        detail = e.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — the body is best-effort context
        pass
    snippet = " ".join(detail.split())[: pr._BODY_CAP]
    message = f"{label} returned {e.code} {e.reason} for {method} {url}"
    if snippet:
        message += f": {snippet}"
    if is_conflict(e.code, detail):
        raise pr._with_http(pr.PullRequestConflictError(message), e.code, snippet) from None
    if e.code == 429 or e.code >= 500:
        raise pr._with_http(pr.TransientPullRequestError(message), e.code, snippet) from None
    raise pr._with_http(pr.PullRequestError(message), e.code, snippet) from None


def send(
    request: urllib.request.Request,
    method: str,
    url: str,
    timeout: float | None,
    label: str,
    is_conflict: Callable[[int, str], bool],
) -> tuple[Any, Any]:
    """(parsed JSON or None, response headers or None) of one request."""
    try:
        with urllib.request.urlopen(request, timeout=pr._timeout(timeout)) as response:
            raw = response.read().decode("utf-8", "replace")
            headers = getattr(response, "headers", None)
    except urllib.error.HTTPError as e:
        raise_http_error(e, method, url, label, is_conflict)
    except (urllib.error.URLError, OSError) as e:
        # the transport error text can name the host, never the headers
        reason = getattr(e, "reason", None) or e
        raise pr.TransientPullRequestError(f"cannot reach {url}: {reason}") from None
    try:
        return json.loads(raw), headers
    except ValueError:
        return None, headers
