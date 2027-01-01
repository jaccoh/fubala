"""Tolerant decoding of a story or epic event's `data`.

Standard library only, so that any module can import it without a cycle.
"""

from __future__ import annotations

import json


def parse_event_data(raw: str | None) -> dict | None:
    """The stored dict, {} for an empty value, None for a malformed, too deeply
    nested or non-dict one."""
    try:
        data = json.loads(raw or "{}")
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def read_event_data(raw: str | None) -> dict:
    """As parse_event_data, with {} for an unreadable value."""
    return parse_event_data(raw) or {}
