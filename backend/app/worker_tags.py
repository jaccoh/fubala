"""Newest published worker image tag, for the staleness warning.

The registry is plain CNCF distribution (`GET /v2/<path>/tags/list`). Readers
only read the cache; a background thread refreshes it every 10 minutes. Any
error or an empty repo means "unknown" (None), never an exception.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from collections.abc import Callable
from datetime import date, datetime

TAG_RE = re.compile(r"^(\d{8})-(\d+)$")
TTL_S = 600.0
TIMEOUT_S = 3.0

_lock = threading.Lock()
_newest: str | None = None
_fetched_at: float | None = None
_refreshing = False


def tag_key(tag: str) -> tuple[int, int] | None:
    m = TAG_RE.match(tag or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def tag_age_days(tag: str, today: date | None = None) -> int | None:
    m = TAG_RE.match(tag or "")
    if not m:
        return None
    try:
        built = datetime.strptime(m.group(1), "%Y%m%d").date()
    except ValueError:
        return None
    return max(((today or date.today()) - built).days, 0)


def fetch_tags(repo: str) -> list[str]:
    """tags/list of `repo` (host/path): https first, then http. [] on any error."""
    host, _, path = repo.partition("/")
    if not host or not path:
        return []
    for scheme in ("https", "http"):
        try:
            url = f"{scheme}://{host}/v2/{path}/tags/list"
            with urllib.request.urlopen(url, timeout=TIMEOUT_S) as resp:  # noqa: S310
                return list(json.load(resp).get("tags") or [])
        except Exception:  # noqa: BLE001 - unreachable registry = unknown
            continue
    return []


# replaced by tests
_fetch: Callable[[str], list[str]] = fetch_tags


def newest_tag(tags: list[str]) -> str | None:
    keyed = [(k, t) for t in tags if (k := tag_key(t)) is not None]
    return max(keyed)[1] if keyed else None


def _refresh() -> None:
    global _newest, _fetched_at, _refreshing
    try:
        from .pods import worker_image_repo  # pods imports this module

        repo = worker_image_repo()
        newest = newest_tag(_fetch(repo)) if repo else None
    except Exception:  # noqa: BLE001
        newest = None
    with _lock:
        _newest, _fetched_at, _refreshing = newest, time.monotonic(), False


def cached_newest() -> str | None:
    """The cached newest tag; starts a background refresh when missing or
    older than TTL_S. Never does network I/O on the caller's thread."""
    global _refreshing
    with _lock:
        due = _fetched_at is None or time.monotonic() - _fetched_at > TTL_S
        start = due and not _refreshing
        if start:
            _refreshing = True
        newest = _newest
    if start:
        threading.Thread(target=_refresh, name="fubala-worker-tags", daemon=True).start()
    return newest


def staleness(current: str) -> tuple[str | None, bool]:
    """(newest published tag or None when unknown, current is older than it)."""
    newest = cached_newest()
    cur, new = tag_key(current), tag_key(newest or "")
    return newest, bool(cur and new and cur < new)


def warning(current: str, newest: str) -> str:
    return (
        f"worker_image {current} is older than the newest published worker tag "
        f"{newest}; set worker_image to {newest} if the worker build is green"
    )


def reset() -> None:
    """Drop the cache (tests)."""
    global _newest, _fetched_at, _refreshing
    with _lock:
        _newest, _fetched_at, _refreshing = None, None, False
